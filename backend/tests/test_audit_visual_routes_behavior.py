import asyncio
from datetime import timedelta
from hashlib import sha256
import hmac
from io import BytesIO
import json
import struct
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from PIL import Image
import pytest
from sqlalchemy import select

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import command, create as create_meeting
from backend.tests.test_deep_visual_routes import funded_visual_routes, improve_body, prepare, read
from backend.tests.test_image_provider import image_configuration
from backend.tests.test_visual import png, visual_app
from round_robin.api import visual as routes
from round_robin.database.models import Command, utcnow
from round_robin.database.services import lock_policies
from round_robin.database.visual_models import DesignOperation, DesignSession
from round_robin.operations.maintenance import maintenance
from round_robin.visual.assets import validate_raster
from round_robin.visual.service import reap_asset_reservations, reserve_asset_storage
from round_robin.worker.image_tasks import dispatch_pending_image_operations, execute_image_operation, reconcile_image_operations


def _upload_headers(design, data, identity=None):
    return {
        "Content-Type": "image/png", "X-Command-Id": str(identity or uuid4()),
        "X-Expected-Revision": str(design["revision"]), "X-Content-Sha256": sha256(data).hexdigest(),
    }


def _upload(client, design, data, identity=None):
    return client.post(
        f"/api/design-sessions/{design['id']}/images", content=data, headers=_upload_headers(design, data, identity),
    )


def _cancel(client, design, revision=None):
    return client.post(f"/api/design-sessions/{design['id']}/cancel", json=command(
        expected_revision=design["revision"] if revision is None else revision,
    ))


def _image_ticks(app, sent):
    reconcile_image_operations(session_factory=app.state.session_factory)
    dispatch_pending_image_operations(session_factory=app.state.session_factory, sender=sent.append)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-api-views-1")
def test_visual_api_views_1(visual_app):
    app, client, _, design = visual_app
    ids = [f"visualupload_{uuid4().hex}" for _ in range(4)]
    with app.state.session_factory.begin() as session:
        row = session.get(DesignSession, design["id"])
        for identity in ids:
            hold = reserve_asset_storage(session, row, identity)
            hold.created_at = utcnow() - timedelta(minutes=11)
    _image_ticks(app, [])
    service = maintenance(app.state.session_factory, app.state.settings.artifact_directory)
    assert service["provider_requests"] == 0
    upload = _upload(client, design, png())
    with app.state.session_factory() as session:
        statuses = [session.get(DesignOperation, identity).payload["status"] for identity in ids]
    if upload.status_code == 429 and upload.json()["error"]["code"] == "storage_quota" and statuses == ["reserved"] * 4:
        raise AuditBehaviorFailure("visual-api-views-1", "Abandoned storage holds still refused a healthy upload after maintenance")
    assert upload.status_code == 201 and upload.json()["upload_status"] == "ready"
    assert statuses == ["released"] * 4


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-api-views-4")
def test_visual_api_views_4():
    gradient = Image.new("I;16", (256, 1))
    gradient.putdata([level * 257 for level in range(256)])
    data = BytesIO()
    gradient.save(data, format="PNG")
    canonical = validate_raster(data.getvalue(), "image/png")
    with Image.open(BytesIO(canonical.canonical_bytes)) as reproduced:
        grey = reproduced.convert("L")
        levels = [grey.getpixel((position, 0)) for position in range(256)]
    assert levels[0] == 0 and levels[-1] == 255
    if levels[64] == levels[128] == levels[192] == 255:
        raise AuditBehaviorFailure("visual-api-views-4", "Canonicalization clipped intermediate 16-bit greys to white")
    assert all(abs(levels[position] - position) <= 1 for position in (64, 128, 192))


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-api-views-5")
def test_visual_api_views_5(visual_app, monkeypatch):
    app, _, _, design = visual_app
    data = png()
    decoded_on_server_loop = []
    normal_decode = routes.validate_raster

    def record_decode(*args, **kwargs):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        decoded_on_server_loop.append(loop)
        return normal_decode(*args, **kwargs)

    monkeypatch.setattr(routes, "validate_raster", record_decode)

    async def upload():
        loop = asyncio.get_running_loop()
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 5555))
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            assert (await client.get("/health")).status_code == 200
            response = await client.post(
                f"/api/design-sessions/{design['id']}/images", content=data, headers=_upload_headers(design, data),
            )
            assert response.status_code == 201 and response.json()["upload_status"] == "ready"
        return loop

    server_loop = asyncio.run(upload())
    if decoded_on_server_loop == [server_loop]:
        raise AuditBehaviorFailure("visual-api-views-5", "The upload decoded and re-encoded pixels on the API event loop")
    assert len(decoded_on_server_loop) == 1 and server_loop not in decoded_on_server_loop


