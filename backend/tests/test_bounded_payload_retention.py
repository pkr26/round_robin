"""Offline behavior candidate for bounded retention and retained read/replay safety."""

from copy import deepcopy
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.tests.test_api import command, create
from backend.tests.test_capacity_and_receipt_storage import application
from backend.tests.test_orchestration import drain, factory, seed
from round_robin.database.command_receipts import receipt_digest
from round_robin.database.models import Attempt, BudgetOperation, Command, Event, Outbox, PolicyBucket, ReportVersion, Run, Step, utcnow
from round_robin.operations import retention
from round_robin.operations.maintenance import maintenance
from round_robin.reports.read_adapters import read_runtime_report
from round_robin.security.hosted import digest


def test_expired_receipt_keeps_original_uuid_committed_through_replay_get_and_abandon(application):
    now = utcnow()
    with TestClient(application) as client:
        meeting = create(client)
        body = command(expected_revision=meeting["draft_revision"],
            brief={**meeting["draft"], "title": "Retained original action"})
        path = f"/api/meetings/{meeting['id']}/draft"
        saved = client.patch(path, json=body)
        assert saved.status_code == 200, saved.text
        with application.state.session_factory.begin() as session:
            row = session.scalar(select(Command).where(Command.command_id == body["command_id"]))
            identity = (row.owner_id, row.command_id)
            original = deepcopy(row.result)
            binding = (row.body_hash, row.command_type, row.status_code, row.resource_id, row.gone)
            row.created_at = now - timedelta(days=31)
        result = maintenance(application.state.session_factory, application.state.settings.artifact_directory, now=now)
        assert result["compacted_commands"] == 1
        replay = client.patch(path, json=body)
        assert replay.status_code == 409, replay.text
        assert replay.json()["error"]["code"] == "committed_receipt_unavailable"
        assert replay.json()["error"]["command_outcome"] == "committed"
        received = client.get(f"/api/commands/{body['command_id']}")
        assert received.status_code == 200 and received.json()["outcome"] == "committed"
        assert received.json()["result"]["receipt_expired"] is True
        abandoned = client.post(f"/api/commands/{body['command_id']}/abandon")
        assert abandoned.status_code == 200 and abandoned.json()["status"] == "committed", abandoned.text
        changed = {**body, "brief": {**body["brief"], "title": "Different action with same UUID"}}
        assert client.patch(path, json=changed).json()["error"]["code"] == "command_conflict"
        with application.state.session_factory() as session:
            row = session.get(Command, identity)
            assert row.result == {"receipt_expired": True, "result_sha256": receipt_digest(original)}
            assert (row.body_hash, row.command_type, row.status_code, row.resource_id, row.gone) == binding


def test_only_finished_outbox_older_than_last_publication_is_removed(factory, tmp_path):
    now = utcnow()
    run_id = seed(factory)
    old, edge = now - timedelta(days=8), now - timedelta(days=7)
    cases = [("old_done", "done", old, old), ("old_cancelled", "cancelled", old, None),
        ("pending", "pending", old, None), ("published", "published", old, old),
        ("recently_published", "done", old, now), ("edge", "done", edge, None)]
    with factory.begin() as session:
        for identity, status, due, published in cases:
            session.add(Outbox(id=identity, run_id=run_id, status=status,
                kind="advance", due_at=due, published_at=published, payload={"retained": identity}))
    assert maintenance(factory, tmp_path / "artifacts", now=now)["purged_outbox"] == 2
    with factory() as session:
        for identity, _, _, _ in cases:
            assert (session.get(Outbox, identity) is None) is (identity in {"old_done", "old_cancelled"})


def test_settled_terminal_packets_shrink_while_saved_reports_and_unknown_liability_survive(factory, tmp_path):
    now = utcnow()
    run_id = seed(factory)
    drain(factory)
    with factory.begin() as session:
        run = session.get(Run, run_id)
        assert run.status == "completed"
        report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id))
        report_id, report_body = report.id, deepcopy(read_runtime_report(session, report))
        configuration = deepcopy(run.configuration)
        steps = {row.id: deepcopy(row.result_json) for row in session.scalars(select(Step).where(Step.run_id == run_id))}
        events = {row.id: deepcopy(row.payload) for row in session.scalars(select(Event).where(Event.run_id == run_id))}
        attempts = list(session.scalars(select(Attempt).where(Attempt.run_id == run_id).order_by(Attempt.id)))
        original = {row.id: (deepcopy(row.request_json), deepcopy(row.response_json), deepcopy(row.configuration)) for row in attempts}
        unresolved = attempts[-1]
        unresolved.usage_certainty = "unknown"
        session.get(BudgetOperation, unresolved.id).status = "unknown"
        for row in attempts:
            row.completed_at = now - timedelta(days=31)
        unresolved_id = unresolved.id
        money = {row.id: (row.reserved_usd, row.settled_usd, row.status, deepcopy(row.metadata_json))
            for row in session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id))}
    result = maintenance(factory, tmp_path / "artifacts", now=now)
    assert result["compacted_attempt_requests"] == len(original) - 1
    with factory() as session:
        assert read_runtime_report(session, session.get(ReportVersion, report_id)) == report_body
        assert session.get(Run, run_id).configuration == configuration
        assert {row.id: row.result_json for row in session.scalars(select(Step).where(Step.run_id == run_id))} == steps
        assert {row.id: row.payload for row in session.scalars(select(Event).where(Event.run_id == run_id))} == events
        assert {row.id: (row.reserved_usd, row.settled_usd, row.status, row.metadata_json)
            for row in session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id))} == money
        for identity, (packet, response, provenance) in original.items():
            row = session.get(Attempt, identity)
            assert row.response_json == response and row.configuration == provenance
            if identity == unresolved_id:
                assert row.request_json == packet
            else:
                assert row.request_json == {"request_payload_expired": True, "request_sha256": receipt_digest(packet),
                    "stage": packet["stage"], "role": packet["role"], "allowed_reference_ids": packet["allowed_reference_ids"]}
    assert maintenance(factory, tmp_path / "artifacts", now=now)["compacted_attempt_requests"] == 0


