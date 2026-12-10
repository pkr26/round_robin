"""Only failed private storage mutations may close deployment durability."""

import errno
import os
from pathlib import Path
from uuid import uuid4

import pytest
from hypothesis import given, settings, strategies as st
from sqlalchemy import select

from backend.tests.test_artifacts_api import artifacts
from backend.tests.test_image_provider import image_configuration, pixels
from backend.tests.test_image_worker import FakeImageAdapter, image_factory, seed_image
from backend.tests.test_visual import visual_app
from round_robin.database.models import BudgetOperation, ExportRecord, Meeting, PolicyBucket, Run, utcnow
from round_robin.database.visual_models import DesignOperation, DesignSession, DesignVersion
from round_robin.operations.durability import marker_pending
from round_robin.worker import image_tasks


PRIVATE = "PRIVATE_STORAGE_SCOPE_SENTINEL"
DURABILITY_ERRNOS = [errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EROFS, errno.EACCES, errno.EPERM]


def _export(client, run, report):
    return client.post(f"/api/runs/{run}/exports", json={"command_id": str(uuid4()), "report_id": report["id"], "format": "json"})


def _healthy_unrelated_write(client):
    from round_robin.fixtures import sample_brief
    assert client.get("/ready").status_code == 200
    response = client.post("/api/meetings", json={"command_id": str(uuid4()), "brief": sample_brief().model_dump(mode="json")})
    assert response.status_code == 201, response.text


@pytest.mark.parametrize("code", DURABILITY_ERRNOS)
def test_unscoped_route_oserror_stays_local(artifacts, code, caplog):
    app, client, _, run, report = artifacts

    @app.get("/api/test-unrelated-read")
    def unrelated_read():
        raise OSError(code, PRIVATE)

    response = client.get("/api/test-unrelated-read")
    assert response.status_code == 503
    assert PRIVATE not in response.text + caplog.text
    _healthy_unrelated_write(client)
    assert client.get(f"/api/runs/{run}/report").json() == report


def test_repeated_unscoped_io_errors_never_assert_a_private_storage_fault(artifacts):
    app, client, _, run, report = artifacts
    fault = {"code": errno.EIO}

    @app.get("/api/test-unscoped-fault-sequence")
    def unrelated_failure():
        raise OSError(fault["code"], PRIVATE)

    @settings(max_examples=20, deadline=None)
    @given(st.lists(st.sampled_from(DURABILITY_ERRNOS + [errno.EMFILE, errno.ENFILE]), min_size=1, max_size=8))
    def exercise(codes):
        for code in codes:
            fault["code"] = code
            response = client.get("/api/test-unscoped-fault-sequence")
            assert response.status_code == 503 and PRIVATE not in response.text
            assert client.get("/ready").status_code == 200
            assert client.get(f"/api/runs/{run}/report").json() == report

    exercise()
    _healthy_unrelated_write(client)


@pytest.mark.parametrize("origin,code", [("render", errno.ENOSPC), ("render", errno.EIO), ("write", errno.EMFILE), ("write", errno.ENFILE)])
def test_renderer_and_descriptor_failures_only_fail_export(artifacts, monkeypatch, origin, code):
    app, client, _, run, report = artifacts
    from round_robin.api import artifacts as routes
    real_open = os.open

    def failed_render(*args, **kwargs):
        raise OSError(code, PRIVATE)

    def failed_open(path, flags, *args, **kwargs):
        if Path(path).name.startswith("export_") and str(path).endswith(".pending") and flags & os.O_CREAT:
            raise OSError(code, PRIVATE)
        return real_open(path, flags, *args, **kwargs)

    if origin == "render":
        monkeypatch.setattr(routes, "render_saved_report", failed_render)
    else:
        monkeypatch.setattr(os, "open", failed_open)
    response = _export(client, run, report)
    assert response.status_code == 200 and response.json()["status"] == "failed", response.text
    assert response.json()["download_url"] is None and PRIVATE not in response.text
    _healthy_unrelated_write(client)
    assert client.get(f"/api/runs/{run}/report").json() == report


