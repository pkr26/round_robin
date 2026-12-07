"""Draft native owner histories; reachability requires later authorized proof."""

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import errno
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from fastapi.testclient import TestClient
from hypothesis import example, given, settings, strategies as st
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import SessionTransaction, sessionmaker

import round_robin.app
from backend.tests.test_api import create, start
from backend.tests.test_image_provider import synthetic_image_configuration
from backend.tests.test_image_worker import FakeImageAdapter, seed_image
from backend.tests.test_orchestration import drain
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, Base, BudgetOperation, ExportRecord, Meeting, PolicyBucket, ReportVersion, Run, utcnow
from round_robin.database.visual_models import DesignOperation, DesignSession
from round_robin.operations import durability
from round_robin.operations.maintenance import maintenance
from round_robin.providers.images import load_image_configuration
from round_robin.reports.storage import ArtifactStore
from round_robin.storage_failures import DurableStorageFailure
from round_robin.worker import image_tasks


@contextmanager
def _artifact_case(parent):
    with TemporaryDirectory(prefix="service-owner-", dir=parent) as name:
        directory = Path(name)
        configuration = replace(Settings(), artifact_directory=directory / "private", durability_control_directory=directory / "control")
        app = create_app(f"sqlite:///{directory / 'native.sqlite'}", settings=configuration, initialize=True)
        try:
            with TestClient(app, raise_server_exceptions=False) as client:
                meeting = create(client)
                accepted = start(client, meeting)
                assert accepted.status_code == 202, accepted.text
                identity = accepted.json()["id"]
                drain(app.state.session_factory)
                with app.state.session_factory() as session:
                    run = session.get(Run, identity)
                    report = session.scalars(select(ReportVersion).where(ReportVersion.run_id == identity)).one()
                    assert run.status == "completed"
                    report_id = report.id
                yield app, client, meeting["id"], identity, report_id
        finally:
            app.state.engine.dispose()


def _snapshot(app, run_id):
    with app.state.session_factory() as session:
        report_bytes = session.connection().exec_driver_sql("SELECT CAST(content AS BLOB) FROM report_versions WHERE run_id = ? ORDER BY version", (run_id,)).all()
        return {
            "reports": [tuple(row) for row in report_bytes],
            "attempts": [(row.id, row.status, deepcopy(row.response_json)) for row in session.scalars(select(Attempt).where(Attempt.run_id == run_id).order_by(Attempt.id))],
            "money": [(row.id, row.status, row.reserved_usd, row.settled_usd, deepcopy(row.metadata_json)) for row in session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id).order_by(BudgetOperation.id))],
        }


def _install_outer_rollback_fault(patch, directory, progress, cleanup):
    real_rollback = SessionTransaction.rollback

    def rollback(transaction, *args, **kwargs):
        target = cleanup != "none" and transaction.parent is None and transaction.session.info.get("artifact_directory") == directory and progress == ["native_mutation_fault"]
        result = real_rollback(transaction, *args, **kwargs)
        if target:
            progress.append("real_outer_rollback_completed")
            if cleanup == "database_error":
                raise OperationalError("synthetic cleanup acknowledgement", {}, Exception("synthetic"))
            raise OSError(errno.EIO if cleanup == "raw_eio" else errno.EMFILE, "PRIVATE_CLEANUP_SENTINEL")
        return result

    patch.setattr(SessionTransaction, "rollback", rollback)


def _assert_gate(app, client, expected):
    configuration = app.state.settings
    marker = durability.marker_pending(configuration.artifact_directory, control_directory=configuration.durability_control_directory)
    ready = client.get("/ready")
    fresh = client.post("/api/meetings", json={"command_id": str(uuid4()), "brief": create_brief()})
    assert marker is expected
    assert ready.status_code == (503 if expected else 200), ready.text
    assert fresh.status_code == (503 if expected else 201), fresh.text
    with app.state.session_factory() as session:
        deployment = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        assert bool(deployment.metadata_json.get("durability_compromised")) is expected
        assert bool(deployment.metadata_json.get("dispatch_locked")) is expected


def create_brief():
    from round_robin.fixtures import sample_brief
    return sample_brief().model_dump(mode="json")


