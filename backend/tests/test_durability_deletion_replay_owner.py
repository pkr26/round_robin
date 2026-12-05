"""Native deletion replay preserves protected failures and raw-read scope."""

import errno
import os
from pathlib import Path
from uuid import uuid4

import pytest

from backend.tests.test_durability_service_owner_histories import _artifact_case, _assert_gate, _install_outer_rollback_fault, _snapshot
from round_robin.database.models import ExportRecord, Meeting
from round_robin.operations.recovery import purge_pending


@pytest.mark.parametrize("cleanup", ["none", "local_errno", "database_error"])
def test_native_deletion_replay_preserves_classified_fault_and_gate(tmp_path, monkeypatch, cleanup):
    with _artifact_case(tmp_path) as (app, client, meeting, run_id, report_id):
        response = client.post(f"/api/runs/{run_id}/exports", json={"command_id": str(uuid4()), "report_id": report_id, "format": "json"})
        assert response.status_code == 200 and response.json()["status"] == "ready", response.text
        export_id = response.json()["id"]
        with app.state.session_factory() as session:
            row = session.get(ExportRecord, export_id)
            key = row.path
            fence = session.get(Meeting, meeting).execution_fence + 1
        app.state.record_deletion_manifest(meeting, "owner_local", fence)
        directory = app.state.settings.artifact_directory
        manifest = directory.parent / "deletion-manifest.jsonl"
        target = directory / key
        immutable = target.read_bytes()
        original = _snapshot(app, run_id)
        progress, real_unlink = [], Path.unlink

        def unlink(path, *args, **kwargs):
            if path == target:
                progress.append("native_mutation_fault")
                raise OSError(errno.EIO, "PRIVATE_REPLAY_MUTATION")
            return real_unlink(path, *args, **kwargs)

        caught = None
        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", unlink)
            _install_outer_rollback_fault(patch, directory, progress, cleanup)
            try:
                purge_pending(app.state.session_factory, directory, manifest)
            except Exception as error:
                caught = error
        assert progress == (["native_mutation_fault"] if cleanup == "none" else ["native_mutation_fault", "real_outer_rollback_completed"]), "invalid provisional replay schedule"
        # Observe the real service gate before checking exception provenance.
        _assert_gate(app, client, True)
        assert caught is not None and type(caught).__name__ == "DurableStorageFailure"
        assert caught.errno == errno.EIO and "PRIVATE_" not in str(caught)
        assert _snapshot(app, run_id) == original
        assert target.read_bytes() == immutable
        with app.state.session_factory() as session:
            row = session.get(ExportRecord, export_id)
            assert row.status == "ready" and row.path == key
            assert session.get(Meeting, meeting).deleted_at is None


def test_native_deletion_manifest_read_stays_local(tmp_path, monkeypatch):
    with _artifact_case(tmp_path) as (app, client, meeting, run_id, report):
        directory = app.state.settings.artifact_directory
        manifest = directory.parent / "deletion-manifest.jsonl"
        app.state.record_deletion_manifest(meeting, "owner_local", 1)
        progress, real_open = [], os.open

        def opening(path, flags, *args, **kwargs):
            if Path(path) == manifest and not flags & (os.O_WRONLY | os.O_RDWR):
                progress.append("native_manifest_read_fault")
                raise OSError(errno.EIO, "PRIVATE_REPLAY_READ")
            return real_open(path, flags, *args, **kwargs)

        caught = None
        with monkeypatch.context() as patch:
            patch.setattr(os, "open", opening)
            try:
                purge_pending(app.state.session_factory, directory, manifest)
            except Exception as error:
                caught = error
        assert progress == ["native_manifest_read_fault"], "invalid provisional manifest-read schedule"
        _assert_gate(app, client, False)
        # The native read adapter may sanitize to OperationError. It must not
        # become a classified storage mutation or acquire a durability gate.
        assert caught is not None and type(caught).__name__ != "DurableStorageFailure"