@pytest.mark.parametrize("code", DURABILITY_ERRNOS)
def test_private_export_create_fault_stays_closed(artifacts, monkeypatch, code):
    app, client, _, run, report = artifacts
    real_open = os.open

    def failed_open(path, flags, *args, **kwargs):
        if Path(path).name.startswith("export_") and str(path).endswith(".pending") and flags & os.O_CREAT:
            raise OSError(code, PRIVATE)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", failed_open)
    response = _export(client, run, report)
    assert response.status_code == 200 and response.json()["status"] == "failed", response.text
    assert response.json()["download_url"] is None and PRIVATE not in response.text
    assert client.get("/ready").status_code == 503
    assert client.get(f"/api/runs/{run}/report").json() == report
    assert marker_pending(app.state.settings.artifact_directory)


@pytest.mark.parametrize("origin", ["mkdir", "file_sync", "directory_sync", "replace"])
def test_export_mutation_proof_failures_never_publish_ready(artifacts, monkeypatch, origin):
    app, client, _, run, report = artifacts
    directory = app.state.settings.artifact_directory.resolve()
    real_open, real_sync, real_replace, real_mkdir = os.open, os.fsync, os.replace, Path.mkdir
    descriptors = {}

    def tracked_open(path, flags, *args, **kwargs):
        descriptor = real_open(path, flags, *args, **kwargs)
        descriptors[descriptor] = Path(path)
        return descriptor

    def failed_sync(descriptor):
        path = descriptors.get(descriptor)
        if (origin == "file_sync" and path and str(path).endswith(".pending")
                or origin == "directory_sync" and path == directory):
            raise OSError(errno.EIO, PRIVATE)
        return real_sync(descriptor)

    def failed_replace(source, target, *args, **kwargs):
        if origin == "replace" and Path(target).name.startswith("export_"):
            raise OSError(errno.EIO, PRIVATE)
        return real_replace(source, target, *args, **kwargs)

    def failed_mkdir(path, *args, **kwargs):
        if origin == "mkdir" and path == directory:
            raise OSError(errno.EROFS, PRIVATE)
        return real_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", tracked_open)
    monkeypatch.setattr(os, "fsync", failed_sync)
    monkeypatch.setattr(os, "replace", failed_replace)
    monkeypatch.setattr(Path, "mkdir", failed_mkdir)
    response = _export(client, run, report)
    assert response.status_code in {200, 503}
    if response.status_code == 200:
        assert response.json()["status"] == "failed" and response.json()["download_url"] is None
    assert PRIVATE not in response.text
    assert client.get("/ready").status_code == 503
    assert client.get(f"/api/runs/{run}/report").json() == report
    assert marker_pending(directory)


@pytest.mark.parametrize(("code", "closes_gate"), [(errno.EIO, True), (errno.EMFILE, False)])
def test_export_reservation_keeps_storage_error_classification(artifacts, monkeypatch, code, closes_gate):
    from backend.tests.test_durability_service_owner_histories import _install_outer_rollback_fault

    app, client, _, run, report = artifacts
    directory = app.state.settings.artifact_directory.resolve()
    progress = []
    mkdir = Path.mkdir

    def unavailable_export_directory(path, *args, **kwargs):
        if path == directory:
            progress.append("native_mutation_fault")
            raise OSError(code, PRIVATE)
        return mkdir(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "mkdir", unavailable_export_directory)
        _install_outer_rollback_fault(patch, directory, progress, "local_emfile")
        response = _export(client, run, report)

    assert progress == ["native_mutation_fault", "real_outer_rollback_completed"]
    assert response.status_code == 503 and PRIVATE not in response.text
    assert marker_pending(directory) is closes_gate
    assert client.get("/ready").status_code == (503 if closes_gate else 200)
    assert client.get(f"/api/runs/{run}/report").json() == report


