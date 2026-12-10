"""Capacity alerts preserve prior durability authority across data shapes."""

from dataclasses import replace
import errno
from uuid import uuid4

from fastapi.testclient import TestClient
from hypothesis import HealthCheck, example, given, settings, strategies as st
import pytest
from sqlalchemy import select

from backend.tests.test_api import command, create
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import PolicyBucket
from round_robin.database.services import lock_policies
from round_robin.operations import recovery
from round_robin.operations.durability import marker_pending


@settings(max_examples=8, deadline=None, derandomize=True, database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture])
@example(title="Supplier \U0001f600" * 8, spending_locked=False, damaged=False, fraction=1)
@example(title="Supplier é", spending_locked=True, damaged=True, fraction=2)
@given(title=st.text(alphabet="Supplier abcé\U0001f600", min_size=1, max_size=80),
    spending_locked=st.booleans(), damaged=st.booleans(), fraction=st.integers(1, 8))
def test_capacity_refusal_preserves_prior_backup_and_gate(tmp_path, monkeypatch,
        title, spending_locked, damaged, fraction):
    directory = tmp_path / uuid4().hex
    directory.mkdir()
    configured = replace(Settings(), artifact_directory=directory / "artifacts",
        durability_control_directory=directory / "control")
    app = create_app(f"sqlite:///{directory / 'api.db'}", settings=configured, initialize=True)
    manifest = directory / "deletion-manifest.jsonl"

    def backup(destination):
        return recovery.backup(app.state.engine, configured.artifact_directory,
            destination, manifest, control_directory=configured.durability_control_directory)

    try:
        with TestClient(app) as client:
            meeting = create(client)
            changed = client.patch(f"/api/meetings/{meeting['id']}/draft", json=command(
                expected_revision=meeting["draft_revision"], brief={**meeting["draft"], "title": "Choice " + title}))
            assert changed.status_code == 200, changed.text
            with app.state.session_factory.begin() as session:
                deployment, _ = lock_policies(session, "owner_local")
                deployment.spending_locked = spending_locked
            saved = directory / "saved"
            assert backup(saved)["status"] == "backup_saved"
            saved_bytes = (saved / "snapshot.json").read_bytes()
            if damaged:
                original = recovery._private_write

                def fail_snapshot(path, content):
                    if path.name == "snapshot.json":
                        raise OSError(errno.EIO, "synthetic snapshot write failure")
                    return original(path, content)

                with monkeypatch.context() as patch:
                    patch.setattr(recovery, "_private_write", fail_snapshot)
                    with pytest.raises(OSError, match="synthetic snapshot"):
                        backup(directory / "io-failed")
            with app.state.session_factory() as session:
                policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
                before = policy.spending_locked, dict(policy.metadata_json)
            pending_before = marker_pending(configured.artifact_directory,
                control_directory=configured.durability_control_directory)
            limit = max(1, len(saved_bytes) // fraction - 1)
            with monkeypatch.context() as patch:
                patch.setattr(recovery, "MAX_SNAPSHOT_BYTES", limit)
                with pytest.raises(recovery.OperationError) as caught:
                    backup(directory / "too-large")
            with app.state.session_factory() as session:
                policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
                assert (policy.spending_locked, policy.metadata_json) == before
            assert marker_pending(configured.artifact_directory,
                control_directory=configured.durability_control_directory) == pending_before
            assert client.get("/ready").status_code == (503 if damaged else 200)
            assert (saved / "snapshot.json").read_bytes() == saved_bytes
            assert not (directory / "too-large").exists()
            assert not list(directory.glob(".backup_pending_*"))
            alert = caught.value.as_result()
            assert alert["status"] == "backup_too_large" and alert["saved"] is False
            assert alert["limit_bytes"] == limit < alert["observed_bytes"]
            assert alert["last_verified_backup"]["sha256"] == before[1]["last_verified_backup_hash"]
    finally:
        app.state.engine.dispose()
