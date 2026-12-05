"""A local export error must not hide a protected cleanup storage failure."""

from contextlib import closing, contextmanager
from dataclasses import replace
import errno
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from hypothesis import given, settings, strategies as st
from sqlalchemy import select

# The test owns native application/ORM registration, including isolated runs.
import round_robin.app

from backend.tests.test_artifacts_api import artifacts
from round_robin.api.auth import require_owner
from round_robin.app import create_app
from round_robin.database.models import Attempt, ExportRecord, Owner, PolicyBucket, ReportVersion, Run, Step
from round_robin.dispatcher.service import reconcile_once
from round_robin.fixtures import sample_brief
from round_robin.operations import durability
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run


PRIVATE = "PRIVATE_EXPORT_CLEANUP_SENTINEL"
DURABILITY_ERRNOS = [errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EROFS, errno.EACCES, errno.EPERM]
LOCAL_ERRNOS = [errno.EMFILE, errno.ENFILE, errno.EINVAL, errno.EBADF]
CLEANUP_ORIGINS = ["published_unlink", "temporary_unlink", "directory_close"]


def _export(client, run_id, report):
    return client.post(f"/api/runs/{run_id}/exports", json={"command_id": str(uuid4()), "report_id": report["id"], "format": "json"})


def _report_bytes(app, report_id):
    # The native fixture uses SQLite. Observe its saved JSON bytes as well as
    # the decoded API/ORM value so reserializing an old report cannot pass.
    with app.state.engine.connect() as connection:
        return connection.exec_driver_sql("SELECT CAST(content AS BLOB) FROM report_versions WHERE id = ?", (report_id,)).scalar_one()


class ExportCleanupFault:
    """Inject after a real rename; retain real descriptor closure ownership."""

    def __init__(self, directory, origin, primary_code, cleanup_code):
        self.directory = directory.resolve()
        self.origin, self.primary_code, self.cleanup_code = origin, primary_code, cleanup_code
        self.new_path = self.temporary = self.directory_fd = None
        self.primary_seen = self.cleanup_seen = False
        self.directory_closes = 0
        self.directory_reused = False
        self.published_unlinks = self.temporary_unlinks = 0

    def install(self, patch):
        real_open, real_sync, real_close = os.open, os.fsync, os.close
        real_replace, real_unlink = os.replace, Path.unlink

        def failure(code):
            return OSError(code, PRIVATE, str(self.directory / PRIVATE))

        def replacing(source, target, *args, **kwargs):
            result = real_replace(source, target, *args, **kwargs)
            target = Path(target)
            if target.parent == self.directory and target.name.startswith("export_") and target.suffix == ".bin":
                self.temporary, self.new_path = Path(source), target
            return result

        def opening(path, flags, *args, **kwargs):
            if self.new_path is not None and Path(path) == self.directory and not self.primary_seen:
                if self.origin != "directory_close":
                    self.primary_seen = True
                    raise failure(self.primary_code)
                descriptor = real_open(path, flags, *args, **kwargs)
                self.directory_fd = descriptor
                return descriptor
            descriptor = real_open(path, flags, *args, **kwargs)
            if self.directory_closes and descriptor == self.directory_fd:
                self.directory_reused = True
            return descriptor

        def syncing(descriptor):
            if self.directory_fd is not None and descriptor == self.directory_fd and not self.primary_seen:
                self.primary_seen = True
                raise failure(self.primary_code)
            return real_sync(descriptor)

        def closing(descriptor):
            if self.directory_fd is not None and descriptor == self.directory_fd and not self.directory_reused:
                self.directory_closes += 1
                result = real_close(descriptor)
                if self.primary_seen and not self.cleanup_seen and self.cleanup_code is not None:
                    self.cleanup_seen = True
                    raise failure(self.cleanup_code)
                return result
            return real_close(descriptor)

        def unlinking(path, *args, **kwargs):
            if self.new_path is not None and path == self.new_path:
                self.published_unlinks += 1
            if self.temporary is not None and path == self.temporary:
                self.temporary_unlinks += 1
            selected = self.new_path if self.origin == "published_unlink" else self.temporary if self.origin == "temporary_unlink" else None
            if selected is not None and path == selected and self.primary_seen and not self.cleanup_seen and self.cleanup_code is not None:
                self.cleanup_seen = True
                raise failure(self.cleanup_code)
            return real_unlink(path, *args, **kwargs)

        patch.setattr(os, "replace", replacing)
        patch.setattr(os, "open", opening)
        patch.setattr(os, "fsync", syncing)
        patch.setattr(os, "close", closing)
        patch.setattr(Path, "unlink", unlinking)