def test_expired_export_keeps_first_storage_error_during_cleanup(artifacts, monkeypatch):
    from round_robin.api import artifacts as routes

    app, client, _, run, report = artifacts
    directory = app.state.settings.artifact_directory.resolve()
    render, unlink = routes.render_saved_report, Path.unlink
    expired = []
    faults = []

    def render_after_expiration(*args, **kwargs):
        with app.state.session_factory.begin() as session:
            export = session.scalars(select(ExportRecord).where(
                ExportRecord.run_id == run, ExportRecord.status == "pending"
            )).one()
            export.status, export.error_code = "failed", "export_interrupted"
            expired.append(export.id)
        return render(*args, **kwargs)

    def unavailable_artifact_cleanup(path, *args, **kwargs):
        if path.parent == directory and path.name.startswith("export_") and path.suffix == ".bin":
            code = errno.EIO if not faults else errno.EMFILE
            faults.append(code)
            raise OSError(code, PRIVATE)
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(routes, "render_saved_report", render_after_expiration)
        patch.setattr(Path, "unlink", unavailable_artifact_cleanup)
        response = _export(client, run, report)

    assert len(expired) == 1 and faults == [errno.EIO, errno.EMFILE]
    assert response.status_code == 503 and PRIVATE not in response.text
    assert marker_pending(directory)
    assert client.get("/ready").status_code == 503
    assert client.get(f"/api/runs/{run}/report").json() == report
    with app.state.session_factory() as session:
        export = session.get(ExportRecord, expired[0])
        assert export.status == "failed" and export.path is None


@pytest.mark.parametrize("origin,gate", [("mkdir", True), ("read", False)])
def test_download_keeps_read_failures_local_and_propagates_private_directory_write(artifacts, monkeypatch, origin, gate):
    app, client, _, run, report = artifacts
    exported = _export(client, run, report).json()
    assert exported["status"] == "ready"
    directory = app.state.settings.artifact_directory.resolve()
    real_open, real_mkdir = os.open, Path.mkdir

    def failed_open(path, flags, *args, **kwargs):
        if origin == "read" and Path(path).name.startswith("export_") and Path(path).suffix == ".bin":
            raise OSError(errno.EIO, PRIVATE)
        return real_open(path, flags, *args, **kwargs)

    def failed_mkdir(path, *args, **kwargs):
        if origin == "mkdir" and path == directory:
            raise OSError(errno.EROFS, PRIVATE)
        return real_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", failed_open)
    monkeypatch.setattr(Path, "mkdir", failed_mkdir)
    response = client.get(exported["download_url"])
    if origin == "mkdir":
        assert response.status_code == 200 and response.json() == report
        assert client.get("/ready").status_code == 200
        response = _export(client, run, report)
    assert response.status_code == 503 and PRIVATE not in response.text
    assert client.get("/ready").status_code == (503 if gate else 200)
    assert client.get(f"/api/runs/{run}/report").json() == report


@pytest.mark.parametrize("origin", ["lifecycle_lock", "unlink", "manifest"])
def test_private_cleanup_and_manifest_mutations_stay_closed(artifacts, monkeypatch, origin):
    app, client, meeting_id, run, report = artifacts
    from round_robin.api import artifacts as routes
    real_render, real_open, real_unlink = routes.render_saved_report, os.open, Path.unlink

    def late_render(*args, **kwargs):
        rendered = real_render(*args, **kwargs)
        with app.state.session_factory.begin() as session:
            session.get(Meeting, meeting_id).deleted_at = utcnow()
            session.get(Run, run).execution_fence += 1
        return rendered

    def failed_open(path, flags, *args, **kwargs):
        name = Path(path).name
        if (origin == "lifecycle_lock" and name == ".artifact-lifecycle.lock" and flags & os.O_CREAT
                or origin == "manifest" and name == "deletion-manifest.jsonl" and flags & os.O_APPEND):
            raise OSError(errno.EROFS, PRIVATE)
        return real_open(path, flags, *args, **kwargs)

    def failed_unlink(path, *args, **kwargs):
        if origin == "unlink" and path.name.startswith("export_") and path.suffix == ".bin":
            raise OSError(errno.EROFS, PRIVATE)
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", failed_open)
    monkeypatch.setattr(Path, "unlink", failed_unlink)
    if origin == "manifest":
        response = client.request("DELETE", f"/api/meetings/{meeting_id}", json={"command_id": str(uuid4())})
    else:
        monkeypatch.setattr(routes, "render_saved_report", late_render)
        response = _export(client, run, report)
    assert response.status_code == 503 and PRIVATE not in response.text
    assert client.get("/ready").status_code == 503
    assert marker_pending(app.state.settings.artifact_directory)