def _session_data(now, *, subject="synthetic"):
    issuer = "https://synthetic-identity.example"
    return {"kind": "session", "issuer": issuer, "subject": subject,
        "owner_id": "owner_" + digest(issuer + "\0" + subject)[:48], "csrf_token": "synthetic-csrf",
        "created_at": (now - timedelta(hours=1)).isoformat(),
        "last_seen_at": (now - timedelta(minutes=1)).isoformat(),
        "expires_at": (now + timedelta(hours=11)).isoformat(), "revoked": False}


def test_security_cursor_passes_valid_low_ids_and_preserves_other_policy_buckets(factory, tmp_path):
    now = utcnow()
    preserved = {"daily_usd": "7", "unresolved_liability": "do not alter"}
    with factory.begin() as session:
        for index in range(105):
            session.add(PolicyBucket(id=f"a_valid_{index:03}", key=f"session:valid_{index:03}", metadata_json=_session_data(now)))
        expired = _session_data(now)
        expired["last_seen_at"] = (now - timedelta(minutes=30)).isoformat()
        absolute = _session_data(now)
        absolute["created_at"] = (now - timedelta(hours=12)).isoformat()
        malformed = _session_data(now)
        malformed["expires_at"] = "invalid+45:00"
        revoked = {**_session_data(now), "revoked": True}
        for index, data in enumerate((expired, absolute, malformed, revoked)):
            session.add(PolicyBucket(id=f"z_expired_{index}", key=f"session:expired_{index}", metadata_json=data))
        session.add(PolicyBucket(id="z_login", key="login:expired", metadata_json={"kind": "login", "state": {}, "expires_at": (now - timedelta(seconds=1)).isoformat()}))
        session.add(PolicyBucket(id="z_owner", key="owner:session:preserved", metadata_json=deepcopy(preserved)))
    first = maintenance(factory, tmp_path / "artifacts", now=now)
    assert first["scanned_security_rows"] == 100 and first["expired_sessions"] == 0
    second = maintenance(factory, tmp_path / "artifacts", now=now)
    assert second["expired_sessions"] == 4 and second["expired_login_states"] == 1
    with factory() as session:
        assert session.get(PolicyBucket, "a_valid_000") is not None
        assert session.get(PolicyBucket, "a_valid_104") is not None
        assert session.get(PolicyBucket, "z_owner").metadata_json == preserved
        assert session.get(PolicyBucket, "z_expired_0") is None


def test_retention_rolls_back_then_late_stale_writer_cannot_replace_expired_receipt(factory, tmp_path, monkeypatch):
    now = utcnow()
    identity = ("owner_test", str(uuid4()))
    original = {"private": "original payload"}
    with factory.begin() as session:
        session.add(Command(owner_id=identity[0], command_id=identity[1], command_type="saved_action",
            body_hash="a" * 64, result=deepcopy(original), created_at=now - timedelta(days=31)))
    with monkeypatch.context() as patch:
        def fail_after_command_compaction(*args):
            raise RuntimeError("synthetic transaction rollback")
        patch.setattr(retention, "_purge_outbox", fail_after_command_compaction)
        with pytest.raises(RuntimeError, match="synthetic transaction rollback"):
            maintenance(factory, tmp_path / "artifacts", now=now)
    with factory() as session:
        assert session.get(Command, identity).result == original
    with factory() as stale:
        loaded = stale.get(Command, identity)
        stale.commit()
        assert maintenance(factory, tmp_path / "artifacts", now=now)["compacted_commands"] == 1
        assert loaded.result == original
        with stale.begin():
            retention.update_command_result(stale, *identity, {"private": "late finalizer payload"})
    with factory() as session:
        assert session.get(Command, identity).result == {"receipt_expired": True, "result_sha256": receipt_digest(original)}