@pytest.fixture
def export_cleanup(artifacts, monkeypatch):
    app, client, _, run_id, report = artifacts
    import round_robin.orchestration.configuration as configuration
    monkeypatch.setattr(configuration, "settings", app.state.settings)
    old = _export(client, run_id, report).json()
    assert old["status"] == "ready"
    old_bytes = client.get(old["download_url"]).content
    with app.state.session_factory() as session:
        row = session.get(ExportRecord, old["id"])
        old_record = (row.status, row.path, row.sha256, row.report_version)
    report_bytes = _report_bytes(app, report["id"])
    original_runs = []
    for label in ("running", "queued"):
        owner_id = "owner_cleanup_" + label + "_" + uuid4().hex
        with app.state.session_factory.begin() as session:
            session.add(Owner(id=owner_id))
        app.dependency_overrides[require_owner] = lambda identity=owner_id: identity
        created = client.post("/api/meetings", json={"command_id": str(uuid4()), "brief": sample_brief().model_dump(mode="json")})
        assert created.status_code == 201, created.text
        meeting = created.json()
        checked = client.post(f"/api/meetings/{meeting['id']}/preflight", json={"command_id": str(uuid4()), "expected_draft_revision": 1, "mode": "simulated"})
        assert checked.status_code == 200 and not checked.json()["blockers"], checked.text
        started = client.post(f"/api/meetings/{meeting['id']}/runs", json={"command_id": str(uuid4()), "preflight_id": checked.json()["id"], "expected_draft_revision": 1})
        assert started.status_code == 202, started.text
        identity = started.json()["id"]
        original_runs.append(identity)
        with app.state.session_factory.begin() as session:
            advance_run(session, lock_work_run(session, identity))
    app.dependency_overrides.pop(require_owner, None)
    with app.state.session_factory() as session:
        authority = {identity: {"status": row.status, "meeting_id": row.meeting_id, "owner_id": row.owner_id, "execution_fence": row.execution_fence, "deployment_epoch": row.deployment_epoch, "initial_admission_expires_at": row.initial_admission_expires_at, "created_at": row.created_at} for identity in original_runs for row in [session.get(Run, identity)]}
    assert [authority[identity]["status"] for identity in original_runs] == ["running", "queued"]
    return app, client, run_id, report, old, old_bytes, old_record, original_runs, authority, report_bytes


@contextmanager
def _fresh_scenario(original, monkeypatch):
    """Each generated example owns a native fixture snapshot and app lifetime."""
    application = original[0]
    with TemporaryDirectory(prefix="export-cleanup-property-", dir=Path(application.state.engine.url.database).parent) as name:
        directory = Path(name)
        database = directory / "native.sqlite"
        with closing(sqlite3.connect(application.state.engine.url.database)) as source, closing(sqlite3.connect(database)) as target:
            source.backup(target)
        settings = replace(application.state.settings, artifact_directory=directory / "private", durability_control_directory=directory / "control")
        shutil.copytree(application.state.settings.artifact_directory, settings.artifact_directory)
        app = create_app(f"sqlite:///{database}", settings=settings)
        import round_robin.orchestration.configuration as configuration
        try:
            with monkeypatch.context() as patch:
                patch.setattr(configuration, "settings", settings)
                with TestClient(app) as client:
                    yield app, client, *original[2:]
        finally:
            app.state.engine.dispose()


def _assert_export_and_originals(scenario, response, fault, *, gate):
    app, client, run_id, report, old, old_bytes, old_record, original_runs, authority, report_bytes = scenario
    assert fault.new_path is not None and fault.primary_seen
    assert fault.cleanup_seen is (fault.cleanup_code is not None)
    assert fault.published_unlinks == fault.temporary_unlinks == 1
    if fault.origin == "directory_close":
        assert fault.directory_closes == 1
    assert response.status_code == 200, response.text
    result = response.json()
    assert (result["status"], result["error"], result["download_url"]) == ("failed", "export_storage_failed", None)
    assert PRIVATE not in response.text
    assert client.get(f"/api/exports/{result['id']}").json() == result
    assert client.get("/ready").status_code == (503 if gate else 200)
    assert durability.marker_pending(app.state.settings.artifact_directory, control_directory=app.state.settings.durability_control_directory) is gate
    assert client.get(f"/api/runs/{run_id}/report").json() == report
    assert _report_bytes(app, report["id"]) == report_bytes
    assert client.get(old["download_url"]).content == old_bytes
    assert (app.state.settings.artifact_directory / old_record[1]).read_bytes() == old_bytes
    with app.state.session_factory() as session:
        row = session.get(ExportRecord, old["id"])
        assert (row.status, row.path, row.sha256, row.report_version) == old_record
        assert session.get(ReportVersion, report["id"]).content == report
        failed = session.get(ExportRecord, result["id"])
        assert failed.status == "failed" and failed.path is None and failed.sha256 is None
        policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        assert bool(policy.metadata_json.get("durability_compromised")) is gate
        assert bool(policy.metadata_json.get("dispatch_locked")) is gate
        if gate:
            assert policy.spending_locked
    reconcile_once(session_factory=app.state.session_factory)
    with app.state.session_factory() as session:
        for identity in original_runs:
            row = session.get(Run, identity)
            assert {key: getattr(row, key) for key in authority[identity]} == authority[identity]
            assert row.stop_reason is None
            if gate:
                assert row.active_started_at is None
        assert session.scalar(select(ReportVersion.id).where(ReportVersion.run_id.in_(original_runs))) is None
        assert session.scalar(select(Attempt.id).where(Attempt.run_id.in_(original_runs))) is None
        assert all(step.calls == 0 for step in session.scalars(select(Step).where(Step.run_id.in_(original_runs))))