def _owner_history(parent, monkeypatch, *, owner, primary, cleanup):
    with _artifact_case(parent) as (app, client, meeting_id, run_id, report_id):
        original = _snapshot(app, run_id)
        directory = app.state.settings.artifact_directory
        progress = []
        expected = primary != errno.EMFILE
        target = None
        if owner == "retention":
            response = client.post(f"/api/runs/{run_id}/exports", json={"command_id": str(uuid4()), "report_id": report_id, "format": "json"})
            assert response.status_code == 200 and response.json()["status"] == "ready", response.text
            export_id = response.json()["id"]
            with app.state.session_factory.begin() as session:
                row = session.get(ExportRecord, export_id)
                row.created_at = utcnow() - timedelta(days=8)
                key = row.path
            target = directory / key
            immutable_bytes = target.read_bytes()
        real_open, real_unlink = os.open, Path.unlink

        def opening(path, flags, *args, **kwargs):
            if owner == "deletion" and Path(path).name == "deletion-manifest.jsonl" and flags & os.O_APPEND:
                progress.append("native_mutation_fault")
                raise OSError(primary, "PRIVATE_MUTATION_SENTINEL")
            return real_open(path, flags, *args, **kwargs)

        def unlink(path, *args, **kwargs):
            if owner == "retention" and path == target:
                progress.append("native_mutation_fault")
                raise OSError(primary, "PRIVATE_MUTATION_SENTINEL")
            return real_unlink(path, *args, **kwargs)

        caught = None
        with monkeypatch.context() as patch:
            patch.setattr(os, "open", opening)
            patch.setattr(Path, "unlink", unlink)
            _install_outer_rollback_fault(patch, directory, progress, cleanup)
            if owner == "deletion":
                response = client.request("DELETE", f"/api/meetings/{meeting_id}", json={"command_id": str(uuid4())})
            else:
                try:
                    maintenance(app.state.session_factory, directory)
                except Exception as error:
                    caught = error
        assert progress == (["native_mutation_fault"] if cleanup == "none" else ["native_mutation_fault", "real_outer_rollback_completed"]), "invalid native fault/rollback schedule"
        _assert_gate(app, client, expected)
        assert _snapshot(app, run_id) == original
        with app.state.session_factory() as session:
            assert session.get(Meeting, meeting_id).deleted_at is None
            if owner == "retention":
                row = session.get(ExportRecord, export_id)
                assert row.status == "ready" and row.path == key
        if owner == "deletion":
            assert response.status_code == 503 and "PRIVATE_" not in response.text
        else:
            assert caught is not None
            assert target.read_bytes() == immutable_bytes
            if expected:
                assert type(caught).__name__ == "DurableStorageFailure" and caught.errno == primary
                assert "PRIVATE_" not in str(caught)


def test_native_mutation_owner_cleanup_histories(tmp_path, monkeypatch):
    @settings(max_examples=8, deadline=None)
    @given(owner=st.sampled_from(["deletion", "retention"]), primary=st.sampled_from([errno.EIO, errno.ENOSPC, errno.EDQUOT, errno.EMFILE]), cleanup=st.sampled_from(["none", "local_errno", "raw_eio", "database_error"]))
    @example(owner="deletion", primary=errno.EIO, cleanup="database_error")
    @example(owner="retention", primary=errno.ENOSPC, cleanup="local_errno")
    @example(owner="deletion", primary=errno.EMFILE, cleanup="raw_eio")
    def exercise(owner, primary, cleanup):
        _owner_history(tmp_path, monkeypatch, owner=owner, primary=primary, cleanup=cleanup)

    exercise()


