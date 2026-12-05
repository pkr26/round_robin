"""Offline request and operator checks with local synthetic accounts."""

import asyncio
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from dataclasses import replace
from datetime import timedelta
import hashlib
import json
import threading
from uuid import uuid4

from fastapi.testclient import TestClient
from joserfc.errors import ExpiredTokenError
import pytest
from sqlalchemy import select

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import application, client, command, create
from backend.tests.test_deep_operator import operator
from backend.tests.test_hosted import hosted, session_client
from backend.tests.test_provider_configuration import synthetic_configuration
from round_robin import ops
from round_robin.api import artifacts
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, Meeting, Owner, PolicyBucket, Run, utcnow
from round_robin.database.services import lock_policies
from round_robin.fixtures import sample_brief
from round_robin.operations.durability import mark_failure
from round_robin.security.hosted import SESSION_COOKIE


def _cli(capsys, *arguments):
    status = ops.main(list(arguments))
    return status, json.loads(capsys.readouterr().out)


def _configuration(tmp_path):
    path = tmp_path / "provider-settings.json"
    path.write_text(json.dumps(synthetic_configuration()), encoding="utf-8")
    return path


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="app-config-security-2")
def test_app_config_security_2(operator, capsys, monkeypatch, tmp_path):
    _, settings = operator
    path = _configuration(tmp_path)
    monkeypatch.setattr(ops, "Settings", lambda: replace(settings, provider_config_file=path, paid_access_enabled=True))
    status, valid = _cli(capsys, "config-check")
    assert status == 0 and valid["configuration"] == "valid" and valid["provider_requests"] == 0

    invalid_context = synthetic_configuration()
    invalid_context["capabilities"]["openai"]["context_window_tokens"] = 0
    path.write_text(json.dumps(invalid_context), encoding="utf-8")
    first_status, first = _cli(capsys, "config-check")
    invalid_spend = synthetic_configuration()
    invalid_spend["limits"]["per_run_usd"] = "synthetic-field-value-never-printed"
    path.write_text(json.dumps(invalid_spend), encoding="utf-8")
    second_status, second = _cli(capsys, "config-check")
    assert first_status == second_status == 1
    assert first["status"] == second["status"] == "blocked"
    assert "synthetic-field-value-never-printed" not in json.dumps(second)
    generic = "operation_failed; inspect protected local diagnostics"
    if first["reason"] == second["reason"] == generic:
        raise AuditBehaviorFailure(
            "app-config-security-2", "Two invalid provider fields produced indistinguishable diagnostics",
        )
    assert "context_window_tokens" in json.dumps(first)
    assert "per_run_usd" in json.dumps(second)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="app-config-security-5")
def test_app_config_security_5(hosted, monkeypatch):
    class ExpiredIdentity:
        async def authorize_access_token(self, request):
            raise ExpiredTokenError("synthetic expired identity verification")

    monkeypatch.setattr(hosted.state, "oidc", ExpiredIdentity())
    with TestClient(hosted, base_url="https://app.example", raise_server_exceptions=False) as client:
        response = client.get("/auth/callback")
        session = client.get("/auth/session")
    assert session.status_code == 401
    assert not any(cookie.startswith(SESSION_COOKIE + "=") for cookie in response.headers.get_list("set-cookie"))
    assert "synthetic expired identity verification" not in response.text
    if response.status_code == 500 and response.text == "Internal Server Error":
        raise AuditBehaviorFailure(
            "app-config-security-5", "An expired identity verification produced an unhandled callback response",
        )
    assert response.status_code == 400 and "restart sign-in" in response.json()["error"]["message"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="app-config-security-6")
def test_app_config_security_6(hosted):
    control, _, control_csrf, _ = session_client(hosted, "bob")
    signed_out = control.post("/auth/logout", headers={"x-csrf-token": control_csrf}, follow_redirects=False)
    assert signed_out.status_code == 303
    assert control.get("/auth/session").status_code == 401

    browser, _, csrf, _ = session_client(hosted, "alice")
    assert browser.get("/auth/session").status_code == 200
    mark_failure(
        hosted.state.session_factory, "artifact_storage_failed",
        artifact_directory=hosted.state.settings.artifact_directory,
        control_directory=hosted.state.settings.durability_control_directory,
    )
    response = browser.post("/auth/logout", headers={"x-csrf-token": csrf}, follow_redirects=False)
    remaining_session = browser.get("/auth/session")
    if (response.status_code == 503 and response.json()["error"]["code"] == "durability_compromised"
            and remaining_session.status_code == 200):
        raise AuditBehaviorFailure(
            "app-config-security-6", "Sign-out left the browser session active after a storage incident",
        )
    assert response.status_code == 303
    assert remaining_session.status_code == 401