@pytest.mark.parametrize("suffix", [".png", ".svg", ".json"])
def test_native_private_write_failure_closes_gate_after_route_rollback(visual_app, monkeypatch, suffix):
    app, client, meeting, _ = visual_app
    monkeypatch.setenv("ROUND_ROBIN_NATIVE_DIAGRAM_ENABLED", "1")
    design = client.post(f"/api/meetings/{meeting['id']}/design-sessions", json={"command_id": str(uuid4()), "mode": "review_only", "brief": {"purpose": "Bounded native storage", "audience": "Test", "domain": "structured_diagram", "width": 500, "height": 200}, "maximum_usd": "0"}).json()
    real_open = os.open

    def failed_open(path, flags, *args, **kwargs):
        if Path(path).suffix == suffix and "visual" in Path(path).parts and flags & os.O_CREAT:
            raise OSError(errno.EROFS, PRIVATE)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", failed_open)
    response = client.post(f"/api/design-sessions/{design['id']}/native-diagram", json={"command_id": str(uuid4()), "expected_revision": design["revision"], "diagram": {"width": 500, "height": 200, "nodes": [{"id": "node_saved", "label": "Input", "x": 20, "y": 20}], "edges": []}})
    assert response.status_code == 503 and PRIVATE not in response.text, response.text
    assert client.get("/ready").status_code == 503
    with app.state.session_factory() as session:
        assert session.scalar(select(DesignVersion).where(DesignVersion.session_id == design["id"])) is None


