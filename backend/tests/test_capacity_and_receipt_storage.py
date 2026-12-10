"""Capacity failures preserve service; replay receipts have bounded storage."""

from dataclasses import replace
from datetime import timedelta
import errno
import hashlib
import json
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from backend.tests.test_api import command, create, start
from backend.tests.test_orchestration import drain
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Command, PolicyBucket, ReportVersion, utcnow
from round_robin.dispatcher.service import dispatch_once
from round_robin.operations import recovery
from round_robin.operations.durability import marker_pending, storage_check
from round_robin.security.hosted import SESSION_COOKIE, create_session


@pytest.fixture
def application(tmp_path):
    settings = replace(Settings(), artifact_directory=tmp_path / "artifacts", durability_control_directory=tmp_path / "control")
    app = create_app(f"sqlite:///{tmp_path / 'api.db'}", settings=settings, initialize=True)
    yield app
    app.state.engine.dispose()


def _backup(application, destination):
    settings = application.state.settings
    return recovery.backup(application.state.engine, settings.artifact_directory, destination,
        settings.artifact_directory.parent / "deletion-manifest.jsonl", control_directory=settings.durability_control_directory)


@pytest.mark.parametrize("spending_locked", [False, True], ids=["fake-accounting-unlocked", "locked"])
def test_backup_capacity_refusal_preserves_service_and_accounting_choice(application, tmp_path, monkeypatch, spending_locked):
    with TestClient(application) as client:
        meeting = create(client)
        queued = start(client, meeting)
        assert queued.status_code == 202, queued.text
        with application.state.session_factory.begin() as session:
            # This is fake accounting state. The run is simulated and the
            # dispatch sender below records messages without running a worker.
            policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
            policy.spending_locked = spending_locked
        healthy = tmp_path / "healthy"
        assert _backup(application, healthy)["status"] == "backup_saved"
        saved = {str(path.relative_to(healthy)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in healthy.rglob("*") if path.is_file()}
        monkeypatch.setattr(recovery, "MAX_SNAPSHOT_BYTES", (healthy / "snapshot.json").stat().st_size - 1)
        for label in ("capacity-refusal", "capacity-refusal-again"):
            destination = tmp_path / label
            try:
                result = _backup(application, destination)
            except recovery.OperationError:
                assert not destination.exists()
            else:
                assert result["status"] in {"backup_saved", "backup_too_large", "backup_skipped"}, result
            assert not list(tmp_path.glob(".backup_pending_*"))
        current = client.get(f"/api/meetings/{meeting['id']}")
        edited = client.patch(f"/api/meetings/{meeting['id']}/draft", json=command(
            expected_revision=meeting["draft_revision"], brief={**meeting["draft"], "title": "Capacity control edit"}))
        other = client.post("/api/meetings", json=command(brief=meeting["draft"]))
        created_status = other.status_code
        ready = client.get("/ready")
        sent = []
        dispatch_once(session_factory=application.state.session_factory, sender=lambda *args: sent.append(args))
        with application.state.session_factory() as session:
            policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
            after = {"spending_locked": policy.spending_locked,
                "durability_compromised": bool(policy.metadata_json.get("durability_compromised")),
                "dispatch_locked": bool(policy.metadata_json.get("dispatch_locked")),
                "backup_failure_unresolved": bool(policy.metadata_json.get("backup_failure_unresolved"))}
        assert current.status_code == 200, current.text
        assert (edited.status_code, created_status, ready.status_code, bool(sent), after) == (
            200, 201, 200, True, {"spending_locked": spending_locked, "durability_compromised": False,
                "dispatch_locked": False, "backup_failure_unresolved": False}), {
                    "edited": edited.text, "ready": ready.text, "published": sent, "policy": after}
        assert not marker_pending(application.state.settings.artifact_directory,
            control_directory=application.state.settings.durability_control_directory)
        checked = storage_check(application.state.session_factory, application.state.settings.artifact_directory,
            clear=True, control_directory=application.state.settings.durability_control_directory)
        assert checked["status"] == "storage_checked" and checked["durability_gate_cleared"] is True, checked
        assert {str(path.relative_to(healthy)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in healthy.rglob("*") if path.is_file()} == saved


def test_actual_backup_write_error_still_closes_the_durability_gate(application, tmp_path, monkeypatch):
    with TestClient(application) as client:
        meeting = create(client)
        assert client.get("/ready").status_code == 200
        original = recovery._private_write

        def fail_snapshot(path, content):
            if path.name == "snapshot.json":
                raise OSError(errno.EIO, "synthetic failed backup write")
            return original(path, content)

        monkeypatch.setattr(recovery, "_private_write", fail_snapshot)
        with pytest.raises(OSError, match="synthetic failed backup write"):
            _backup(application, tmp_path / "broken")
        assert not (tmp_path / "broken").exists()
        assert not list(tmp_path.glob(".backup_pending_*"))
        assert client.get(f"/api/meetings/{meeting['id']}").status_code == 200
        assert client.get("/ready").status_code == 503
        blocked = client.patch(f"/api/meetings/{meeting['id']}/draft", json=command(
            expected_revision=meeting["draft_revision"], brief=meeting["draft"]))
        assert blocked.status_code == 503 and blocked.json()["error"]["code"] == "durability_compromised"
        assert marker_pending(application.state.settings.artifact_directory,
            control_directory=application.state.settings.durability_control_directory)


def _hosted_application(tmp_path):
    settings = replace(Settings(), artifact_directory=tmp_path / "artifacts", durability_control_directory=tmp_path / "control",
        development=False, hosted_enabled=True, public_origin="https://app.example", oidc_issuer="https://identity.example",
        oidc_client_id="synthetic-client", oidc_client_secret="synthetic-secret",
        command_hash_key="synthetic-persistent-hash-key-32-characters",
        invite_allowlist=(("https://identity.example", "mallory"), ("https://identity.example", "alice")),
        hosted_quotas_configured=True, private_storage_configured=True, retention_configured=True)
    return create_app(f"sqlite:///{tmp_path / 'api.db'}", settings=settings, initialize=True)


def _hosted_client(application, subject):
    token, csrf, _ = create_session(application.state.session_factory, application.state.settings, "https://identity.example", subject)
    client = TestClient(application, base_url="https://app.example")
    client.cookies.set(SESSION_COOKIE, token, domain="app.example", path="/")
    client.headers.update({"x-csrf-token": csrf, "origin": "https://app.example"})
    return client


@pytest.mark.parametrize("character", ["a", "\U0001f600"], ids=["ascii", "emoji"])
def test_assessment_receipt_bytes_scale_with_commands_while_exact_replay_survives_restart(tmp_path, monkeypatch, character):
    application = _hosted_application(tmp_path)
    try:
        with _hosted_client(application, "mallory") as client, _hosted_client(application, "alice") as other:
            meeting = create(client)
            started = start(client, meeting)
            assert started.status_code == 202, started.text
            run_id = started.json()["id"]
            drain(application.state.session_factory)
            endpoint = f"/api/runs/{run_id}/assessments"
            view = client.get(endpoint)
            assert view.status_code == 200, view.text
            target = next(item for item in view.json()["targets"] if item["target_type"] == "requirement")
            version = view.json()["run_version"]
            today = utcnow().astimezone(ZoneInfo(meeting["draft"]["timezone"])).date().isoformat()
            bodies, results, byte_totals = [], [], []
            for index in range(24):
                marker = f"Synthetic attestation {index:04d}: "
                body = command(expected_run_version=version, result="unknown", valid_until=today,
                    attestation=marker + character * (2000 - len(marker)),
                    **{key: target[key] for key in ("target_type", "option_id", "requirement_id", "target_hash", "reference_ids")})
                response = client.post(endpoint, json=body)
                assert response.status_code == 201, response.text
                version = response.json()["run_version"]
                bodies.append(body)
                results.append(response.json())
                if index in {0, 11, 23}:
                    immediate = client.post(endpoint, json=body)
                    assert immediate.status_code == 201 and immediate.json() == response.json(), immediate.text
                if index in {11, 23}:
                    with application.state.session_factory() as session:
                        receipts = list(session.scalars(select(Command).where(Command.command_type == "attest_inputs")))
                        byte_totals.append(sum(len(json.dumps(row.result).encode()) for row in receipts))
            # The current view expires, while replay keeps its original
            # historical selection and response bytes.
            from round_robin.api import assessments
            observed_at = utcnow()
            monkeypatch.setattr(assessments, "utcnow", lambda: observed_at + timedelta(days=2))
            current = client.get(endpoint)
            assert current.status_code == 200 and current.json()["current_items"] == [], current.text
            for index in (0, 11, 23):
                replay = client.post(endpoint, json=bodies[index])
                assert replay.status_code == 201 and replay.json() == results[index], replay.text
                lookup = client.get(f"/api/commands/{bodies[index]['command_id']}")
                assert lookup.status_code == 200 and lookup.json()["result"] == results[index], lookup.text
                hidden = other.get(f"/api/commands/{bodies[index]['command_id']}")
                assert hidden.status_code == 404, hidden.text
                abandoned = client.post(f"/api/commands/{bodies[index]['command_id']}/abandon")
                assert abandoned.status_code == 200 and abandoned.json()["status"] == "committed", abandoned.text
                assert abandoned.json()["result"] == results[index]
            with application.state.session_factory() as session:
                reports_before = list(session.scalars(select(ReportVersion.id).where(ReportVersion.run_id == run_id)))
                last = session.get(Command, (results[-1]["items"][-1]["actor_id"], bodies[-1]["command_id"]))
                assert last is not None
                persisted_last = json.dumps(last.result)
            current = client.get(endpoint)
            assert current.status_code == 200 and len(current.json()["items"]) == 24, current.text
            earlier_note_copied = "Synthetic attestation 0000:" in persisted_last
            client_cookies = dict(client.cookies)
            client_headers = {key: client.headers[key] for key in ("x-csrf-token", "origin")}
        # A new application/session-factory resolves the same historical view.
        restarted = create_app(f"sqlite:///{tmp_path / 'api.db'}", settings=application.state.settings, initialize=False)
        try:
            with TestClient(restarted, base_url="https://app.example") as client:
                client.cookies.update(client_cookies)
                client.headers.update(client_headers)
                for index in (0, 11, 23):
                    replay = client.post(endpoint, json=bodies[index])
                    assert replay.status_code == 201 and replay.json() == results[index], replay.text
                conflict = client.post(endpoint, json={**bodies[0], "attestation": "Changed command body"})
                assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "command_conflict"
                with restarted.state.session_factory() as session:
                    assert list(session.scalars(select(ReportVersion.id).where(ReportVersion.run_id == run_id))) == reports_before
                deleted = client.request("DELETE", f"/api/meetings/{meeting['id']}", json=command())
                assert deleted.status_code == 200, deleted.text
                gone = client.post(endpoint, json=bodies[0])
                assert gone.status_code == 410, gone.text
        finally:
            restarted.state.engine.dispose()
        assert (earlier_note_copied, byte_totals[1] <= byte_totals[0] * 2.2) == (False, True), {
            "copied_earlier_note": earlier_note_copied, "receipt_bytes_at_12_and_24": byte_totals}
    finally:
        application.state.engine.dispose()
