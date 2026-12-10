"""A real typed mutation fault survives its native transaction/session owner."""

import errno
import hashlib
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, SessionTransaction

import round_robin.app

from backend.tests.test_artifacts_api import artifacts
from backend.tests.test_image_provider import image_configuration, pixels
from backend.tests.test_image_worker import FakeImageAdapter, image_factory, seed_image
from backend.tests.test_storage_cleanup_histories import PRIVATE, WriterFault, _design, _export, _fresh, _upload
from backend.tests.test_visual import png
from round_robin.database.models import BudgetOperation, ExportRecord
from round_robin.database.visual_models import DesignOperation, DesignVersion
from round_robin.operations import durability
from round_robin.visual.assets import validate_raster
from round_robin.worker import image_tasks
from backend.tests.legacy_native_route import permit_synthetic_native_route


OWNER_CASES = [("raster", "outer"), ("raster", "close"), ("diagram", "outer"), ("diagram", "nested"), ("diagram", "close"), ("interface", "outer"), ("interface", "nested"), ("interface", "close"), ("export", "commit"), ("export", "close"), ("read", "outer"), ("read", "close")]


def _owner_fault(patch, directory, fault, cleanup, events, *, unrelated=False, target_sessions=None):
    real_rollback, real_commit, real_close = SessionTransaction.rollback, SessionTransaction.commit, Session.close

    def eligible(session):
        return session.info.get("artifact_directory") == directory and (target_sessions is None or session in target_sessions) and not events and (fault.primary_seen or unrelated)

    def rolling_back(transaction, *args, **kwargs):
        selected = eligible(transaction.session) and ((cleanup == "outer" and transaction.parent is None) or (cleanup == "nested" and transaction.parent is not None))
        result = real_rollback(transaction, *args, **kwargs)
        if selected:
            events.append("real_" + cleanup + "_rollback_then_local_failure")
            raise OSError(errno.EMFILE, PRIVATE)
        return result

    def committing(transaction, *args, **kwargs):
        selected = cleanup == "commit" and transaction.parent is None and eligible(transaction.session)
        result = real_commit(transaction, *args, **kwargs)
        if selected:
            events.append("real_export_commit_then_local_failure")
            raise OSError(errno.EMFILE, PRIVATE)
        return result

    def closing(session, *args, **kwargs):
        selected = cleanup == "close" and eligible(session)
        result = real_close(session, *args, **kwargs)
        if selected:
            events.append("real_session_close_then_local_failure")
            raise OSError(errno.EMFILE, PRIVATE)
        return result

    patch.setattr(SessionTransaction, "rollback", rolling_back)
    patch.setattr(SessionTransaction, "commit", committing)
    patch.setattr(Session, "close", closing)


