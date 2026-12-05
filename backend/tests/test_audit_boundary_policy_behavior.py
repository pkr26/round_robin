"""Configuration, local middleware, and test portability checks."""

import asyncio
from datetime import timedelta
from pathlib import Path
import json
import os
import subprocess
import sys
import warnings

from fastapi.responses import RedirectResponse
import pytest
from sqlalchemy import event, select
from sqlalchemy.dialects import postgresql

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import application, client, command
from backend.tests.test_artifacts_api import artifacts
from backend.tests.test_hosted import hosted, session_client
from backend.tests.test_raster_decoder_mutation_regressions import test_orientation_changes_actual_pixels_before_exif_removal as orientation_roundtrip
from round_robin.app import JsonBodyLimit
from round_robin.configuration import Settings
from round_robin.database.models import PolicyBucket, utcnow
from round_robin.fixtures import sample_brief
from round_robin.operations import durability
from round_robin.operations.maintenance import maintenance
from round_robin.security import hosted as hosted_security


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="app-config-security-1")
def test_app_config_security_1(hosted, monkeypatch):
    class OfflineIdentityProvider:
        async def authorize_redirect(self, request, redirect):
            return RedirectResponse("/synthetic-sign-in")

    monkeypatch.setattr(hosted.state, "oidc", OfflineIdentityProvider())
    signed_in, _, _, _ = session_client(hosted)
    control = signed_in.get("/auth/login", follow_redirects=False)
    assert control.status_code in {302, 303, 307}
    assert control.headers["location"] == "/synthetic-sign-in"
    # A single pre-existing reservation models a deployment at its quota.
    # No reservation is created through anonymous traffic in this fixture.
    with hosted.state.session_factory.begin() as session:
        for row in session.scalars(select(PolicyBucket).where(PolicyBucket.key.startswith("login:"))):
            session.delete(row)
        session.add(PolicyBucket(
            id="synthetic_occupied_reservation", key="login:synthetic_reservation", limit_usd="0",
            spending_locked=True, metadata_json={
                "kind": "login", "expires_at": (utcnow() + timedelta(minutes=5)).isoformat(), "state": {},
            },
        ))
    # A fresh session for the same invited browser has no earlier reservation.
    waiting, _, _, _ = session_client(hosted)
    assert waiting.get("/auth/session").status_code == 200
    monkeypatch.setattr(hosted_security, "MAX_LOGIN_STATES", 1)
    refreshed = waiting.get("/auth/login", follow_redirects=False)
    if refreshed.status_code == 429 and refreshed.json()["error"]["code"] == "login_capacity_exhausted":
        raise AuditBehaviorFailure(
            "app-config-security-1", "One independent pending login prevented the invited account's ordinary sign-in",
        )
    assert refreshed.status_code in {302, 303, 307}
    assert refreshed.headers["location"] == "/synthetic-sign-in"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="app-config-security-3")
def test_app_config_security_3(hosted, monkeypatch):
    at = utcnow()
    clock = at
    monkeypatch.setattr(hosted_security, "utcnow", lambda: clock)
    browser, _, csrf, _ = session_client(hosted, now=at)
    created = browser.post("/api/meetings", headers={"x-csrf-token": csrf},
                           json=command(brief=sample_brief().model_dump(mode="json")))
    assert created.status_code == 201
    meeting_id = created.json()["id"]
    preflight = browser.post(f"/api/meetings/{meeting_id}/preflight", headers={"x-csrf-token": csrf},
                             json=command(expected_draft_revision=1))
    assert preflight.status_code == 200
    started = browser.post(f"/api/meetings/{meeting_id}/runs", headers={"x-csrf-token": csrf},
                            json=command(expected_draft_revision=1, preflight_id=preflight.json()["id"]))
    assert started.status_code == 202
    route = f"/api/runs/{started.json()['id']}/snapshot"
    clock = at + timedelta(minutes=20)
    assert browser.get(route).status_code == 200
    clock = at + timedelta(minutes=35)
    only_background = browser.get(route)
    fresh, _, _, _ = session_client(hosted, "bob", now=at)
    assert fresh.get("/auth/session").status_code == 401, "An idle browser without polling must expire"
    if only_background.status_code == 200:
        raise AuditBehaviorFailure(
            "app-config-security-3", "Passive workspace checks renewed an otherwise idle session",
        )
    assert only_background.status_code == 401 and only_background.json()["error"]["code"] == "session_expired"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="app-config-security-4")
def test_app_config_security_4():
    async def local_decision(path, media_type):
        transmitted = []

        async def downstream(scope, receive, send):
            message = await receive()
            assert message["body"] == b"{}"
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body", "body": b""})

        async def slow_receive():
            await asyncio.sleep(0.03)
            return {"type": "http.request", "body": b"{}", "more_body": False}

        async def capture(message):
            transmitted.append(message)

        middleware = JsonBodyLimit(downstream)
        middleware.timeout_seconds = 0.005
        scope = {"type": "http", "method": "POST", "path": path, "headers": [(b"content-type", media_type)]}
        await middleware(scope, slow_receive, capture)
        return next(message["status"] for message in transmitted if message["type"] == "http.response.start")

    assert asyncio.run(local_decision("/api/meetings", b"application/json")) == 408
    assert asyncio.run(local_decision("/api/meetings/synthetic/uploads", b"text/plain")) == 204
    guarded_json = asyncio.run(local_decision("/api/meetings/synthetic/uploads", b"application/json"))
    if guarded_json == 204:
        raise AuditBehaviorFailure(
            "app-config-security-4", "The upload exception exempted a plain JSON body from its ordinary time limit",
        )
    assert guarded_json == 408


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="api-meetings-events-9")
def test_api_meetings_events_9(artifacts):
    app, browser, _, run_id, saved = artifacts
    statements = []

    def trace(state):
        if state.is_select:
            rendered = " ".join(str(state.statement.compile(dialect=postgresql.dialect())).split()).lower()
            if "from runs " in rendered:
                statements.append(rendered)

    sessions = app.state.session_factory
    event.listen(sessions, "do_orm_execute", trace)
    try:
        assert browser.get(f"/api/runs/{run_id}").status_code == 200
        control = list(statements)
        statements.clear()
        snapshot = browser.get(f"/api/runs/{run_id}/snapshot")
    finally:
        event.remove(sessions, "do_orm_execute", trace)
    assert snapshot.status_code == 200 and snapshot.json()["report"] == saved
    assert control and all("for update" not in query for query in control)
    assert statements
    if any("for update" in query for query in statements):
        raise AuditBehaviorFailure(
            "api-meetings-events-9", "The periodically read workspace resource requested an exclusive run row lock",
        )
    assert all("for update" not in query for query in statements)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="operations-recovery-9")