def _orphan_retention_history(parent, monkeypatch, *, pending, unlink_errno, close_errno):
    with _artifact_case(parent) as (app, client, _, run_id, _):
        directory = ArtifactStore(app.state.settings.artifact_directory).directory
        key = f"export_{uuid4().hex}.bin"
        completed, temporary = directory / key, directory / (key + ".pending")
        target, retained = (temporary, completed) if pending else (completed, temporary)
        target.write_bytes(b"expired bytes")
        retained.write_bytes(b"unexpired bytes")
        now = utcnow()
        age = timedelta(hours=2) if pending else timedelta(days=8)
        stamp = (now - age).timestamp()
        os.utime(target, (stamp, stamp))
        target_before, retained_before = target.read_bytes(), retained.read_bytes()
        original = _snapshot(app, run_id)

        guard_path = directory / ".artifact-lifecycle.lock"
        guard_descriptor = None
        progress = []
        real_open, real_close, real_unlink = os.open, os.close, Path.unlink

        def opening(candidate, flags, *args, **kwargs):
            nonlocal guard_descriptor
            descriptor = real_open(candidate, flags, *args, **kwargs)
            if candidate == guard_path:
                guard_descriptor = descriptor
            return descriptor

        def closing(descriptor):
            nonlocal guard_descriptor
            real_close(descriptor)
            if descriptor == guard_descriptor:
                guard_descriptor = None
                if progress == ["orphan_unlink"]:
                    progress.append("lifecycle_closed")
                    if close_errno is not None:
                        raise OSError(close_errno, "PRIVATE_CLOSE_SENTINEL")

        def unlinking(candidate, *args, **kwargs):
            if candidate == target:
                assert guard_descriptor is not None
                progress.append("orphan_unlink")
                if unlink_errno is not None:
                    raise OSError(unlink_errno, "PRIVATE_UNLINK_SENTINEL")
            return real_unlink(candidate, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(os, "open", opening)
            patch.setattr(os, "close", closing)
            patch.setattr(Path, "unlink", unlinking)
            with pytest.raises(OSError) as caught:
                maintenance(app.state.session_factory, directory, now=now)
        assert progress == ["orphan_unlink", "lifecycle_closed"] and guard_descriptor is None
        expected = unlink_errno in {errno.EIO, errno.ENOSPC, errno.EROFS}
        assert type(caught.value) is (DurableStorageFailure if expected else OSError)
        assert caught.value.errno == (unlink_errno if unlink_errno is not None else close_errno)
        if expected:
            assert "PRIVATE_" not in str(caught.value)
        if unlink_errno is not None:
            assert target.read_bytes() == target_before
        else:
            assert not target.exists()
        assert retained.read_bytes() == retained_before
        assert _snapshot(app, run_id) == original
        _assert_gate(app, client, expected)


def test_maintenance_orphan_retention_cleanup_histories(tmp_path, monkeypatch):
    protected = st.tuples(st.sampled_from([errno.EIO, errno.ENOSPC, errno.EROFS]), st.sampled_from([None, errno.EMFILE, errno.ENFILE]))
    local = st.sampled_from([(errno.EMFILE, None), (None, errno.EMFILE), (None, errno.ENFILE)])

    @settings(max_examples=8, deadline=None)
    @given(pending=st.booleans(), faults=protected | local)
    @example(pending=True, faults=(errno.EIO, errno.EMFILE))
    @example(pending=False, faults=(errno.ENOSPC, errno.ENFILE))
    @example(pending=True, faults=(None, errno.ENFILE))
    @example(pending=False, faults=(None, errno.EMFILE))
    def exercise(pending, faults):
        unlink_errno, close_errno = faults
        _orphan_retention_history(tmp_path, monkeypatch, pending=pending, unlink_errno=unlink_errno, close_errno=close_errno)

    exercise()


def test_unrelated_maintenance_metadata_read_remains_local(tmp_path, monkeypatch):
    _maintenance_metadata_read_history(tmp_path, monkeypatch, pending_suffix="")


def test_unrelated_pending_maintenance_metadata_read_remains_local(tmp_path, monkeypatch):
    _maintenance_metadata_read_history(tmp_path, monkeypatch, pending_suffix=".pending")


def _maintenance_metadata_read_history(tmp_path, monkeypatch, *, pending_suffix):
    with _artifact_case(tmp_path) as (app, client, meeting, run_id, report):
        directory = app.state.settings.artifact_directory
        store = ArtifactStore(directory)
        key, digest = store.put(b"existing immutable export bytes")
        path = store.directory / (key + pending_suffix)
        if pending_suffix:
            path.write_bytes(b"existing temporary export bytes")
        original_bytes = path.read_bytes()
        original = _snapshot(app, run_id)
        real_lstat, progress = Path.lstat, []

        def reading(candidate, *args, **kwargs):
            if candidate == path:
                progress.append("native_orphan_metadata_read")
                raise OSError(errno.EIO, "PRIVATE_READ_SENTINEL")
            return real_lstat(candidate, *args, **kwargs)

        caught = None
        with monkeypatch.context() as patch:
            patch.setattr(Path, "lstat", reading)
            try:
                maintenance(app.state.session_factory, directory)
            except OSError as error:
                caught = error
        assert progress == ["native_orphan_metadata_read"], "invalid metadata-read injection"
        assert type(caught) is OSError and caught.errno == errno.EIO
        assert path.read_bytes() == original_bytes
        assert store.read(key, digest) == b"existing immutable export bytes"
        assert _snapshot(app, run_id) == original
        _assert_gate(app, client, False)


def _image_policy_history(parent, monkeypatch, policy_index):
    with TemporaryDirectory(prefix="proxy-policy-", dir=parent) as name:
        directory = Path(name)
        engine = create_engine(f"sqlite:///{directory / 'native.sqlite'}", connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        artifacts, control = directory / "private", directory / "control"
        factory = sessionmaker(engine, expire_on_commit=False, info={"artifact_directory": artifacts, "durability_control_directory": control})
        try:
            with monkeypatch.context() as patch:
                from dataclasses import replace as _runtime_mode_replace
                from round_robin.orchestration import configuration as _runtime_mode_configuration
                patch.setattr(_runtime_mode_configuration, "settings", _runtime_mode_replace(_runtime_mode_configuration.settings, execution_mode="live"))
                config_path = directory / "image-config.json"
                config_path.write_text(json.dumps(synthetic_image_configuration()))
                patch.setenv("ROUND_ROBIN_PAID_ACCESS", "1")
                patch.setenv("ROUND_ROBIN_IMAGE_CONFIG_FILE", str(config_path))
                configuration = load_image_configuration()
                design_id, operation_id = seed_image(factory, configuration)
                adapter = FakeImageAdapter("openai", configuration, factory)
                real_capacity, real_policy = image_tasks._capacity, image_tasks._policy_checks
                capacity, calls, injected, proxies = [], [], [], []

                class UnavailableDatabase:
                    def begin(self):
                        raise OperationalError("synthetic independent recording outage", {}, Exception("synthetic"))

                def checking_capacity(session, design, operation):
                    result = real_capacity(session, design, operation)
                    capacity.append(result)
                    return result

                def checking_policy(session, subject, extra, **kwargs):
                    before = deepcopy(vars(subject))
                    calls.append(len(calls) + 1)
                    if calls[-1] == policy_index:
                        saved = durability.mark_failure(UnavailableDatabase(), "artifact_storage_failed", artifact_directory=artifacts, control_directory=control)
                        injected.append((saved, durability.marker_pending(artifacts, control_directory=control)))
                    try:
                        return real_policy(session, subject, extra, **kwargs)
                    finally:
                        proxies.append((before, deepcopy(vars(subject))))

                patch.setattr(image_tasks, "_capacity", checking_capacity)
                patch.setattr(image_tasks, "_policy_checks", checking_policy)
                result = caught = None
                try:
                    result = image_tasks.execute_image_operation(operation_id, session_factory=factory, provider_registry={"openai": adapter}, artifact_directory=artifacts)
                except Exception as error:
                    caught = error
                assert capacity == [True] and injected == [(True, True)], "invalid native image gate-arrival schedule"
                assert calls == list(range(1, policy_index + 1))
                assert all(before == after and not {"status", "active_seconds", "active_started_at"}.intersection(after) for before, after in proxies)
                assert adapter.calls == 0
                with factory() as session:
                    assert session.get(BudgetOperation, operation_id) is None
                    assert list(session.scalars(select(BudgetOperation))) == []
                    design = session.get(DesignSession, design_id)
                    operation = session.get(DesignOperation, operation_id)
                    assert not design.state["paid_admitted"] and design.state.get("request_count", 0) == 0
                    assert operation.payload["status"] in {"queued", "blocked"}
                    assert list(session.scalars(select(Run))) == []
                assert caught is None, {"class": type(caught).__name__, "message": str(caught)}
                assert result == {"status": "blocked"}
        finally:
            engine.dispose()


def test_native_image_policy_gate_arrival_positions(tmp_path, monkeypatch):
    @settings(max_examples=3, deadline=None)
    @given(policy_index=st.sampled_from([1, 2, 3]))
    @example(policy_index=1)
    @example(policy_index=2)
    @example(policy_index=3)
    def exercise(policy_index):
        _image_policy_history(tmp_path, monkeypatch, policy_index)

    exercise()