@pytest.mark.parametrize("origin,cleanup", OWNER_CASES)
def test_native_owner_cleanup_preserves_only_real_mutation_provenance(artifacts, monkeypatch, caplog, origin, cleanup):
    with _fresh(artifacts, monkeypatch) as (app, client, meeting, run_id, report):
        events = []
        response_error = None
        suffix = ".pending" if origin == "export" else ".svg" if origin == "diagram" else ".html" if origin == "interface" else ".png"
        design = _design(client, meeting, "structured_diagram" if origin == "diagram" else "native_interface" if origin == "interface" else "general") if origin in {"raster", "diagram", "interface"} else None
        old = _export(client, run_id, report).json()
        assert old["status"] == "ready"
        old_bytes = client.get(old["download_url"]).content
        fault = WriterFault(app.state.settings.artifact_directory, suffix, "file_sync", errno.EIO)

        @app.get("/api/test-unrelated-owner-read")
        def unrelated_read():
            with app.state.session_factory() as session, session.begin():
                raise OSError(errno.EIO, PRIVATE)

        with monkeypatch.context() as patch:
            patch.setenv("ROUND_ROBIN_NATIVE_DIAGRAM_ENABLED", "1")
            patch.setenv("ROUND_ROBIN_NATIVE_INTERFACE_ENABLED", "1")
            patch.setenv("ROUND_ROBIN_NATIVE_RENDERER_IMAGE", "synthetic-native-fixture")
            if origin == "interface":
                from round_robin.api import visual as routes
                source = "<button id='run'>Run</button>"
                digest = hashlib.sha256(source.encode()).hexdigest()
                rendered = SimpleNamespace(source=source, source_hash=digest, raster=validate_raster(png()), renderer_version="synthetic-native-fixture", configuration_hash="a"*64, checks=[{"status":"passed"}], snapshot=SimpleNamespace(model_dump=lambda **kwargs:{"source_sha256":digest,"fixture":True}))
                patch.setattr(routes,"render_interface",lambda *args,**kwargs:rendered)
                permit_synthetic_native_route(patch)
            target_sessions = None
            if origin == "export":
                from round_robin.api import artifacts as export_routes
                target_sessions = set()
                real_owner_lock = export_routes.owner_lock
                def owner_lock(session, *args, **kwargs):
                    target_sessions.add(session)
                    return real_owner_lock(session, *args, **kwargs)
                patch.setattr(export_routes, "owner_lock", owner_lock)
            with fault.installed(patch):
                _owner_fault(patch, app.state.settings.artifact_directory, fault, cleanup, events, unrelated=origin == "read", target_sessions=target_sessions)
                try:
                    if origin == "raster":
                        response = _upload(client, design)
                    elif origin == "diagram":
                        response = client.post(f"/api/design-sessions/{design['id']}/native-diagram",json={"command_id":str(uuid4()),"expected_revision":design["revision"],"diagram":{"width":500,"height":200,"nodes":[{"id":"saved_node","label":"Input","x":20,"y":20}],"edges":[]}})
                    elif origin == "interface":
                        response = client.post(f"/api/design-sessions/{design['id']}/native-interface",json={"command_id":str(uuid4()),"expected_revision":design["revision"],"source":source,"actions":[]})
                    elif origin == "export":
                        response = _export(client, run_id, report)
                    else:
                        response = client.get("/api/test-unrelated-owner-read")
                except RuntimeError as error:
                    if origin != "export" or cleanup != "close" or str(error) != "Caught handled exception, but response already started.":
                        raise
                    response_error = str(error)

        expected_event = "real_export_commit_then_local_failure" if cleanup == "commit" else "real_session_close_then_local_failure" if cleanup == "close" else "real_"+cleanup+"_rollback_then_local_failure"
        assert events == [expected_event]
        assert fault.primary_seen is (origin != "read")
        if response_error is None:
            assert response.status_code in ({200, 503} if origin == "export" else {503}) and PRIVATE not in response.text + caplog.text
            if response.status_code == 200:
                assert response.json()["status"] == "failed" and response.json()["download_url"] is None
        else:
            # Native request-scope teardown can occur after response start.
            # This control still requires the real close and persistent gate.
            assert origin == "export" and cleanup == "close"
            assert PRIVATE not in response_error + caplog.text
        expected_gate = origin != "read"
        assert durability.marker_pending(app.state.settings.artifact_directory,control_directory=app.state.settings.durability_control_directory) is expected_gate
        assert client.get("/ready").status_code == (503 if expected_gate else 200)
        assert client.get(old["download_url"]).content == old_bytes
        assert client.get(f"/api/runs/{run_id}/report").json() == report
        if design:
            with app.state.session_factory() as session:
                assert session.scalar(select(DesignVersion).where(DesignVersion.session_id == design["id"])) is None


@pytest.mark.parametrize("cleanup", ["outer", "nested", "close"])
def test_image_receipt_owner_cleanup_keeps_gate_and_once_only_usage(image_factory, image_configuration, tmp_path, monkeypatch, cleanup):
    directory, control = tmp_path / "private", tmp_path / "control"
    image_factory.configure(info={"artifact_directory":directory,"durability_control_directory":control})
    _, operation_id = seed_image(image_factory,image_configuration)
    class ReportedAdapter(FakeImageAdapter):
        def submit(self, *args, **kwargs):
            return {**super().submit(*args, **kwargs), "actual_usd": "0.03"}
    adapter = ReportedAdapter("openai",image_configuration,image_factory)
    fault = WriterFault(directory,".png","file_sync",errno.EIO)
    events = []
    with monkeypatch.context() as patch:
        patch.setattr(image_tasks.time,"sleep",lambda _:None)
        with fault.installed(patch):
            _owner_fault(patch,directory,fault,cleanup,events)
            result = image_tasks.execute_image_operation(operation_id,session_factory=image_factory,provider_registry={"openai":adapter},artifact_directory=directory)
    expected_event = "real_session_close_then_local_failure" if cleanup == "close" else "real_"+cleanup+"_rollback_then_local_failure"
    assert events == [expected_event] and fault.primary_seen
    assert adapter.calls == 1 and result["status"] in {"persisted","persistence_unconfirmed"}
    assert durability.marker_pending(directory,control_directory=control)
    with image_factory() as session:
        assert session.scalar(select(DesignVersion)) is None
        ledger = session.get(BudgetOperation, operation_id)
        operation = session.get(DesignOperation, operation_id)
        assert (ledger.status, ledger.settled_usd) == ("settled", "0.03")
        assert ledger.metadata_json["provider_request_id"] == "synthetic_image_request"
        assert operation.payload["provider_request_id"] == "synthetic_image_request"
        assert operation.payload["status"] == "fenced"
        assert not {"image_bytes", "canonical_bytes"} & operation.payload.keys()
        original = (ledger.status, ledger.reserved_usd, ledger.settled_usd, ledger.metadata_json)
    image_tasks.execute_image_operation(operation_id,session_factory=image_factory,provider_registry={"openai":adapter},artifact_directory=directory)
    assert adapter.calls == 1
    with image_factory() as session:
        ledger = session.get(BudgetOperation, operation_id)
        assert (ledger.status, ledger.reserved_usd, ledger.settled_usd, ledger.metadata_json) == original