def _funded_preflight(tmp_path, path, mode):
    settings = replace(Settings(), provider_config_file=path, paid_access_enabled=True, execution_mode=mode,
                       artifact_directory=tmp_path / f"{mode}_artifacts")
    app = create_app(f"sqlite:///{tmp_path / (mode + '.sqlite')}", settings=settings, initialize=True)
    try:
        with app.state.session_factory.begin() as session:
            for policy in lock_policies(session, "owner_local"):
                policy.spending_locked = False
                policy.limit_usd = "10"
                policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}
        with TestClient(app) as client:
            health = client.get("/health")
            assert health.status_code == 200 and health.json()["mode"] == mode
            meeting = create(client)
            quote = client.post(f"/api/meetings/{meeting['id']}/preflight",
                                json=command(expected_draft_revision=meeting["draft_revision"], mode="live"))
        with app.state.session_factory() as session:
            assert session.scalar(select(Run.id)) is None and session.scalar(select(Attempt.id)) is None
        return quote
    finally:
        app.state.engine.dispose()


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="app-config-security-7")
def test_app_config_security_7(tmp_path):
    path = _configuration(tmp_path)
    live = _funded_preflight(tmp_path, path, "live")
    assert live.status_code == 200 and live.json()["blockers"] == []

    simulated = _funded_preflight(tmp_path, path, "simulated")
    if simulated.status_code == 200 and simulated.json()["blockers"] == []:
        raise AuditBehaviorFailure(
            "app-config-security-7", "The simulated profile granted a live preflight despite its execution setting",
        )
    if simulated.status_code == 200:
        errors = simulated.json()["blockers"]
    else:
        assert simulated.status_code in {403, 409, 422}
        errors = simulated.json()["error"]
    assert any(term in json.dumps(errors).lower() for term in ("mode", "simulated", "execution"))


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="app-config-security-8")
def test_app_config_security_8(operator, capsys, monkeypatch, tmp_path):
    app, settings = operator
    path = _configuration(tmp_path)
    monkeypatch.setattr(ops, "Settings", lambda: replace(settings, provider_config_file=path, paid_access_enabled=True))
    documented_owner = "owner_synthetic_operator_known"
    mistyped_owner = "owner_synthetic_operator_typo"
    with app.state.session_factory.begin() as session:
        session.add(Owner(id=documented_owner))
        deployment, _ = lock_policies(session, documented_owner)
        deployment.spending_locked = True

    status, output = _cli(capsys, "spend-lock", "--unlock", "--owner", mistyped_owner)
    with app.state.session_factory() as session:
        locked = session.scalars(select(PolicyBucket.spending_locked).where(PolicyBucket.key == "deployment")).one()
    if status == 0 and output["owner_id"] == mistyped_owner and not locked:
        raise AuditBehaviorFailure(
            "app-config-security-8", "The operator accepted an unknown owner namespace and released the deployment lock",
        )
    assert status == 1 and output["status"] == "blocked" and locked
    control_status, control = _cli(capsys, "spend-lock", "--unlock", "--owner", documented_owner)
    assert control_status == 0 and control["owner_id"] == documented_owner and control["provider_requests"] == 0