def test_operations_recovery_9(application, monkeypatch, tmp_path):
    source = tmp_path / "execution"
    operator = tmp_path / "operator"
    source.mkdir()
    operator.mkdir()
    monkeypatch.delenv("ROUND_ROBIN_ARTIFACT_DIRECTORY", raising=False)
    monkeypatch.delenv("ROUND_ROBIN_DURABILITY_CONTROL_DIRECTORY", raising=False)
    monkeypatch.chdir(source)
    config = Settings()
    durability.mark_failure(application.state.session_factory, "artifact_storage_failed",
                            artifact_directory=config.artifact_directory)
    assert durability.marker_pending(config.artifact_directory)
    monkeypatch.chdir(operator)
    if not durability.marker_pending(config.artifact_directory) and not config.artifact_directory.is_absolute():
        raise AuditBehaviorFailure(
            "operations-recovery-9", "The same configured storage failed to find a durability marker after the working directory changed",
        )
    assert durability.marker_pending(config.artifact_directory)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="persistence-schema-8")
def test_persistence_schema_8(hosted):
    old = utcnow() - timedelta(days=14)
    expired, _, _, _ = session_client(hosted, "alice", now=old)
    active, _, _, _ = session_client(hosted, "bob")
    assert expired.get("/auth/session").status_code == 401
    assert active.get("/auth/session").status_code == 200
    sessions = hosted.state.session_factory
    settings = hosted.state.settings
    with sessions() as session:
        before = set(session.scalars(select(PolicyBucket.key).where(PolicyBucket.key.startswith("session:"))))
    assert len(before) == 2
    maintenance(sessions, settings.artifact_directory)
    assert expired.get("/auth/session").status_code == 401
    assert active.get("/auth/session").status_code == 200
    with sessions() as session:
        retained = set(session.scalars(select(PolicyBucket.key).where(PolicyBucket.key.startswith("session:"))))
    if retained == before:
        raise AuditBehaviorFailure(
            "persistence-schema-8", "Maintenance retained a two-week-old expired hosted session in the policy ledger",
        )
    assert len(retained) <= 1


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="security-7")
def test_security_7(hosted, client):
    local = {route.path for route in client.app.routes if hasattr(route, "path")}
    assert "/openapi.json" in local
    hosted_paths = {route.path for route in hosted.routes if hasattr(route, "path")}
    if {"/docs", "/redoc", "/openapi.json"} <= hosted_paths:
        raise AuditBehaviorFailure(
            "security-7", "Hosted startup enabled framework documentation endpoints from the development profile",
        )
    assert not {"/docs", "/redoc", "/openapi.json"} & hosted_paths


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tests-slice-4-10")
def test_tests_slice_4_10():
    with warnings.catch_warnings(record=True) as recorded:
        warnings.simplefilter("always", DeprecationWarning)
        orientation_roundtrip()
    obsolete = [warning for warning in recorded if isinstance(warning.message, DeprecationWarning)
                and "getdata" in str(warning.message).lower() and "pillow" in str(warning.message).lower()]
    if obsolete:
        raise AuditBehaviorFailure(
            "tests-slice-4-10", "The raster orientation test invokes a Pillow method slated for removal",
        )
    assert not [message for message in recorded if "getdata" in str(message.message).lower()]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tests-slice-6-9")
def test_tests_slice_6_9(tmp_path):
    project = Path(__file__).resolve().parents[2]
    plugin = tmp_path / "report_imports.py"
    report = tmp_path / "modules.json"
    plugin.write_text(
        "from pathlib import Path\nimport json\nimport sys\n"
        "def pytest_sessionfinish(session):\n"
        "    names = ('backend.tests.test_orchestration', 'test_orchestration')\n"
        "    modules = {name: sys.modules[name] for name in names if name in sys.modules}\n"
        "    identities = {name: [str(Path(module.__file__).resolve()), id(module)] for name, module in modules.items()}\n"
        f"    Path({str(report)!r}).write_text(json.dumps(identities))\n",
        encoding="utf-8",
    )
    env = {**os.environ, "PYTHONPATH": str(tmp_path)}
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "report_imports",
         "backend/tests/test_orchestration.py", "backend/tests/test_controller_unavailable_audit.py"],
        cwd=project, env=env, capture_output=True, text=True, timeout=20,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    aliases = json.loads(report.read_text())
    if len(aliases) == 2 and len({value[0] for value in aliases.values()}) == 1:
        if len({value[1] for value in aliases.values()}) == 2:
            raise AuditBehaviorFailure(
                "tests-slice-6-9", "Pytest loaded the same fixture provider under two independent module objects",
            )
    assert len({value[1] for value in aliases.values()}) <= 1