def _corrupt_checksum(data):
    broken = bytearray(data)
    position = 8
    while position < len(broken):
        length = struct.unpack_from(">I", broken, position)[0]
        kind = bytes(broken[position + 4:position + 8])
        if kind == b"IDAT":
            broken[position + 8 + length] ^= 1
            return bytes(broken)
        position += 12 + length
    raise AssertionError("The test image has no data checksum to alter")


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-api-views-6")
def test_visual_api_views_6(visual_app):
    app, _, _, design = visual_app
    identity = uuid4()
    fixture = png()
    corrupted = _corrupt_checksum(fixture)
    with TestClient(app, raise_server_exceptions=False) as client:
        upload = _upload(client, design, corrupted, identity)
        receipt = client.get(f"/api/commands/{identity}")
        assert receipt.status_code == 200 and receipt.json()["outcome"] == "committed"
        outcome = receipt.json()["result"]["upload_status"]
        assert not read(client, design)["versions"]
        control = _upload(client, design, fixture)
        assert control.status_code == 201 and control.json()["upload_status"] == "ready"
    if upload.status_code == 500 and outcome == "processing":
        raise AuditBehaviorFailure("visual-api-views-6", "A decoder checksum error left the original upload marked as processing")
    assert upload.status_code == 422 and outcome == "failed"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-api-views-7")