@pytest.mark.parametrize("origin,code,gate", [
    ("write", errno.ENOSPC, True),
    ("write", errno.EMFILE, False),
    ("read", errno.EIO, False),
    ("cleanup", errno.EIO, False),
])
def test_image_receipt_io_fault_never_resends_or_marks_unrelated_reads(image_factory, image_configuration, tmp_path, monkeypatch, origin, code, gate):
    artifacts = tmp_path / "artifacts"
    control = tmp_path / "control"
    image_factory.configure(info={"artifact_directory": artifacts, "durability_control_directory": control})
    design_id, operation_id = seed_image(image_factory, image_configuration)
    namespace = artifacts / "visual" / "owner_image" / design_id
    real_open = os.open
    real_iterdir = Path.iterdir
    faults = []

    def failed_open(path, flags, *args, **kwargs):
        access = "write" if flags & os.O_CREAT else "read"
        if Path(path).suffix == ".png" and origin == access:
            faults.append(origin)
            raise OSError(code, PRIVATE)
        return real_open(path, flags, *args, **kwargs)

    def failed_cleanup(path):
        if origin == "cleanup" and path == namespace:
            faults.append(origin)
            raise OSError(code, PRIVATE)
        return real_iterdir(path)

    if origin == "read":
        from round_robin.visual.assets import validate_canonical_raster, store_raster
        raster = validate_canonical_raster(pixels())
        saved_asset = store_raster(namespace, raster)
    elif origin == "cleanup":
        namespace.mkdir(parents=True)

    class Adapter(FakeImageAdapter):
        def submit(self, packet, authorization, *, idempotency_key):
            result = super().submit(packet, authorization, idempotency_key=idempotency_key)
            result["actual_usd"] = "0.03"
            if origin == "cleanup":
                result["image_bytes"] = b"synthetic malformed image"
            return result

    adapter = Adapter("openai", image_configuration, image_factory)
    monkeypatch.setattr(os, "open", failed_open)
    monkeypatch.setattr(Path, "iterdir", failed_cleanup)
    monkeypatch.setattr(image_tasks.time, "sleep", lambda _: None)
    arguments = {
        "session_factory": image_factory,
        "provider_registry": {"openai": adapter},
        "artifact_directory": artifacts,
    }
    result = image_tasks.execute_image_operation(operation_id, **arguments)
    assert result["status"] == "persisted", result
    assert adapter.calls == 1 and faults == [origin]
    assert marker_pending(artifacts, control_directory=control) is gate
    if origin == "read":
        assert saved_asset.read_bytes() == raster.canonical_bytes
    expected_error = "storage_unavailable"
    if gate:
        expected_error = "late_image_result_fenced"
    elif origin == "cleanup":
        expected_error = "invalid_image_result"
    with image_factory() as session:
        assert session.scalar(select(DesignVersion)) is None
        ledger = session.get(BudgetOperation, operation_id)
        assert (ledger.status, ledger.settled_usd) == ("settled", "0.03")
        assert ledger.metadata_json["provider_request_id"] == "synthetic_image_request"
        assert ledger.metadata_json["executor_capacity"] == {"completed": True}
        operation = session.get(DesignOperation, operation_id)
        assert operation.payload["status"] == ("fenced" if gate else "failed")
        assert operation.payload["error_code"] == expected_error
        assert operation.payload["provider_request_id"] == "synthetic_image_request"
        assert operation.payload["usage_status"] == "reported"
        assert operation.payload["lease_owner"] is None and operation.payload["lease_expires_at"] is None
        assert PRIVATE not in str(operation.payload)
        storage = session.get(DesignOperation, operation.payload["storage_reservation_id"])
        assert storage.payload["status"] == "released"
        settled = session.get(DesignSession, design_id).state["operations"][operation_id]
        assert (settled["status"], settled["actual"]) == ("settled", "0.03")
        policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        assert bool(policy.metadata_json.get("durability_compromised")) is gate
    assert image_tasks.execute_image_operation(operation_id, **arguments)["status"] == "already_authorized_or_settled"
    assert adapter.calls == 1 and faults == [origin]


@pytest.mark.parametrize(("suffix", "fault", "gates"), [
    (".bin", errno.EIO, True),
    (".bin.pending", errno.EIO, True),
    (".bin.pending", errno.EMFILE, False),
])
def test_native_retention_distinguishes_protected_unlink_from_local_descriptor_fault(artifacts, monkeypatch, suffix, fault, gates):
    from datetime import timedelta
    from round_robin.operations.maintenance import maintenance

    app, client, _, run, report = artifacts
    directory = app.state.settings.artifact_directory.resolve()
    exported = _export(client, run, report).json()
    assert exported["status"] == "ready"
    original = client.get(exported["download_url"]).content
    orphan = directory / ("export_" + uuid4().hex + suffix)
    orphan.write_bytes(b"synthetic orphan artifact bytes")
    dry_before = utcnow() - timedelta(days=8)
    os.utime(orphan, (dry_before.timestamp(), dry_before.timestamp()))
    called = []
    real_unlink = Path.unlink

    def unlink(path, *args, **kwargs):
        if path == orphan:
            called.append(path)
            raise OSError(fault, "synthetic retention unlink failure")
        return real_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", unlink)
        with pytest.raises(OSError) as failure:
            maintenance(app.state.session_factory, directory)

    assert called == [orphan] and failure.value.errno == fault
    assert orphan.read_bytes() == b"synthetic orphan artifact bytes"
    assert client.get(exported["download_url"]).content == original
    assert client.get(f"/api/runs/{run}/report").json() == report
    readiness = client.get("/ready")
    assert readiness.status_code == (503 if gates else 200), {
        "suffix": suffix, "fault": errno.errorcode[fault],
        "exception_type": type(failure.value).__name__, "ready": readiness.json(),
        "marker": marker_pending(directory),
    }
    assert marker_pending(directory) is gates