@pytest.mark.parametrize("origin", CLEANUP_ORIGINS)
@pytest.mark.parametrize("code", DURABILITY_ERRNOS)
def test_secondary_protected_export_cleanup_failure_closes_gate(export_cleanup, monkeypatch, caplog, origin, code):
    app, client, run_id, report, *_ = export_cleanup
    fault = ExportCleanupFault(app.state.settings.artifact_directory, origin, errno.EMFILE, code)
    with monkeypatch.context() as patch:
        fault.install(patch)
        response = _export(client, run_id, report)
    _assert_export_and_originals(export_cleanup, response, fault, gate=True)
    assert PRIVATE not in caplog.text


@pytest.mark.parametrize("origin", CLEANUP_ORIGINS)
@pytest.mark.parametrize("cleanup_code", [None, errno.ENFILE, errno.EINVAL])
def test_descriptor_error_with_local_cleanup_stays_export_local(export_cleanup, monkeypatch, caplog, origin, cleanup_code):
    app, client, run_id, report, *_ = export_cleanup
    fault = ExportCleanupFault(app.state.settings.artifact_directory, origin, errno.EMFILE, cleanup_code)
    with monkeypatch.context() as patch:
        fault.install(patch)
        response = _export(client, run_id, report)
    _assert_export_and_originals(export_cleanup, response, fault, gate=False)
    assert PRIVATE not in caplog.text
    if cleanup_code is None:
        assert not fault.new_path.exists() and not fault.temporary.exists()


@pytest.mark.parametrize("origin", CLEANUP_ORIGINS)
def test_primary_protected_export_failure_survives_local_cleanup_error(export_cleanup, monkeypatch, origin):
    app, client, run_id, report, *_ = export_cleanup
    fault = ExportCleanupFault(app.state.settings.artifact_directory, origin, errno.EIO, errno.ENFILE)
    with monkeypatch.context() as patch:
        fault.install(patch)
        response = _export(client, run_id, report)
    _assert_export_and_originals(export_cleanup, response, fault, gate=True)


def test_repeated_export_cleanup_faults_keep_provenance_and_original_runs(export_cleanup, monkeypatch, caplog):
    @settings(max_examples=10, deadline=None)
    @given(st.lists(st.tuples(st.sampled_from(CLEANUP_ORIGINS), st.sampled_from([errno.EMFILE, errno.ENFILE, errno.EIO]), st.one_of(st.none(), st.sampled_from(DURABILITY_ERRNOS + LOCAL_ERRNOS))), min_size=1, max_size=4))
    def exercise(faults):
        with _fresh_scenario(export_cleanup, monkeypatch) as scenario:
            app, client, run_id, report, *_ = scenario
            for origin, primary_code, cleanup_code in faults:
                fault = ExportCleanupFault(app.state.settings.artifact_directory, origin, primary_code, cleanup_code)
                with monkeypatch.context() as patch:
                    fault.install(patch)
                    response = _export(client, run_id, report)
                gate = primary_code in DURABILITY_ERRNOS or cleanup_code in DURABILITY_ERRNOS
                _assert_export_and_originals(scenario, response, fault, gate=gate)
                if gate:
                    checked = durability.storage_check(app.state.session_factory, app.state.settings.artifact_directory, clear=True, control_directory=app.state.settings.durability_control_directory)
                    assert checked["durability_gate_cleared"] and checked["provider_requests"] == 0
                    reconcile_once(session_factory=app.state.session_factory)
                    assert client.get("/ready").status_code == 200

    exercise()
    assert PRIVATE not in caplog.text