def test_visual_api_views_7(funded_visual_routes):
    app, client, design, requests, _ = funded_visual_routes
    accepted = client.post(
        f"/api/design-sessions/{design['id']}/improvements", json=improve_body(prepare(client, design, "generate")),
    )
    assert accepted.status_code == 202
    identity, = accepted.json()["accepted_operation_ids"]
    cancelled = _cancel(client, design, accepted.json()["revision"])
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
    sent = []
    _image_ticks(app, sent)
    saved = read(client, design)
    assert not sent and not requests
    if any(item["id"] == identity and item["status"] == "queued" for item in saved["pending_operations"]):
        raise AuditBehaviorFailure("visual-api-views-7", "Cancelled visual work kept its queued status after reconciliation")
    assert not saved["pending_operations"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-api-views-8")
def test_visual_api_views_8(funded_visual_routes):
    app, client, design, requests, _ = funded_visual_routes
    assert prepare(client, design, "generate")["blockers"] == []
    with app.state.session_factory.begin() as session:
        _, owner = lock_policies(session, "owner_local")
        owner.spending_locked = True
    route = f"/api/design-sessions/{design['id']}"
    quote = client.post(f"{route}/preflight", json=command(expected_revision=design["revision"], action="generate"))
    assert quote.status_code == 200, quote.text
    offer = quote.json()
    if offer["blockers"]:
        assert any("spend" in blocker.lower() or "lock" in blocker.lower() for blocker in offer["blockers"])
        return
    response = client.post(f"{route}/improvements", json=improve_body(offer))
    assert response.status_code == 202
    identity, = response.json()["accepted_operation_ids"]
    outcome = execute_image_operation(
        identity, session_factory=app.state.session_factory, artifact_directory=app.state.settings.artifact_directory,
    )
    assert not requests
    if outcome["status"] == "blocked":
        raise AuditBehaviorFailure("visual-api-views-8", "Preflight offered paid visual work the spending lock refused at dispatch")
    pytest.fail(f"Locked paid visual work returned an unexpected outcome: {outcome}")


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-api-views-10")
def test_visual_api_views_10(visual_app):
    app, client, meeting, first = visual_app

    def add(meeting_id, number):
        return client.post(f"/api/meetings/{meeting_id}/design-sessions", json=command(
            mode="review_only", brief={"purpose": f"Synthetic design {number}", "audience": "Reviewer"},
            recipients=[], maximum_usd="0",
        ))

    assert _cancel(client, first).status_code == 200
    for number in range(1, 30):
        design = add(meeting["id"], number)
        assert design.status_code == 201
        assert _cancel(client, design.json()).status_code == 200
    with app.state.session_factory() as session:
        statuses = list(session.scalars(select(DesignSession.status)))
        assert len(statuses) == 30 and set(statuses) == {"cancelled"}
    next_meeting = create_meeting(client)
    next_design = add(next_meeting["id"], 31)
    if next_design.status_code == 429 and next_design.json()["error"]["code"] == "quota_exceeded":
        raise AuditBehaviorFailure("visual-api-views-10", "Cancelled visual sessions exhausted the owner's lifetime creation allowance")
    assert next_design.status_code == 201


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-api-views-11")
def test_visual_api_views_11(funded_visual_routes):
    app, client, design, requests, _ = funded_visual_routes
    capabilities = client.get("/api/visual/capabilities").json()
    preflight = prepare(client, design, "generate")
    accepted = client.post(f"/api/design-sessions/{design['id']}/improvements", json=improve_body(preflight))
    assert accepted.status_code == 202
    identity, = accepted.json()["accepted_operation_ids"]
    result = execute_image_operation(
        identity, session_factory=app.state.session_factory, artifact_directory=app.state.settings.artifact_directory,
    )
    assert result["status"] == "persisted"
    assert [request["kind"] for request in requests] == ["generation"]
    if capabilities.get("status_polls", 0) == preflight["limits"].get("polls") == 60:
        raise AuditBehaviorFailure("visual-api-views-11", "A synchronous image provider was quoted an unavailable remote status-poll allowance")
    assert not capabilities.get("status_polls") and not preflight["limits"].get("polls")


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-core-10")
def test_visual_core_10(visual_app):
    app, client, meeting, design = visual_app
    identity = uuid4()
    data = png()
    encoded = json.dumps({"kind": "upload_design", "body": {
        "session_id": design["id"], "expected_revision": design["revision"],
        "sha256": sha256(data).hexdigest(), "byte_size": len(data),
    }}, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    digest = hmac.new(app.state.settings.command_hash_key.encode(), encoded, sha256).hexdigest()
    with app.state.session_factory.begin() as session:
        row = session.get(DesignSession, design["id"])
        hold = reserve_asset_storage(session, row, f"visualupload_{identity.hex}")
        hold.created_at = utcnow() - timedelta(minutes=11)
        session.add(Command(
            owner_id="owner_local", command_id=str(identity), command_type="upload_design", body_hash=digest,
            resource_id=design["id"], meeting_id=meeting["id"], status_code=201,
            result={**design, "upload_status": "processing"},
        ))
    before = _upload(client, design, data, identity)
    assert before.status_code == 201 and before.json()["upload_status"] == "processing"
    with app.state.session_factory.begin() as session:
        assert reap_asset_reservations(session, app.state.settings.artifact_directory) == 1
    after = _upload(client, design, data, identity)
    if after.status_code == 503 and after.json()["error"]["code"] == "saved_result_unavailable":
        with app.state.session_factory() as session:
            receipt = session.get(Command, ("owner_local", str(identity))).result
        assert receipt["upload_status"] == receipt["render_status"] == "expired"
        raise AuditBehaviorFailure("visual-core-10", "Expiring an upload added an unrelated render status and invalidated replay")
    assert after.status_code == 201 and after.json()["upload_status"] == "expired"
