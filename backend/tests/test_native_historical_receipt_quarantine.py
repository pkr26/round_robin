"""Execution quarantine precedes ready-receipt replay; saved history stays readable."""
from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

from round_robin.api import visual
from round_robin.database.models import Command
from round_robin.database.record_integrity import command_body_hash
from round_robin.database.visual_models import DesignOperation, DesignSession
from round_robin.visual.assets import validate_raster
from round_robin.visual.service import (
    commit_version,
    design_view,
    reserve_asset_storage,
    save_interface_source,
)
from round_robin.visual.views import NativeRenderView

from backend.tests.test_api import command
from backend.tests.test_visual import png
from backend.tests.test_visual import visual_app as visual_app  # noqa: PLC0414


def test_native_quarantine_precedes_committed_ready_replay_and_preserves_history(
    visual_app, monkeypatch
):
    app, client, meeting, _ = visual_app
    monkeypatch.setenv("ROUND_ROBIN_VISUAL_ENABLED", "1")
    monkeypatch.setenv("ROUND_ROBIN_NATIVE_INTERFACE_ENABLED", "1")
    monkeypatch.setenv("ROUND_ROBIN_NATIVE_RENDERER_IMAGE", "synthetic-enabled-image")
    created = client.post(f"/api/meetings/{meeting['id']}/design-sessions", json=command(
        mode="review_only", maximum_usd="0", recipients=[], brief={
            "purpose": "Preserve a pre-quarantine native receipt", "audience": "Test reviewer",
            "domain": "native_interface", "width": 400, "height": 300,
        },
    ))
    assert created.status_code == 201, created.text
    design = created.json()
    identity = uuid4()
    source = "<button id='run'>Saved historical native source</button>"
    body = command(expected_revision=design["revision"], source=source, actions=[])
    body["command_id"] = str(identity)
    normalized = visual.NativeInterfaceCommand.model_validate(body).model_dump(mode="json")
    reservation_id = "visualrender_" + identity.hex
    raster = validate_raster(png((400, 300)))
    # Seed completed, local-only persisted history; no route policy bypass,
    # renderer, provider, Docker command or browser is used to build this fixture.
    with app.state.session_factory.begin() as session:
        saved = session.get(DesignSession, design["id"])
        owner = saved.owner_id
        saved.state = {**saved.state, "renderer_attempts": 1}
        reserve_asset_storage(session, saved, reservation_id)
        root = app.state.settings.artifact_directory / "visual"
        version = commit_version(
            session, saved, raster, root, expected_fence=saved.execution_fence,
            source_kind="native_interface", storage_reservation_id=reservation_id,
        )
        rendered = SimpleNamespace(
            source=source, source_hash=sha256(source.encode()).hexdigest(),
            renderer_version="saved-historical-fixture", configuration_hash="a" * 64,
            checks=[], snapshot=SimpleNamespace(model_dump=lambda **kwargs: {"historical_fixture": True}),
        )
        save_interface_source(session, saved, version, rendered, root)
        ready = NativeRenderView.model_validate({
            **design_view(session, saved), "render_status": "ready",
        }).model_dump(mode="json")
        digest = command_body_hash(session, "render_native_interface", {"session_id": saved.id, **normalized})
        session.add(Command(
            owner_id=owner, command_id=str(identity), command_type="render_native_interface",
            body_hash=digest, resource_id=saved.id, meeting_id=meeting["id"],
            result=ready, status_code=201, gone=False,
        ))
        version_id = version.id
        reservation_before = deepcopy(session.get(DesignOperation, reservation_id).payload)
    receipt_url = f"/api/commands/{identity}"
    source_url = f"/api/design-versions/{version_id}/source.html"
    image_url = f"/api/design-versions/{version_id}/image"
    design_url = f"/api/design-sessions/{design['id']}"
    receipt_before = client.get(receipt_url)
    assert receipt_before.status_code == 200, receipt_before.text
    assert receipt_before.json()["status_code"] == 201
    assert receipt_before.json()["result"] == ready
    assert client.get(source_url).status_code == client.get(image_url).status_code == 200
    assert client.get(source_url).text == source
    assert client.get(image_url).content == raster.canonical_bytes
    design_before = client.get(design_url).json()

    def no_renderer(*args, **kwargs):
        raise AssertionError("A historical replay must never start rendering")

    monkeypatch.setattr(visual, "render_interface", no_renderer)
    for _ in range(2):
        response = client.post(design_url + "/native-interface", json=body)
        assert response.status_code == 404, response.text
        assert response.json()["error"]["code"] == "native_renderer_disabled"
    assert client.get(receipt_url).json() == receipt_before.json()
    assert client.get(design_url).json() == design_before
    assert client.get(source_url).text == source
    assert client.get(image_url).content == raster.canonical_bytes
    with app.state.session_factory() as session:
        receipt = session.get(Command, (owner, str(identity)))
        assert (receipt.command_type, receipt.body_hash, receipt.result, receipt.status_code, receipt.gone) == (
            "render_native_interface", digest, ready, 201, False,
        )
        assert session.get(DesignOperation, reservation_id).payload == reservation_before
