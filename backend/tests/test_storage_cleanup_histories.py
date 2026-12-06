"""Protected writer faults survive cleanup; local operations keep their scope."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
from hypothesis import given, settings, strategies as st
import pytest
from sqlalchemy import select

# The module also runs alone and against the unchanged accepted source.
import round_robin.app

from backend.tests.test_artifacts_api import artifacts
from backend.tests.test_visual import png
from round_robin.api.auth import require_owner
from round_robin.app import create_app
from round_robin.database.models import Command, DeletionRecord, ExportRecord, Meeting, Outbox, Owner, PolicyBucket, Run
from round_robin.database.visual_models import DesignVersion
from round_robin.dispatcher.service import dispatch_once
from round_robin.fixtures import sample_brief
from round_robin.operations import durability
from round_robin.ops import set_policy_flag
from round_robin.reports.storage import ArtifactStore
from round_robin.visual.assets import store_raster, validate_raster
from backend.tests.legacy_native_route import permit_synthetic_native_route


PRIVATE = "PRIVATE_COMPOUND_STORAGE_HISTORY"
PROTECTED = [errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EROFS, errno.EACCES, errno.EPERM]
LOCAL = [errno.EMFILE, errno.ENFILE, errno.EBADF, errno.EINVAL, errno.EINTR]
FILE_ORIGINS = ["write", "flush", "file_sync"]
PROOF_ORIGINS = ["directory_open", "directory_sync"]


class WriterFault:
    """Real owned streams/descriptors, with faults isolated by path and lifetime."""

    def __init__(self, directory, suffix, origin, primary, *, stream_close=None, directory_close=None, unlink=None, after_unlink=False):
        self.directory, self.suffix = directory.resolve(), suffix
        self.origin, self.primary = origin, primary
        self.stream_close, self.directory_close, self.unlink = stream_close, directory_close, unlink
        self.after_unlink = after_unlink
        self.files, self.directories, self.paths = set(), set(), set()
        self.primary_seen = False
        self.events, self.errors = [], []
        self.file_closes, self.directory_closes = 0, 0
        self.synced_directory = None
        self.unlinks = {}
        self.harness_released = []

    def _fail(self, origin, code):
        self.events.append(origin)
        self.errors.append(code)
        raise OSError(code, PRIVATE, str(self.directory / PRIVATE))

    @contextmanager
    def installed(self, patch):
        self.install(patch)
        try:
            yield
        finally:
            # Keep the observed ownership sets/counters for assertions. Only
            # release genuinely still-owned raw descriptors after the product
            # returned, so a failing before-tree history cannot exhaust FDs.
            for descriptor in tuple(self.files | self.directories):
                try:
                    self._harness_close(descriptor)
                except OSError:
                    pass
                else:
                    self.harness_released.append(descriptor)

    def install(self, patch):
        real_open, real_fdopen, real_sync, real_close = os.open, os.fdopen, os.fsync, os.close
        real_replace, real_unlink = os.replace, Path.unlink
        self._harness_close = real_close
        fault = self

        def opening(path, flags, *args, **kwargs):
            path = Path(path)
            proof_directory = fault.directory.parent if fault.suffix == ".jsonl" else next(iter(fault.paths)).parent if fault.paths else None
            if fault.paths and path == proof_directory and not flags & os.O_CREAT and not fault.primary_seen:
                if fault.origin == "directory_open" and not fault.primary_seen:
                    fault.primary_seen = True
                    fault._fail("directory_open", fault.primary)
                descriptor = real_open(path, flags, *args, **kwargs)
                fault.directories.add(descriptor)
                if fault.origin == "directory_close":
                    assert flags & os.O_ACCMODE == os.O_RDONLY
                    assert stat.S_ISDIR(os.fstat(descriptor).st_mode)
                return descriptor
            descriptor = real_open(path, flags, *args, **kwargs)
            selected = path == fault.directory.parent / "deletion-manifest.jsonl" if fault.suffix == ".jsonl" else path.suffix == fault.suffix and path.is_relative_to(fault.directory)
            if flags & os.O_CREAT and selected:
                fault.files.add(descriptor)
                fault.paths.add(path)
            return descriptor

        class Stream:
            def __init__(self, stream, descriptor):
                self.stream, self.descriptor = stream, descriptor

            def __enter__(self):
                self.stream.__enter__()
                return self

            def __getattr__(self, name):
                return getattr(self.stream, name)

            def write(self, content):
                if fault.origin == "write" and not fault.primary_seen:
                    fault.primary_seen = True
                    fault._fail("write", fault.primary)
                return self.stream.write(content)

            def flush(self):
                if fault.origin == "flush" and not fault.primary_seen:
                    fault.primary_seen = True
                    fault._fail("flush", fault.primary)
                return self.stream.flush()

            def __exit__(self, kind, error, traceback):
                # Remove before native close can release this number for reuse.
                fault.files.discard(self.descriptor)
                result = self.stream.__exit__(kind, error, traceback)
                fault.file_closes += 1
                fault.events.append("stream_closed")
                if fault.origin == "stream_close" and not fault.primary_seen:
                    fault.primary_seen = True
                    fault._fail("stream_close", fault.primary)
                if fault.stream_close is not None:
                    fault._fail("stream_close", fault.stream_close)
                return result

        def opening_stream(descriptor, *args, **kwargs):
            selected = descriptor in fault.files
            if selected and fault.origin == "fdopen" and not fault.primary_seen:
                fault.primary_seen = True
                fault._fail("fdopen", fault.primary)
            stream = real_fdopen(descriptor, *args, **kwargs)
            return Stream(stream, descriptor) if selected else stream

        def syncing(descriptor):
            selected = descriptor in fault.files if fault.origin == "file_sync" else descriptor in fault.directories if fault.origin == "directory_sync" else False
            if selected and not fault.primary_seen:
                fault.primary_seen = True
                fault._fail(fault.origin, fault.primary)
            real_sync(descriptor)
            if descriptor in fault.files:
                fault.events.append("file_synced")
            if fault.origin == "directory_close" and descriptor in fault.directories:
                fault.synced_directory = descriptor
                fault.events.append("directory_synced")

        def closing(descriptor):
            if descriptor in fault.directories:
                fault.directories.remove(descriptor)
                result = real_close(descriptor)
                fault.directory_closes += 1
                fault.events.append("directory_closed")
                if fault.origin == "directory_close" and descriptor == fault.synced_directory:
                    fault.primary_seen = True
                    fault._fail("directory_close", fault.primary)
                if fault.directory_close is not None:
                    fault._fail("directory_close", fault.directory_close)
                return result
            if descriptor in fault.files:
                fault.files.remove(descriptor)
                fault.file_closes += 1
            return real_close(descriptor)

        def replacing(source, target, *args, **kwargs):
            result = real_replace(source, target, *args, **kwargs)
            if Path(source) in fault.paths:
                fault.paths.add(Path(target))
            return result

        def unlinking(path, *args, **kwargs):
            if path in fault.paths:
                fault.unlinks[path] = fault.unlinks.get(path, 0) + 1
                if fault.unlink is not None:
                    if fault.after_unlink:
                        real_unlink(path, *args, **kwargs)
                    fault._fail("unlink", fault.unlink)
            return real_unlink(path, *args, **kwargs)

        for name, operation in (("open", opening), ("fdopen", opening_stream), ("fsync", syncing), ("close", closing), ("replace", replacing)):
            patch.setattr(os, name, operation)
        patch.setattr(Path, "unlink", unlinking)


def _export(client, run_id, report):
    return client.post(f"/api/runs/{run_id}/exports", json={"command_id": str(uuid4()), "report_id": report["id"], "format": "json"})


@contextmanager
def _fresh(original, monkeypatch):
    application = original[0]
    with TemporaryDirectory(prefix="storage-history-", dir=Path(application.state.engine.url.database).parent) as name:
        directory = Path(name)
        with closing(sqlite3.connect(application.state.engine.url.database)) as source, closing(sqlite3.connect(directory / "native.sqlite")) as target:
            source.backup(target)
        configuration = replace(application.state.settings, artifact_directory=directory / "private", durability_control_directory=directory / "control")
        if application.state.settings.artifact_directory.exists():
            shutil.copytree(application.state.settings.artifact_directory, configuration.artifact_directory)
        else:
            configuration.artifact_directory.mkdir(mode=0o700)
        app = create_app(f"sqlite:///{directory / 'native.sqlite'}", settings=configuration)
        try:
            with monkeypatch.context() as patch:
                patch.setenv("ROUND_ROBIN_VISUAL_ENABLED", "1")
                with TestClient(app) as client:
                    yield app, client, *original[2:]
        finally:
            app.state.engine.dispose()


def _design(client, meeting, domain="general", *, mode="review_only"):
    brief = {"purpose": "Native cleanup history", "audience": "Test"}
    if domain != "general":
        brief["domain"] = domain
    if domain == "structured_diagram":
        brief.update(width=500, height=200)
    response = client.post(f"/api/meetings/{meeting}/design-sessions", json={"command_id": str(uuid4()), "mode": mode, "brief": brief, "maximum_usd": "0"})
    assert response.status_code == 201, response.text
    return response.json()


def _upload(client, design):
    data = png(metadata=True)
    return client.post(f"/api/design-sessions/{design['id']}/images", content=data, headers={"Content-Type": "image/png", "X-Command-Id": str(uuid4()), "X-Expected-Revision": str(design["revision"]), "X-Content-Sha256": hashlib.sha256(data).hexdigest()})


def _assert_gate(app, client, fault, response, *, gate=None):
    if gate is None:
        gate = any(code in PROTECTED for code in fault.errors)
    assert fault.primary_seen and fault.primary in fault.errors
    assert response.status_code in {200, 503}, response.text
    assert PRIVATE not in response.text
    assert client.get("/ready").status_code == (503 if gate else 200)
    assert durability.marker_pending(app.state.settings.artifact_directory, control_directory=app.state.settings.durability_control_directory) is gate
    with app.state.session_factory() as session:
        policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        assert bool(policy.metadata_json.get("durability_compromised")) is gate
    assert not fault.files and not fault.directories
    assert fault.file_closes == 1
    assert fault.directory_closes == int(fault.origin in {"directory_sync", "directory_close"})
    assert all(count == 1 for count in fault.unlinks.values())
    return gate


def _queue_other_owner(app, client):
    owner = "owner_directory_close_" + uuid4().hex
    with app.state.session_factory.begin() as session:
        session.add(Owner(id=owner))
    set_policy_flag(app.state.session_factory, name="spending_locked", value=False)
    assert client.get("/ready").status_code == 200
    app.dependency_overrides[require_owner] = lambda: owner
    try:
        created = client.post("/api/meetings", json={"command_id": str(uuid4()), "brief": sample_brief().model_dump(mode="json")})
        assert created.status_code == 201, created.text
        meeting_url = f"/api/meetings/{created.json()['id']}"
        checked = client.post(f"{meeting_url}/preflight", json={"command_id": str(uuid4()), "expected_draft_revision": 1, "mode": "simulated"})
        assert checked.status_code == 200 and not checked.json()["blockers"], checked.text
        started = client.post(f"{meeting_url}/runs", json={"command_id": str(uuid4()), "preflight_id": checked.json()["id"], "expected_draft_revision": 1})
        assert started.status_code == 202, started.text
    finally:
        app.dependency_overrides.pop(require_owner, None)
    run_id = started.json()["id"]
    with app.state.session_factory() as session:
        row = session.scalar(select(Outbox).where(Outbox.run_id == run_id, Outbox.kind == "advance"))
        assert (row.status, row.publication_attempts) == ("pending", 0)
        return owner, run_id, row.id


def _assert_local_directory_close(app, client, fault, response, other_work):
    assert fault.events == ["file_synced", "stream_closed", "directory_synced", "directory_closed", "directory_close"]
    assert fault.errors == [errno.EIO]
    assert not fault.harness_released

    owner, run_id, outbox_id = other_work
    published = []
    dispatch_once(session_factory=app.state.session_factory, sender=lambda *args: published.append(args))
    _assert_gate(app, client, fault, response, gate=False)
    assert published.count(("advance", run_id)) == 1
    with app.state.session_factory() as session:
        run = session.get(Run, run_id)
        assert (run.owner_id, run.status) == (owner, "queued")
        outbox = session.get(Outbox, outbox_id)
        assert (outbox.status, outbox.publication_attempts) == ("published", 1)
        policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        assert not policy.spending_locked
        assert not policy.metadata_json.get("dispatch_locked")


def _history(scenario, monkeypatch, histories):
    app, client, meeting, run_id, report = scenario
    old = _export(client, run_id, report).json()
    assert old["status"] == "ready"
    old_bytes = client.get(old["download_url"]).content
    with app.state.session_factory() as session:
        row = session.get(ExportRecord, old["id"])
        old_record = (row.status, row.path, row.sha256, row.report_version)
    with app.state.engine.connect() as connection:
        report_bytes = connection.exec_driver_sql("SELECT CAST(content AS BLOB) FROM report_versions WHERE id = ?", (report["id"],)).scalar_one()
    for kind, origin, primary, secondary, unlink, after_unlink in histories:
        other_work = _queue_other_owner(app, client) if origin == "directory_close" else None
        design = _design(client, meeting) if kind == "raster" else None
        fault = WriterFault(app.state.settings.artifact_directory, ".png" if kind == "raster" else ".pending", origin, primary, stream_close=secondary if origin in FILE_ORIGINS else None, directory_close=secondary if origin == "directory_sync" else None, unlink=unlink, after_unlink=after_unlink)
        with monkeypatch.context() as patch:
            with fault.installed(patch):
                response = _upload(client, design) if kind == "raster" else _export(client, run_id, report)
        if other_work:
            _assert_local_directory_close(app, client, fault, response, other_work)
            assert set(fault.unlinks) == fault.paths
            assert fault.paths and all(not path.exists() for path in fault.paths)
            gate = False
        else:
            gate = _assert_gate(app, client, fault, response)
        if secondary is not None and origin in FILE_ORIGINS + ["directory_sync"]:
            assert ("stream_close" if origin in FILE_ORIGINS else "directory_close") in fault.events
        assert fault.unlinks
        if kind == "export":
            result = response.json()
            assert (result["status"], result["error"], result["download_url"]) == ("failed", "export_storage_failed", None)
            with app.state.session_factory() as session:
                row = session.get(ExportRecord, result["id"])
                assert row.path is None and row.sha256 is None
            if other_work:
                assert {path.suffix for path in fault.paths} == {".pending", ".bin"}
                assert client.get(f"/api/exports/{result['id']}").json() == result
                unavailable = client.get(f"/api/exports/{result['id']}/download")
                assert unavailable.status_code == 409 and unavailable.json()["error"]["code"] == "export_unavailable"
        else:
            assert response.status_code == 503
            with app.state.session_factory() as session:
                assert session.scalar(select(DesignVersion).where(DesignVersion.session_id == design["id"])) is None
            if other_work:
                assert response.json()["error"]["code"] == "storage_unavailable"
                current = client.get(f"/api/design-sessions/{design['id']}")
                assert current.status_code == 200
                assert current.json()["revision"] == design["revision"]
                assert current.json()["versions"] == []
        assert client.get(f"/api/runs/{run_id}/report").json() == report
        assert client.get(old["download_url"]).content == old_bytes
        assert (app.state.settings.artifact_directory / old_record[1]).read_bytes() == old_bytes
        with app.state.session_factory() as session:
            row = session.get(ExportRecord, old["id"])
            assert (row.status, row.path, row.sha256, row.report_version) == old_record
        with app.state.engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT CAST(content AS BLOB) FROM report_versions WHERE id = ?", (report["id"],)).scalar_one() == report_bytes
        if gate:
            cleared = durability.storage_check(app.state.session_factory, app.state.settings.artifact_directory, clear=True, control_directory=app.state.settings.durability_control_directory)
            assert cleared["durability_gate_cleared"] and cleared["provider_requests"] == 0
        assert client.get("/ready").status_code == 200


def _local_followups(scenario, monkeypatch):
    app, client, _, run_id, report = scenario
    from round_robin.api import artifacts as routes

    def failed_render(*args, **kwargs):
        raise OSError(errno.EIO, PRIVATE)

    with monkeypatch.context() as patch:
        patch.setattr(routes, "render_saved_report", failed_render)
        response = _export(client, run_id, report)
    assert response.status_code == 200 and response.json()["status"] == "failed"
    assert response.json()["error"] == "export_render_failed"

    @app.get("/api/test-unrelated-after-storage-history")
    def unrelated_read():
        raise OSError(errno.EIO, PRIVATE)

    response = client.get("/api/test-unrelated-after-storage-history")
    assert response.status_code == 503 and PRIVATE not in response.text
    assert client.get("/ready").status_code == 200
    assert not durability.marker_pending(app.state.settings.artifact_directory, control_directory=app.state.settings.durability_control_directory)
    assert client.get(f"/api/runs/{run_id}/report").json() == report


@pytest.mark.parametrize("kind", ["export", "raster"])
def test_successful_artifact_directory_proof_close_stays_local(artifacts, monkeypatch, caplog, kind):
    with _fresh(artifacts, monkeypatch) as scenario:
        _, client, meeting, _, _ = scenario
        if kind == "raster":
            design = _design(client, meeting)
            saved = _upload(client, design)
            assert saved.status_code == 201, saved.text
            [candidate] = saved.json()["versions"]
            original_image = client.get(candidate["image_url"])
            assert original_image.status_code == 200
        _history(scenario, monkeypatch, [(kind, "directory_close", errno.EIO, None, None, False)])
        if kind == "raster":
            current = client.get(f"/api/design-sessions/{design['id']}")
            assert current.status_code == 200
            assert current.json()["versions"] == [candidate]
            image = client.get(candidate["image_url"])
            assert image.status_code == 200 and image.content == original_image.content
    assert PRIVATE not in caplog.text


@pytest.mark.parametrize("kind", ["export", "raster"])
@pytest.mark.parametrize("origin", FILE_ORIGINS + ["fdopen"] + PROOF_ORIGINS)
@pytest.mark.parametrize("primary,secondary", [(errno.EIO, errno.EMFILE), (errno.ENOSPC, errno.EBADF), (errno.EDQUOT, errno.EINTR), (errno.EMFILE, errno.ENOSPC), (errno.ENFILE, errno.EBADF)])
def test_protected_writer_and_proof_faults_survive_local_cleanup(artifacts, monkeypatch, caplog, kind, origin, primary, secondary):
    with _fresh(artifacts, monkeypatch) as scenario:
        _history(scenario, monkeypatch, [(kind, origin, primary, secondary, errno.EBADF, False)])
    assert PRIVATE not in caplog.text


def test_repeated_writer_cleanup_histories_do_not_leak_fault_scope(artifacts, monkeypatch, caplog):
    code = st.sampled_from(PROTECTED + LOCAL)
    history = st.tuples(st.sampled_from(["export", "raster"]), st.sampled_from(FILE_ORIGINS + ["fdopen"] + PROOF_ORIGINS), code, st.one_of(st.none(), code), st.one_of(st.none(), code), st.booleans())

    @settings(max_examples=10, deadline=None)
    @given(st.lists(history, min_size=1, max_size=4))
    def exercise(histories):
        with _fresh(artifacts, monkeypatch) as scenario:
            _history(scenario, monkeypatch, histories)
            # A protected history followed by an all-local operation must stay
            # local after the real gate is cleared; no recorder survives a call.
            _history(scenario, monkeypatch, [("export", "file_sync", errno.EMFILE, errno.EBADF, None, False)])
            _local_followups(scenario, monkeypatch)

    exercise()
    assert PRIVATE not in caplog.text


def test_first_protected_fault_retains_priority_across_cleanup_histories(tmp_path, monkeypatch):
    @settings(max_examples=12, deadline=None)
    @given(st.sampled_from(["export", "raster"]), st.sampled_from(FILE_ORIGINS + PROOF_ORIGINS), st.sampled_from(PROTECTED + LOCAL), st.sampled_from(PROTECTED + LOCAL), st.sampled_from(PROTECTED + LOCAL))
    def exercise(kind, origin, primary, secondary, unlink):
        with TemporaryDirectory(prefix="storage-priority-", dir=tmp_path) as name:
            directory = Path(name)
            store = ArtifactStore(directory)
            raster = validate_raster(png())
            fault = WriterFault(directory, ".pending" if kind == "export" else ".png", origin, primary, stream_close=secondary if origin in FILE_ORIGINS else None, directory_close=secondary if origin == "directory_sync" else None, unlink=unlink)
            with monkeypatch.context() as patch:
                with fault.installed(patch):
                    with pytest.raises(OSError) as caught:
                        if kind == "export":
                            store.put(b"bounded new fixture")
                        else:
                            store_raster(directory, raster)
            protected = [code for code in fault.errors if code in PROTECTED]
            assert fault.primary_seen and fault.unlinks
            assert not fault.files and not fault.directories
            if protected:
                assert type(caught.value).__name__ == "DurableStorageFailure"
                assert caught.value.errno == protected[0] and PRIVATE not in str(caught.value)
            else:
                assert isinstance(caught.value, OSError) and type(caught.value).__name__ != "DurableStorageFailure"

    exercise()


@pytest.mark.parametrize("suffix", [".svg", ".json", ".html", ".jsonl"])
@pytest.mark.parametrize("origin", ["file_sync", "directory_sync"])
def test_existing_native_source_and_manifest_boundaries_keep_protected_primary(artifacts, monkeypatch, suffix, origin):
    with _fresh(artifacts, monkeypatch) as (app, client, meeting, _, _):
        with monkeypatch.context() as patch:
            patch.setenv("ROUND_ROBIN_NATIVE_DIAGRAM_ENABLED", "1")
            patch.setenv("ROUND_ROBIN_NATIVE_INTERFACE_ENABLED", "1")
            patch.setenv("ROUND_ROBIN_NATIVE_RENDERER_IMAGE", "synthetic-native-fixture")
            domain = "native_interface" if suffix == ".html" else "structured_diagram"
            design = _design(client, meeting, domain) if suffix != ".jsonl" else None
            if suffix == ".html":
                from round_robin.api import visual as routes
                source = "<button id='run'>Run</button>"
                source_hash = hashlib.sha256(source.encode()).hexdigest()
                rendered = SimpleNamespace(source=source, source_hash=source_hash, raster=validate_raster(png()), renderer_version="synthetic-native-fixture", configuration_hash="a" * 64, checks=[{"status": "passed"}], snapshot=SimpleNamespace(model_dump=lambda **kwargs: {"source_sha256": source_hash, "fixture": True}))
                patch.setattr(routes, "render_interface", lambda *args, **kwargs: rendered)
                permit_synthetic_native_route(patch)
            fault = WriterFault(app.state.settings.artifact_directory, suffix, origin, errno.EIO, stream_close=errno.EMFILE if origin == "file_sync" else None, directory_close=errno.EBADF if origin == "directory_sync" else None)
            with fault.installed(patch):
                if suffix == ".jsonl":
                    response = client.request("DELETE", f"/api/meetings/{meeting}", json={"command_id": str(uuid4())})
                elif suffix == ".html":
                    response = client.post(f"/api/design-sessions/{design['id']}/native-interface", json={"command_id": str(uuid4()), "expected_revision": design["revision"], "source": source, "actions": []})
                else:
                    response = client.post(f"/api/design-sessions/{design['id']}/native-diagram", json={"command_id": str(uuid4()), "expected_revision": design["revision"], "diagram": {"width": 500, "height": 200, "nodes": [{"id": "saved_node", "label": "Input", "x": 20, "y": 20}], "edges": []}})
        assert response.status_code == 503 and PRIVATE not in response.text
        assert fault.primary_seen and errno.EIO in fault.errors
        assert durability.marker_pending(app.state.settings.artifact_directory, control_directory=app.state.settings.durability_control_directory)
        assert client.get("/ready").status_code == 503
        assert not fault.files and not fault.directories


@pytest.mark.parametrize(
    "origin,primary",
    [("directory_open", errno.EIO), ("directory_open", errno.EMFILE), ("directory_close", errno.EIO)],
    ids=["eio", "emfile", "read_only_directory_close_eio"],
)
def test_delete_manifest_directory_open_preserves_saved_report(artifacts, monkeypatch, origin, primary):
    with _fresh(artifacts, monkeypatch) as (app, client, meeting, run_id, report):
        other_work = _queue_other_owner(app, client) if origin == "directory_close" else None
        meeting_url = f"/api/meetings/{meeting}"
        report_url = f"/api/runs/{run_id}/report"
        original_report = client.get(report_url)
        assert original_report.status_code == 200 and original_report.json() == report
        assert client.get("/ready").status_code == 200
        with app.state.session_factory() as session:
            saved_meeting = session.get(Meeting, meeting)
            owner, fence, title = saved_meeting.owner_id, saved_meeting.execution_fence, saved_meeting.title
            run = session.get(Run, run_id)
            run_state = (run.status, run.version, run.execution_fence, run.owner_id, run.meeting_id, run.deployment_epoch)

        directory = app.state.settings.artifact_directory
        manifest = directory.parent / "deletion-manifest.jsonl"
        assert not manifest.exists()
        command_id = str(uuid4())
        fault = WriterFault(directory, ".jsonl", origin, primary)
        with monkeypatch.context() as patch, fault.installed(patch):
            response = client.request("DELETE", meeting_url, json={"command_id": command_id})

        assert response.status_code == 503 and response.json()["error"]["code"] == "storage_unavailable"
        assert fault.paths == {manifest}
        assert fault.errors == [primary]
        assert json.loads(manifest.read_text()) == {"meeting_id": meeting, "owner_id": owner, "execution_fence": fence + 1}
        with app.state.session_factory() as session:
            saved_meeting = session.get(Meeting, meeting)
            assert (saved_meeting.owner_id, saved_meeting.execution_fence, saved_meeting.title, saved_meeting.deleted_at) == (owner, fence, title, None)
            run = session.get(Run, run_id)
            assert (run.status, run.version, run.execution_fence, run.owner_id, run.meeting_id, run.deployment_epoch) == run_state
            assert session.get(DeletionRecord, meeting) is None
            assert session.get(Command, (owner, command_id)) is None
        assert client.get(meeting_url).status_code == 200
        saved_report = client.get(report_url)
        assert saved_report.status_code == 200 and saved_report.content == original_report.content
        if other_work:
            _assert_local_directory_close(app, client, fault, response, other_work)
        else:
            assert fault.events == ["file_synced", "stream_closed", "directory_open"]
            _assert_gate(app, client, fault, response)


@pytest.mark.parametrize("suffix", [".svg", ".json", ".html"], ids=["svg", "json", "html"])
@pytest.mark.parametrize(
    "origin,primary",
    [("stream_close", errno.EIO), ("stream_close", errno.EMFILE), ("directory_close", errno.EIO)],
    ids=["eio", "emfile", "read_only_directory_close_eio"],
)
def test_native_source_close_preserves_saved_candidate(artifacts, monkeypatch, suffix, origin, primary):
    with _fresh(artifacts, monkeypatch) as (app, client, meeting, _, _):
        other_work = _queue_other_owner(app, client) if origin == "directory_close" else None
        with monkeypatch.context() as patch:
            if suffix == ".html":
                from round_robin.api import visual as routes

                patch.setenv("ROUND_ROBIN_NATIVE_INTERFACE_ENABLED", "1")
                patch.setenv("ROUND_ROBIN_NATIVE_RENDERER_IMAGE", "synthetic-native-fixture")
                domain, route = "native_interface", "native-interface"
                bodies = [{"source": f"<button id='run'>{label}</button>", "actions": []} for label in ("Original", "New")]
                rendered_sources = []

                def render_fixture(source, *, viewport, actions):
                    rendered_sources.append(source)
                    source_hash = hashlib.sha256(source.encode()).hexdigest()
                    return SimpleNamespace(
                        source=source,
                        source_hash=source_hash,
                        raster=validate_raster(png(size=(48 + len(rendered_sources), 32))),
                        renderer_version="synthetic-native-fixture",
                        configuration_hash="a" * 64,
                        checks=[{"status": "passed"}],
                        snapshot=SimpleNamespace(model_dump=lambda **kwargs: {"source_sha256": source_hash, "fixture": True}),
                    )

                patch.setattr(routes, "render_interface", render_fixture)
                permit_synthetic_native_route(patch)
            else:
                patch.setenv("ROUND_ROBIN_NATIVE_DIAGRAM_ENABLED", "1")
                domain, route = "structured_diagram", "native-diagram"
                bodies = [
                    {"diagram": {"width": 500, "height": 200, "nodes": [{"id": "saved_node", "label": label, "x": 20, "y": 20}], "edges": []}}
                    for label in ("Original", "New")
                ]
            design = _design(client, meeting, domain, mode="improve")
            design_url = f"/api/design-sessions/{design['id']}"
            first = client.post(f"{design_url}/{route}", json={"command_id": str(uuid4()), "expected_revision": design["revision"], **bodies[0]})
            assert first.status_code == 201 and first.json()["render_status"] == "ready", first.text
            saved_design = first.json()
            [candidate] = saved_design["versions"]
            source_url = f"/api/design-versions/{candidate['id']}/source{suffix}"
            original_source = client.get(source_url)
            original_image = client.get(candidate["image_url"])
            assert original_source.status_code == original_image.status_code == 200
            hash_key = "svg_hash" if suffix == ".svg" else "source_hash"
            assert hashlib.sha256(original_source.content).hexdigest() == candidate["provenance"][hash_key]
            assert hashlib.sha256(original_image.content).hexdigest() == candidate["canonical_hash"]
            assert client.get("/ready").status_code == 200

            fault = WriterFault(app.state.settings.artifact_directory, suffix, origin, primary)
            with fault.installed(patch):
                response = client.post(f"{design_url}/{route}", json={"command_id": str(uuid4()), "expected_revision": saved_design["revision"], **bodies[1]})

        assert response.status_code == 503 and response.json()["error"]["code"] == "storage_unavailable"
        assert fault.errors == [primary]
        [new_path] = fault.paths
        assert new_path.suffix == suffix and new_path.stem != candidate["provenance"][hash_key]
        if suffix == ".html":
            assert rendered_sources == [body["source"] for body in bodies]
        with app.state.session_factory() as session:
            assert list(session.scalars(select(DesignVersion.id).where(DesignVersion.session_id == design["id"]))) == [candidate["id"]]
        current = client.get(design_url)
        assert current.status_code == 200
        assert current.json()["revision"] == saved_design["revision"]
        assert current.json()["versions"] == [candidate]
        assert current.json()["state"]["renderer_attempts"] == saved_design["state"]["renderer_attempts"] + 1
        downloaded_source = client.get(source_url)
        downloaded_image = client.get(candidate["image_url"])
        assert downloaded_source.status_code == downloaded_image.status_code == 200
        assert downloaded_source.content == original_source.content
        assert downloaded_image.content == original_image.content
        if other_work:
            _assert_local_directory_close(app, client, fault, response, other_work)
        else:
            assert fault.events == ["file_synced", "stream_closed", "stream_close"]
            _assert_gate(app, client, fault, response)


def test_scoped_fault_recording_is_independent_between_threads_and_later_reads(tmp_path, monkeypatch):
    stores = {label: ArtifactStore(tmp_path / label) for label in ("protected", "local")}
    real_open, real_sync = os.open, os.fsync
    descriptors = {}
    mutex = threading.Lock()
    barrier = threading.Barrier(2)

    def opening(path, flags, *args, **kwargs):
        descriptor = real_open(path, flags, *args, **kwargs)
        if flags & os.O_CREAT and Path(path).suffix == ".pending":
            with mutex:
                descriptors[descriptor] = Path(path).parent.name
        return descriptor

    def syncing(descriptor):
        with mutex:
            label = descriptors.pop(descriptor, None)
        if label is not None:
            barrier.wait(timeout=5)
            raise OSError(errno.EIO if label == "protected" else errno.EMFILE, PRIVATE)
        return real_sync(descriptor)

    def store(label):
        try:
            stores[label].put(b"private bounded fixture")
        except BaseException as error:
            return type(error).__name__, getattr(error, "errno", None)
        return None

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", opening)
        patch.setattr(os, "fsync", syncing)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {label: pool.submit(store, label) for label in stores}
            results = {label: future.result(timeout=10) for label, future in futures.items()}
    assert results == {"protected": ("DurableStorageFailure", errno.EIO), "local": ("OSError", errno.EMFILE)}
    key, digest = stores["local"].put(b"healthy later bytes")
    assert stores["local"].read(key, digest) == b"healthy later bytes"
    with monkeypatch.context() as patch:
        def unreadable(*args, **kwargs):
            raise OSError(errno.EIO, PRIVATE)
        patch.setattr(os, "open", unreadable)
        with pytest.raises(OSError) as caught:
            stores["local"].read(key, digest)
    assert type(caught.value).__name__ == "OSError"


def test_nested_purge_keeps_protected_unlink_across_local_lifecycle_close(tmp_path, monkeypatch):
    store = ArtifactStore(tmp_path / "private")
    key, _ = store.put(b"selected cleanup bytes")
    retained_key, retained_hash = store.put(b"retained immutable bytes")
    target = store._path(key)
    real_open, real_close, real_unlink = os.open, os.close, Path.unlink
    descriptors, events = set(), []

    def opening(path, flags, *args, **kwargs):
        descriptor = real_open(path, flags, *args, **kwargs)
        if Path(path).name == ".artifact-lifecycle.lock":
            descriptors.add(descriptor)
        return descriptor

    def unlinking(path, *args, **kwargs):
        if path == target:
            events.append("protected_unlink")
            raise OSError(errno.EIO, PRIVATE)
        return real_unlink(path, *args, **kwargs)

    def closing(descriptor):
        if descriptor in descriptors:
            descriptors.remove(descriptor)
            real_close(descriptor)
            events.append("local_lock_close")
            raise OSError(errno.EMFILE, PRIVATE)
        return real_close(descriptor)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", opening)
        patch.setattr(Path, "unlink", unlinking)
        patch.setattr(os, "close", closing)
        with pytest.raises(OSError) as caught:
            store.purge(key)
    assert events == ["protected_unlink", "local_lock_close"] and not descriptors
    assert type(caught.value).__name__ == "DurableStorageFailure" and caught.value.errno == errno.EIO
    assert PRIVATE not in str(caught.value)
    assert store.read(retained_key, retained_hash) == b"retained immutable bytes"
