"""Durability diagnostics, descriptor exhaustion, and clear acknowledgement."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import contextmanager
from dataclasses import replace
import errno
import json
import os
from pathlib import Path
import resource
from threading import Event

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.tests.test_api import command, create, start
from backend.tests.test_orchestration import drain
from round_robin import ops
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, PolicyBucket, Run, Step
from round_robin.dispatcher.service import dispatch_once, reconcile_once
from round_robin.fixtures import sample_brief
from round_robin.operations import durability
from round_robin.orchestration import configuration
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run


@contextmanager
def scenario(root, monkeypatch):
    settings = replace(
        Settings(),
        artifact_directory=root / "artifacts",
        durability_control_directory=root / "control",
        provider_config_file=None,
        paid_access_enabled=False,
    )
    with monkeypatch.context() as patch:
        patch.setattr(configuration, "settings", settings)
        app = create_app(f"sqlite:///{root / 'app.sqlite'}", settings=settings, initialize=True)
        try:
            with TestClient(app) as client:
                yield app, client
        finally:
            app.state.engine.dispose()


def new_run(app, client, owner, title):
    app.state.identity_provider = lambda request: owner
    brief = sample_brief().model_dump(mode="json") | {"title": title}
    meeting = create(client, brief)
    quote_request = command(expected_draft_revision=meeting["draft_revision"], mode="simulated")
    quote = client.post(f"/api/meetings/{meeting['id']}/preflight", json=quote_request)
    assert quote.status_code == 200 and quote.json()["blockers"] == [], quote.text
    response = start(client, meeting, quote.json())
    assert response.status_code == 202, response.text
    return meeting, response.json()["id"]


def queued_and_running(app, client):
    factory = app.state.session_factory
    _, running = new_run(app, client, "owner_red", "Supplier options for night shift")
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, running))
    _, queued = new_run(app, client, "owner_blue", "Rent versus purchase for depot")
    assert states(factory, running, queued) == [("running", None), ("queued", None)]
    with factory() as session:
        step = session.scalars(select(Step).where(Step.run_id == running)).one()
        return running, queued, step.id, step.provider


def states(factory, *run_ids):
    with factory() as session:
        return [(run.status, run.stop_reason) for identity in run_ids if (run := session.get(Run, identity))]


def flags(factory):
    with factory() as session:
        found = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        return found.metadata_json | {"spending_locked": found.spending_locked}


def controls(app):
    settings = app.state.settings
    return settings.artifact_directory, settings.durability_control_directory


def record(app, code="artifact_storage_failed"):
    artifacts, control = controls(app)
    return durability.mark_failure(app.state.session_factory, code, artifact_directory=artifacts, control_directory=control)


def check(app, *, clear=True):
    artifacts, control = controls(app)
    return durability.storage_check(app.state.session_factory, artifacts, clear=clear, control_directory=control)


def export(client, run, report, format):
    result = client.post(f"/api/runs/{run}/exports", json=command(report_id=report["id"], format=format))
    assert result.status_code == 200, result.text
    return result.json()


def completed_export_baseline(app, client):
    factory = app.state.session_factory
    first, completed = new_run(app, client, "owner_red", "Compare transport service providers")
    drain(factory)
    assert states(factory, completed) == [("completed", "protocol_complete")]
    report = client.get(f"/api/runs/{completed}/report").json()
    for fmt in ("json", "pdf"):
        saved = export(client, completed, report, fmt)
        assert saved["status"] == "ready"
        download = client.get(saved["download_url"])
        assert download.status_code == 200 and len(download.content) > 1024
        if fmt == "json":
            assert download.json() == report
        else:
            assert download.content.startswith(b"%PDF-")
    return first, completed, report


def run_storage_command(app, patch, capsys, *, clear, status):
    patch.setattr(ops, "Settings", lambda: app.state.settings)
    patch.setattr(ops, "configure_database", lambda _: (app.state.engine, app.state.session_factory))
    arguments = ["storage-check", "--clear"] if clear else ["storage-check"]
    assert ops.main(arguments) == status
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    "write_error,artifact_missing",
    [(errno.EACCES, True), (errno.EROFS, False)],
    ids=["missing_directory", "readable_directory"],
)
def test_export_download_never_provisions_artifact_storage(tmp_path, monkeypatch, write_error, artifact_missing):
    with scenario(tmp_path, monkeypatch) as (app, client):
        factory = app.state.session_factory
        _, completed, report = completed_export_baseline(app, client)
        saved = export(client, completed, report, "json")
        artifacts, control = controls(app)
        ops.set_policy_flag(factory, name="spending_locked", value=False)
        assert client.get("/ready").status_code == 200
        artifact_root = artifacts.resolve()
        if artifact_missing:
            artifact_root.rename(tmp_path / "displaced-artifacts")

        mkdir = Path.mkdir
        attempted = []

        def write_unavailable(path, *args, **kwargs):
            if path == artifact_root:
                attempted.append(path)
                raise OSError(write_error, "synthetic unavailable directory write")
            return mkdir(path, *args, **kwargs)

        monkeypatch.setattr(Path, "mkdir", write_unavailable)
        download = client.get(saved["download_url"])
        if artifact_missing:
            assert download.status_code == 503
            assert download.json()["error"]["retry_scope"] == "export"
        else:
            assert download.status_code == 200 and download.json() == report
        assert not attempted
        assert not durability.marker_pending(artifacts, control_directory=control)
        policy = flags(factory)
        assert not (policy.get("durability_compromised") or policy.get("dispatch_locked") or policy["spending_locked"])
        assert client.get("/ready").status_code == 200


@pytest.mark.parametrize("clear", [False, True], ids=["diagnostic", "clear"])
@pytest.mark.parametrize("origin,proof_error,cleanup_error", [
    pytest.param("file_sync", errno.EIO, None, id="data_sync"),
    pytest.param("file_sync", errno.EIO, errno.EMFILE, id="data_sync_with_cleanup_fault"),
    pytest.param("file_sync", errno.EMFILE, errno.EIO, id="cleanup_unlink"),
    pytest.param("directory_open", errno.EACCES, None, id="directory_open"),
])
def test_first_private_proof_fault_closes_native_gate(tmp_path, monkeypatch, capsys, clear, origin, proof_error, cleanup_error):
    with scenario(tmp_path, monkeypatch) as (app, client):
        factory = app.state.session_factory
        running, queued, _, _ = queued_and_running(app, client)
        artifacts, control = controls(app)
        ops.set_policy_flag(factory, name="spending_locked", value=False)
        assert client.get("/ready").status_code == 200
        assert not durability.marker_pending(artifacts, control_directory=control)
        assert not flags(factory)["spending_locked"]
        artifact_root = artifacts.resolve()
        real_open, real_fsync, real_unlink = os.open, os.fsync, Path.unlink
        probe = {}
        faults = []

        def opening(path, mode, *args, **kwargs):
            if origin == "directory_open" and path == artifact_root and mode == os.O_RDONLY and probe:
                faults.append(proof_error)
                raise OSError(proof_error, "synthetic proof directory access fault")
            descriptor = real_open(path, mode, *args, **kwargs)
            if isinstance(path, Path) and path.parent == artifact_root and path.name.startswith(".durability_probe_"):
                probe.update(path=path, descriptor=descriptor)
            return descriptor

        def syncing(descriptor):
            if origin == "file_sync" and descriptor == probe.get("descriptor") and not faults:
                faults.append(proof_error)
                raise OSError(proof_error, "synthetic private probe sync fault")
            real_fsync(descriptor)

        def unlinking(path, *args, **kwargs):
            if path == probe.get("path") and cleanup_error is not None:
                assert kwargs.get("missing_ok")
                real_unlink(path, *args, **kwargs)
                faults.append(cleanup_error)
                raise OSError(cleanup_error, "synthetic private probe cleanup fault")
            real_unlink(path, *args, **kwargs)

        with monkeypatch.context() as injection:
            injection.setattr(os, "open", opening)
            injection.setattr(os, "fsync", syncing)
            injection.setattr(Path, "unlink", unlinking)
            assert run_storage_command(app, injection, capsys, clear=clear, status=1)["status"] == "blocked"
        assert faults == [proof_error] + ([cleanup_error] if cleanup_error is not None else [])
        assert not list(artifact_root.glob(".durability_probe_*"))
        markers = durability._markers(control)
        assert [item["code"] for _, item in markers] == ["artifact_storage_failed"]
        policy = flags(factory)
        assert policy["durability_compromised"] and policy["dispatch_locked"] and policy["spending_locked"]
        assert client.get("/ready").status_code == 503
        published = []
        assert dispatch_once(session_factory=factory, sender=lambda *args: published.append(args)) == 0
        assert published == [] and states(factory, running, queued) == [("running", None), ("queued", None)]


def prepare_healthy_control_command(app, client):
    factory = app.state.session_factory
    _, completed, report = completed_export_baseline(app, client)
    _, queued = new_run(app, client, "owner_red", "Compare storage providers")
    artifacts, control = controls(app)
    ops.set_policy_flag(factory, name="spending_locked", value=False)
    before = flags(factory)
    assert not (before.get("durability_compromised") or before.get("dispatch_locked") or before["spending_locked"])
    assert not durability.marker_pending(artifacts, control_directory=control)
    assert states(factory, queued) == [("queued", None)]
    assert client.get("/ready").status_code == 200
    return completed, report, queued, before


def assert_control_command_fault(app, client, *, result, fault, before, queued):
    assert result == {"status": "blocked", "reason": "operation_failed; inspect protected local diagnostics"}
    factory = app.state.session_factory
    _, control = controls(app)
    after = flags(factory)
    markers = durability._markers(control)
    readiness = client.get("/ready")
    published = []
    dispatched = dispatch_once(session_factory=factory, sender=lambda *args: published.append(args))
    if fault == errno.EIO:
        assert [marker["code"] for _, marker in markers] == ["artifact_storage_failed"], {
            "policy": after,
            "readiness": (readiness.status_code, readiness.json()),
            "published_queued_run": ("advance", queued) in published,
        }
        assert after["durability_failure_code"] == "artifact_storage_failed"
        assert after["durability_failed_at"] == markers[0][1]["timestamp"]
        assert after["durability_compromised"] and after["dispatch_locked"] and after["spending_locked"]
        assert readiness.status_code == 503
        assert readiness.json() == {"status": "not_ready", "reason": "durability_compromised"}
        assert dispatched == 0 and published == []
    else:
        assert markers == [] and after == before
        assert readiness.status_code == 200
        assert dispatched == len(published) > 0
        assert ("advance", queued) in published
    assert states(factory, queued) == [("queued", None)]


@pytest.mark.parametrize("fault,close_fault", [
    pytest.param(errno.EIO, None, id="eio"),
    pytest.param(errno.EMFILE, None, id="emfile"),
    pytest.param(errno.EIO, errno.EMFILE, id="eio_with_close_emfile"),
    pytest.param(None, errno.EIO, id="close_eio"),
])
def test_first_clear_control_directory_sync_fault(tmp_path, monkeypatch, capsys, fault, close_fault):
    with scenario(tmp_path, monkeypatch) as (app, client):
        completed, report, queued, before = prepare_healthy_control_command(app, client)
        artifacts, control = controls(app)

        real_fsync, real_close = os.fsync, os.close
        reached = []
        sync_attempted = False
        control_fd = None

        def syncing(descriptor):
            nonlocal sync_attempted, control_fd
            if not sync_attempted and os.path.samestat(os.fstat(descriptor), control.stat()):
                assert not list(artifacts.glob(".durability_probe_*"))
                assert not list(control.glob("failure_*.json"))
                sync_attempted = True
                control_fd = descriptor
                if fault is not None:
                    reached.append(fault)
                    raise OSError(fault, "synthetic private control directory sync fault")
            return real_fsync(descriptor)

        def closing(descriptor):
            nonlocal control_fd
            real_close(descriptor)
            if descriptor == control_fd:
                control_fd = None
                if close_fault is not None:
                    reached.append(close_fault)
                    raise OSError(close_fault, "synthetic close fault after the actual control directory descriptor close")

        with monkeypatch.context() as injection:
            injection.setattr(os, "fsync", syncing)
            injection.setattr(os, "close", closing)
            result = run_storage_command(app, injection, capsys, clear=True, status=1)

        assert sync_attempted and control_fd is None
        assert reached == [error for error in (fault, close_fault) if error is not None]
        assert_control_command_fault(app, client, result=result, fault=fault, before=before, queued=queued)
        unchanged_report = client.get(f"/api/runs/{completed}/report")
        assert unchanged_report.status_code == 200 and unchanged_report.json() == report


CONTROL_LOCK_SETUP_STEPS = ("directory_create", "parent_open", "parent_sync", "lock_create")


@pytest.mark.parametrize(
    "boundary,fault,clear,close_fault",
    [
        pytest.param(boundary, fault, clear, None, id=f"{boundary}-{error}-{mode}")
        for boundary in CONTROL_LOCK_SETUP_STEPS
        for fault, error in [(errno.EIO, "eio"), (errno.EMFILE, "emfile")]
        for clear, mode in [(False, "diagnostic"), (True, "clear")]
    ] + [pytest.param("parent_sync", errno.EIO, True, errno.EMFILE, id="parent_sync_with_close_fault-eio-clear")],
)
def test_first_control_lock_setup_fault(tmp_path, monkeypatch, capsys, boundary, fault, clear, close_fault):
    with scenario(tmp_path, monkeypatch) as (app, client):
        completed, report, queued, before = prepare_healthy_control_command(app, client)
        artifacts, control = controls(app)
        lock = control / ".lock"
        lock.unlink(missing_ok=True)
        if control.exists():
            control.rmdir()
        assert client.get("/ready").status_code == 200
        assert not control.exists()
        parent_inode = control.parent.stat()
        artifact_root = artifacts.resolve()
        real_mkdir, real_fsync, real_open, real_close = Path.mkdir, os.fsync, os.open, os.close
        setup_steps, faults, proof_opens = [], [], []
        parent_fd = None

        def observe_setup(step):
            setup_steps.append(step)
            assert not lock.exists()
            if step == boundary:
                assert not list(control.glob("failure_*.json"))
                faults.append(fault)
                raise OSError(fault, f"synthetic private control lock setup fault at {step}")

        def creating(path, *args, **kwargs):
            if path == control and not faults:
                assert not control.exists()
                observe_setup("directory_create")
            return real_mkdir(path, *args, **kwargs)

        def syncing(descriptor):
            if not faults and descriptor == parent_fd:
                assert os.path.samestat(os.fstat(descriptor), parent_inode)
                observe_setup("parent_sync")
            return real_fsync(descriptor)

        def opening(path, mode, *args, **kwargs):
            nonlocal parent_fd
            if path == control.parent and not mode & (os.O_WRONLY | os.O_RDWR | os.O_CREAT) and not faults:
                assert control.is_dir()
                observe_setup("parent_open")
                parent_fd = real_open(path, mode, *args, **kwargs)
                return parent_fd
            if path == lock and mode & os.O_CREAT and not faults:
                assert control.is_dir()
                observe_setup("lock_create")
            if isinstance(path, Path) and path.parent == artifact_root and path.name.startswith(".durability_probe_"):
                proof_opens.append(path)
            return real_open(path, mode, *args, **kwargs)

        def closing(descriptor):
            nonlocal parent_fd
            real_close(descriptor)
            if descriptor == parent_fd:
                parent_fd = None
                if close_fault is not None:
                    assert faults == [fault]
                    faults.append(close_fault)
                    raise OSError(close_fault, "synthetic close fault after the actual control parent descriptor close")

        with monkeypatch.context() as injection:
            injection.setattr(Path, "mkdir", creating)
            injection.setattr(os, "fsync", syncing)
            injection.setattr(os, "open", opening)
            injection.setattr(os, "close", closing)
            result = run_storage_command(app, injection, capsys, clear=clear, status=1)

        assert setup_steps == list(CONTROL_LOCK_SETUP_STEPS[:CONTROL_LOCK_SETUP_STEPS.index(boundary) + 1])
        assert faults == [fault] + ([close_fault] if close_fault is not None else [])
        assert parent_fd is None and proof_opens == []
        assert_control_command_fault(app, client, result=result, fault=fault, before=before, queued=queued)
        unchanged_report = client.get(f"/api/runs/{completed}/report")
        assert unchanged_report.status_code == 200 and unchanged_report.json() == report


@pytest.mark.parametrize("clear", [False, True], ids=["diagnostic", "clear"])
@pytest.mark.parametrize("fault", ["descriptor", "directory_descriptor", "capacity", "retained_read", "control_close"])
def test_healthy_storage_command_keeps_local_faults_local(tmp_path, monkeypatch, capsys, clear, fault):
    with scenario(tmp_path, monkeypatch) as (app, client):
        factory = app.state.session_factory
        artifacts, control = controls(app)
        if fault == "retained_read":
            completed_export_baseline(app, client)
        queued_and_running(app, client)
        ops.set_policy_flag(factory, name="spending_locked", value=False)
        artifact_root = artifacts.resolve()
        real_open, real_close, real_usage = os.open, os.close, durability.shutil.disk_usage
        reached = []
        control_fd = None

        def opening(path, mode, *args, **kwargs):
            nonlocal control_fd
            if fault == "directory_descriptor" and path == artifact_root and mode == os.O_RDONLY:
                reached.append(fault)
                raise OSError(errno.EMFILE, "synthetic proof directory descriptor exhaustion")
            if isinstance(path, Path) and path.parent == artifact_root:
                if fault == "descriptor" and path.name.startswith(".durability_probe_") and mode & os.O_CREAT:
                    reached.append(fault)
                    raise OSError(errno.EMFILE, "synthetic probe descriptor exhaustion")
                if fault == "retained_read" and path.name.startswith("export_") and path.suffix == ".bin" and not mode & os.O_CREAT:
                    reached.append(fault)
                    raise OSError(errno.EIO, "synthetic retained export read fault")
            descriptor = real_open(path, mode, *args, **kwargs)
            if path == control / ".lock" and mode & os.O_RDWR:
                control_fd = descriptor
            return descriptor

        def closing(descriptor):
            real_close(descriptor)
            if fault == "control_close" and descriptor == control_fd:
                reached.append(fault)
                raise OSError(errno.EIO, "synthetic acknowledged control lock close fault")

        def usage(path):
            result = real_usage(path)
            if fault == "capacity" and path == artifact_root:
                reached.append(fault)
                return result._replace(free=0)
            return result

        with monkeypatch.context() as injection:
            injection.setattr(os, "open", opening)
            injection.setattr(os, "close", closing)
            injection.setattr(durability.shutil, "disk_usage", usage)
            succeeded = fault == "control_close"
            result = run_storage_command(app, injection, capsys, clear=clear, status=0 if succeeded else 1)
        assert reached == [fault]
        assert result["status"] == ("storage_checked" if succeeded else "blocked")
        assert not durability.marker_pending(artifacts, control_directory=control)
        policy = flags(factory)
        assert not (policy.get("durability_compromised") or policy.get("dispatch_locked") or policy["spending_locked"])
        assert client.get("/ready").status_code == 200
        published = []
        assert dispatch_once(session_factory=factory, sender=lambda *args: published.append(args)) == len(published) > 0


def test_independent_marker_survives_unavailable_publication_coordination(tmp_path, monkeypatch):
    with scenario(tmp_path, monkeypatch) as (app, client):
        artifacts, control = controls(app)
        real_open = os.open
        attempted = []

        def open_control(path, mode, *args, **kwargs):
            if path == control / ".publishing" and mode & os.O_CREAT:
                attempted.append("coordination")
                raise OSError(errno.EACCES, "synthetic publication descriptor fault")
            return real_open(path, mode, *args, **kwargs)

        def unavailable_database(_factory, _code, *, directory, failed_at, marker_saved):
            assert directory == control and failed_at is not None
            attempted.append("database")
            return marker_saved

        assert client.get("/ready").status_code == 200
        monkeypatch.setattr(os, "open", open_control)
        monkeypatch.setattr(durability, "_record_failure", unavailable_database)
        assert record(app)
        assert attempted == ["coordination", "database"]
        assert durability.marker_pending(artifacts, control_directory=control)
        assert client.get("/ready").status_code == 503


def test_healthy_diagnostic_never_reports_a_durability_outage(tmp_path, monkeypatch):
    with scenario(tmp_path, monkeypatch) as (app, client):
        factory = app.state.session_factory
        running, queued, _, _ = queued_and_running(app, client)
        artifacts, control = controls(app)
        assert client.get("/ready").status_code == 200
        assert not flags(factory).get("durability_compromised")
        assert not durability.marker_pending(artifacts, control_directory=control)
        head, release = Event(), Event()
        real_fsync = os.fsync
        real_open = os.open
        owned_probe = []

        def opening(path, mode_flags, *args, **kwargs):
            fd = real_open(path, mode_flags, *args, **kwargs)
            if isinstance(path, Path) and path.parent == artifacts and path.name.startswith(".durability_probe_"):
                owned_probe.append(fd)
            return fd

        def hold_after_proof_write(fd):
            real_fsync(fd)
            if owned_probe == [fd] and not head.is_set():
                head.set()
                assert release.wait(5), "Observer never released healthy diagnostic"
        with monkeypatch.context() as patch:
            patch.setattr(os, "open", opening)
            patch.setattr(os, "fsync", hold_after_proof_write)
            with ThreadPoolExecutor(max_workers=1) as executor:
                task = executor.submit(check, app, clear=False)
                try:
                    assert head.wait(5), "The native private diagnostic write never fsynced"
                    readiness = client.get("/ready")
                    observed = (readiness.status_code, readiness.json(), sorted(control.glob("failure_*.json")),
                                bool(flags(factory).get("durability_compromised")))
                finally:
                    release.set()
                report = task.result(5)
        assert len(owned_probe) == 1
        assert report["status"] == "storage_checked" and not report["durability_gate_cleared"]
        assert client.get("/ready").status_code == 200
        assert states(factory, running, queued) == [("running", None), ("queued", None)]
        assert (observed[0], observed[2], observed[3]) == (200, [], False), observed


def test_healthy_file_check_does_not_reject_unrelated_owner_write(tmp_path, monkeypatch):
    with scenario(tmp_path, monkeypatch) as (app, client):
        factory = app.state.session_factory
        queued_and_running(app, client)
        artifacts, control = controls(app)
        actual_probe, release = Event(), Event()
        descriptor, original_open, original_sync = None, os.open, os.fsync

        def observe_open(path, mode, *args, **kwargs):
            nonlocal descriptor
            result = original_open(path, mode, *args, **kwargs)
            if isinstance(path, Path) and path.parent == artifacts and path.name.startswith(".durability_probe_"):
                descriptor = result
            return result

        def after_sync(fd):
            original_sync(fd)
            if fd == descriptor and not actual_probe.is_set():
                actual_probe.set()
                assert release.wait(5)

        def write():
            brief = sample_brief().model_dump(mode="json") | {"title": "Another owner's healthy request"}
            return client.post("/api/meetings", json=command(brief=brief))

        with monkeypatch.context() as patch:
            patch.setattr(os, "open", observe_open)
            patch.setattr(os, "fsync", after_sync)
            with ThreadPoolExecutor(max_workers=2) as threads:
                diagnostic = threads.submit(check, app, clear=False)
                try:
                    assert actual_probe.wait(5)
                    assert not list(control.glob("failure_*.json"))
                    assert not flags(factory).get("durability_compromised")
                    writing = threads.submit(write)
                    try:
                        write_response = writing.result(timeout=3)
                        returned_during_check = True
                    except TimeoutError:
                        returned_during_check = False
                finally:
                    release.set()
                assert diagnostic.result(5)["status"] == "storage_checked"
                if not returned_during_check:
                    write_response = writing.result(5)
        assert client.get("/ready").status_code == 200
        assert write().status_code == 201
        assert returned_during_check, "The unrelated write waited for the diagnostic to finish"
        assert write_response.status_code == 201, write_response.json()


def test_export_descriptor_exhaustion_is_local(tmp_path, monkeypatch):
    with scenario(tmp_path, monkeypatch) as (app, client):
        factory = app.state.session_factory
        with app.state.engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA journal_mode=WAL").scalar_one() == "wal"
        _, completed, report = completed_export_baseline(app, client)
        other, running = new_run(app, client, "owner_green", "A separate owner's in-flight meeting")
        with factory.begin() as session:
            advance_run(session, lock_work_run(session, running))
        app.state.identity_provider = lambda request: "owner_red"
        artifact_directory, control = controls(app)
        reached, opened = [], []
        real_open = os.open
        initial_limits = resource.getrlimit(resource.RLIMIT_NOFILE)

        def release():
            resource.setrlimit(resource.RLIMIT_NOFILE, initial_limits)
            while opened:
                os.close(opened.pop())


        def exhaust_open(path, flags, *args, **kwargs):
            if not reached and flags & os.O_CREAT and isinstance(path, Path) and path.parent == artifact_directory and path.name.endswith(".pending"):
                with factory() as session:
                    session.execute(select(Run.id).limit(1)).all()
                opened_count = len(os.listdir("/dev/fd"))
                resource.setrlimit(resource.RLIMIT_NOFILE, (opened_count + 7, initial_limits[1]))
                while True:
                    try:
                        opened.append(real_open("/dev/null", os.O_RDONLY))
                    except OSError as fault:
                        assert fault.errno == errno.EMFILE
                        break
                try:
                    return real_open(path, flags, *args, **kwargs)
                except OSError as error:
                    reached.append(error.errno)
                    release()
                    raise
            return real_open(path, flags, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(os, "open", exhaust_open)
            try:
                failed = export(client, completed, report, "markdown")
            finally:
                release()
        assert reached == [errno.EMFILE]
        assert (failed["status"], failed["error"], failed["download_url"]) == ("failed", "export_storage_failed", None)
        app.state.identity_provider = lambda request: "owner_green"
        create_response = client.post("/api/meetings", json=command(brief=other["draft"]))
        draft = client.patch(f"/api/meetings/{other['id']}/draft", json=command(expected_revision=1, brief=other["draft"]))
        reconcile_once(session_factory=factory)
        observed = (client.get("/ready").status_code, create_response.status_code, draft.status_code,
                    durability.marker_pending(artifact_directory, control_directory=control),
                    bool(flags(factory).get("durability_compromised")), states(factory, running))
        assert observed == (200, 201, 200, False, False, [("running", None)]), observed
        app.state.identity_provider = lambda request: "owner_red"
        retried = export(client, completed, report, "markdown")
        assert retried["status"] == "ready"
        assert client.get(f"/api/runs/{completed}/report").json() == report


def test_clear_acknowledgement_after_real_lock_release(tmp_path, monkeypatch):
    with scenario(tmp_path, monkeypatch) as (app, client):
        factory = app.state.session_factory
        running, _, _, _ = queued_and_running(app, client)
        artifacts, control = controls(app)
        assert record(app) and client.get("/ready").status_code == 503
        assert durability.marker_pending(artifacts, control_directory=control)
        assert flags(factory)["durability_compromised"]
        with factory() as session:
            attempts_before = list(session.scalars(select(Attempt.id).order_by(Attempt.id)))
        target = control / ".lock"
        real_open, real_close = os.open, os.close
        exclusive_fds = set()
        closed = []

        def opening(path, open_flags, *args, **kwargs):
            fd = real_open(path, open_flags, *args, **kwargs)
            if path == target and open_flags & os.O_RDWR:
                exclusive_fds.add(fd)
            return fd

        def closing(fd):
            is_target = fd in exclusive_fds
            if is_target:
                exclusive_fds.remove(fd)
            real_close(fd)
            if is_target and not closed:
                closed.append(fd)
                raise OSError(errno.EIO, "synthetic acknowledgement failure after actual recovery lock close")
        result, cleanup_error = None, None
        with monkeypatch.context() as patch:
            patch.setattr(os, "open", opening)
            patch.setattr(os, "close", closing)
            try:
                result = check(app)
            except OSError as error:
                cleanup_error = error
        assert len(closed) == 1 and not exclusive_fds
        if cleanup_error is not None:
            assert cleanup_error.errno == errno.EIO
        deployment = flags(factory)
        marker = durability.marker_pending(artifacts, control_directory=control)
        published = []
        outcome = dispatch_once(session_factory=factory, sender=lambda *args: published.append(args))
        assert states(factory, running) == [("running", None)]
        assert not marker and not deployment["durability_compromised"]
        assert deployment["spending_locked"]
        assert outcome == len(published) > 0
        with factory() as session:
            assert list(session.scalars(select(Attempt.id).order_by(Attempt.id))) == attempts_before
        assert result is not None, cleanup_error
        assert result["status"] == "storage_checked"
        assert result["durability_gate_cleared"] and not result["spending_unlocked"]