def _upload_headers(meeting, data):
    return {
        "Content-Type": "text/plain", "X-Command-Id": str(uuid4()),
        "X-Expected-Revision": str(meeting["draft_revision"]), "X-Filename": "synthetic-quote.txt",
        "X-Content-SHA256": hashlib.sha256(data).hexdigest(),
    }


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="api-meetings-events-3")
def test_api_meetings_events_3(client, monkeypatch):
    meeting = create(client)
    data = b"Calibration workshop quote\n"
    route = f"/api/meetings/{meeting['id']}/uploads"
    entered = threading.Event()
    release = threading.Event()
    health_requested = threading.Event()
    on_event_loop = []
    original = artifacts.command_begin
    assert client.get("/health").status_code == 200

    def delayed_reservation(session, request, owner, command_id, kind, body):
        if kind == "upload_text":
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:
                on_event_loop.append(loop)
            entered.set()
            assert release.wait(timeout=10), "The synthetic owner lock was never released"
        return original(session, request, owner, command_id, kind, body)

    def health():
        health_requested.set()
        return client.get("/health")

    monkeypatch.setattr(artifacts, "command_begin", delayed_reservation)
    with ThreadPoolExecutor(max_workers=2) as executor:
        uploading = executor.submit(client.post, route, content=data, headers=_upload_headers(meeting, data))
        try:
            assert entered.wait(timeout=5), "The valid upload did not reach reservation"
            heartbeat = executor.submit(health)
            assert health_requested.wait(timeout=5)
            try:
                current = heartbeat.result(timeout=1)
                blocked = False
            except TimeoutError:
                blocked = True
        finally:
            release.set()
        upload = uploading.result(timeout=5)
        assert upload.status_code == 201 and upload.json()["status"] == "ready"
        assert heartbeat.result(timeout=5).status_code == 200
    if blocked and on_event_loop:
        raise AuditBehaviorFailure(
            "api-meetings-events-3", "A valid upload stalled an unrelated health request while awaiting its reservation",
        )
    assert not blocked, "Health stalled without the simulated DB wait running on the same event loop"
    assert current.json()["status"] == "ok"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="api-meetings-events-6")
def test_api_meetings_events_6(client, application):
    meetings = [create(client) for _ in range(2)]
    older, newer = sorted(meeting["id"] for meeting in meetings)
    now = utcnow()
    with application.state.session_factory.begin() as session:
        session.get(Meeting, older).created_at = now - timedelta(days=1)
        session.get(Meeting, newer).created_at = now
    first = client.get("/api/meetings", params={"limit": 1})
    assert first.status_code == 200
    first_page = first.json()
    assert len(first_page["items"]) == 1 and first_page["next_cursor"]
    second = client.get("/api/meetings", params={"limit": 1, "cursor": first_page["next_cursor"]})
    assert second.status_code == 200
    assert len(second.json()["items"]) == 1 and second.json()["next_cursor"] is None
    selected = [first_page["items"][0]["id"], second.json()["items"][0]["id"]]
    assert set(selected) == {older, newer}
    if selected == [older, newer]:
        raise AuditBehaviorFailure(
            "api-meetings-events-6", "Meeting history hid the newer comparison behind the first page",
        )
    assert selected == [newer, older]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="reuse-lineage-assessments-10")
def test_reuse_lineage_assessments_10(client):
    identity = "f3d307b3-2199-445d-9d5f-fac588e8e1d7"
    result = client.post("/api/meetings", json={
        "command_id": identity, "brief": sample_brief().model_dump(mode="json"),
    })
    assert result.status_code == 201
    lower = client.get(f"/api/commands/{identity}")
    upper = client.get(f"/api/commands/{identity.upper()}")
    assert lower.status_code == 200 and lower.json()["outcome"] == "committed"
    assert lower.json()["result"]["id"] == result.json()["id"]
    reconciliation = client.post(f"/api/commands/{identity.upper()}/abandon")
    assert reconciliation.status_code == 200 and reconciliation.json()["status"] == "committed"
    if upper.status_code == 404 and upper.json()["error"]["code"] == "command_not_observed":
        raise AuditBehaviorFailure(
            "reuse-lineage-assessments-10", "An uppercase UUID hid a committed receipt recognized by abandon",
        )
    assert upper.status_code == 200 and upper.json() == lower.json()


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="api-meetings-events-12")
def test_api_meetings_events_12(client):
    meeting = create(client)
    rejected_data = b"Technician\x92s installation estimate"
    headers = _upload_headers(meeting, rejected_data)
    route = f"/api/meetings/{meeting['id']}/uploads"
    first = client.post(route, headers=headers, content=rejected_data)
    assert first.status_code == 422 and first.json()["error"]["code"] == "upload_validation_failed"
    saved = client.get(f"/api/commands/{headers['X-Command-Id']}")
    assert saved.status_code == 200 and saved.json()["outcome"] == "committed"
    assert saved.json()["result"]["status"] == "failed"
    retry = client.post(route, headers=headers, content=rejected_data)
    if first.json()["error"]["command_outcome"] == "not_committed" and retry.status_code == 201:
        assert retry.json()["id"] == saved.json()["resource_id"]
        raise AuditBehaviorFailure(
            "api-meetings-events-12", "A committed rejected upload advertised an uncommitted result and retried as Created",
        )
    assert first.json()["error"]["command_outcome"] != "not_committed"
    assert retry.status_code == 422 and retry.json()["error"]["code"] == "upload_validation_failed"
