import base64
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
import random
import threading
from uuid import uuid4

from billiard.exceptions import SoftTimeLimitExceeded
import httpx
from PIL import Image
import pytest

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import command
from backend.tests.test_deep_visual_routes import execute, funded_visual_routes, improve_body, prepare, read
from backend.tests.test_image_provider import authorization, image_configuration, pixels, synthetic_image_configuration
from backend.tests.test_visual import visual_app
from round_robin.database.models import BudgetOperation
from round_robin.database.services import lock_policies
from round_robin.database.visual_models import DesignOperation, DesignSession
from round_robin.providers import images
from round_robin.providers.base import ProviderFailure
from round_robin.visual.assets import validate_raster
from round_robin.visual.reviews import PixelView, independent_review_packet, issue_review_receipt
from round_robin.visual.schemas import ImageCapabilities, VisualBrief
from round_robin.worker import image_tasks


def _vision_packet(configuration, provider, *, compare=False):
    current = pixels("green")
    digest = sha256(current).hexdigest()
    views = [PixelView(current, digest)]
    prior = None
    if compare:
        parent = pixels("blue")
        parent_hash = sha256(parent).hexdigest()
        views.append(PixelView(parent, parent_hash, "comparison_parent_version_version_one"))
        prior = {"parent_version_id": "version_one", "parent_hash": parent_hash, "findings": []}
    capability = ImageCapabilities.model_validate(configuration["capabilities"][provider])
    receipt = issue_review_receipt(capability, "version_two", digest, views)
    brief = VisualBrief(purpose="Retain the approved label geometry", audience="Reviewer")
    return {**independent_review_packet(brief, receipt, views, prior_context=prior), "kind": "vision",
            "owner_id": "owner_one", "session_id": "session_one", "step_id": "step_one", "timeout_seconds": 10}


def _vision_response(provider, *, identity="provider_receipt_fixture"):
    text = json.dumps({"findings": [], "limitations": []})
    if provider == "google":
        return httpx.Response(200, json={
            "responseId": identity, "modelVersion": "served-google-snapshot",
            "usageMetadata": {"promptTokenCount": 120, "totalTokenCount": 240},
            "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": text}]}}],
        })
    return httpx.Response(200, headers={"x-request-id": identity}, json={
        "stop_reason": "end_turn", "usage": {"input_tokens": 120, "output_tokens": 120},
        "content": [{"type": "text", "text": text}],
    })


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-image-worker-2")
def test_visual_image_worker_2(image_configuration):
    sent = []

    def respond(wire):
        sent.append(wire)
        return _vision_response("google")

    adapter = images.HTTPImageProvider("google", image_configuration, api_key="synthetic", transport=httpx.MockTransport(respond))
    result = adapter.review(_vision_packet(image_configuration, "google"), authorization("vision"))
    assert len(sent) == 1 and result["status"] == "completed"
    assert result["usage"]["totalTokenCount"] == 240
    if result["actual_usd"] is None and result["provider_request_id"] is None:
        raise AuditBehaviorFailure("visual-image-worker-2", "A successful critic response supplied usage and an ID that could not settle its receipt")
    assert result["actual_usd"] is not None and result["provider_request_id"] == "provider_receipt_fixture"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-image-worker-4")
def test_visual_image_worker_4(image_configuration):
    observed = []

    def respond(wire):
        body = json.loads(wire.content)
        observed.append(body)
        if body["max_tokens"] < 3500 and not body.get("thinking"):
            return httpx.Response(200, headers={"x-request-id": "synthetic-truncated"}, json={
                "stop_reason": "max_tokens", "content": [], "usage": {"input_tokens": 3000, "output_tokens": body["max_tokens"]},
            })
        return _vision_response("anthropic")

    adapter = images.HTTPImageProvider("anthropic", image_configuration, api_key="synthetic", transport=httpx.MockTransport(respond))
    request = _vision_packet(image_configuration, "anthropic", compare=True)
    try:
        result = adapter.review(request, authorization("vision"))
    except ProviderFailure as error:
        body, = observed
        assert len(request["images"]) == 2
        if error.code == "truncated" and error.provider_request_id == "synthetic-truncated" and body["max_tokens"] == 2048:
            raise AuditBehaviorFailure("visual-image-worker-4", "The critic quote left insufficient response space for the mocked reasoning and review") from error
        raise
    assert result["status"] == "completed" and len(observed) == 1


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-image-worker-5")
def test_visual_image_worker_5(visual_app, tmp_path, monkeypatch):
    from dataclasses import replace as _runtime_mode_replace
    from round_robin.orchestration import configuration as _runtime_mode_configuration
    monkeypatch.setattr(_runtime_mode_configuration, "settings", _runtime_mode_replace(_runtime_mode_configuration.settings, execution_mode="live"))
    app, client, meeting, _ = visual_app
    config = synthetic_image_configuration()
    for name in ("anthropic", "google"):
        config["capabilities"][name]["maximum_input_bytes"] = 1000
    file = tmp_path / "small-critic-limit.json"
    file.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setenv("ROUND_ROBIN_PAID_ACCESS", "1")
    monkeypatch.setenv("ROUND_ROBIN_IMAGE_CONFIG_FILE", str(file))
    app.state.settings = replace(app.state.settings, paid_access_enabled=True, execution_mode="live")
    with app.state.session_factory.begin() as session:
        for bucket in lock_policies(session, "owner_local"):
            bucket.spending_locked, bucket.limit_usd = False, "10"
            bucket.metadata_json = {"daily_usd": "10", "monthly_usd": "50", "deployment_epoch": 1}
    created = client.post(f"/api/meetings/{meeting['id']}/design-sessions", json=command(
        mode="review_only", maximum_usd="2", recipients=["anthropic", "google"],
        brief={"purpose": "Review a synthetic patterned photo", "audience": "Reviewer"},
    ))
    assert created.status_code == 201, created.text
    design = created.json()
    data = BytesIO()
    color = random.Random(492).randbytes(3 * 32 * 32)
    Image.frombytes("RGB", (32, 32), color).save(data, format="JPEG", quality=28)
    original = data.getvalue()
    canonical = validate_raster(original, "image/jpeg")
    assert len(original) < 1000 < len(canonical.canonical_bytes)
    uploaded = client.post(f"/api/design-sessions/{design['id']}/images", content=original, headers={
        "content-type": "image/jpeg", "x-command-id": str(uuid4()),
        "x-expected-revision": str(design["revision"]), "x-content-sha256": sha256(original).hexdigest(),
    })
    assert uploaded.status_code == 201 and uploaded.json()["upload_status"] == "ready"
    design = uploaded.json()
    offer = prepare(client, design, "review")
    queued = client.post(f"/api/design-sessions/{design['id']}/reviews", json=command(
        expected_revision=design["revision"], preflight_id=offer["id"],
    ))
    assert queued.status_code == 202, queued.text

    outgoing = []

    def record(provider, wire):
        outgoing.append((provider, json.loads(wire.content)))
        return _vision_response(provider)

    cfg = images.load_image_configuration()
    registry = {provider: images.HTTPImageProvider(
        provider, cfg, api_key="synthetic", transport=httpx.MockTransport(lambda wire, name=provider: record(name, wire)),
    ) for provider in ("anthropic", "google")}
    for identity in queued.json()["accepted_operation_ids"]:
        image_tasks.execute_image_operation(
            identity, session_factory=app.state.session_factory, provider_registry=registry,
            artifact_directory=app.state.settings.artifact_directory,
        )
    observed = read(client, design)
    failures = observed["operation_failures"]
    if not outgoing and len(failures) == 2 and all(item["error"] == "ValueError" for item in failures):
        raise AuditBehaviorFailure("visual-image-worker-5", "A successful photo upload remained unreviewable because the full PNG exceeded both bounds")
    if outgoing:
        assert observed["versions"][0]["coverage"]["complete"]
    assert len(outgoing) == 2 and not failures


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-image-worker-7")
def test_visual_image_worker_7(image_configuration):
    sent = []

    def respond(wire):
        sent.append(json.loads(wire.content))
        return _vision_response("anthropic")

    packet = _vision_packet(image_configuration, "anthropic", compare=True)
    adapter = images.HTTPImageProvider("anthropic", image_configuration, api_key="synthetic", transport=httpx.MockTransport(respond))
    assert adapter.review(packet, authorization("vision"))["status"] == "completed"
    blocks = sent[0]["messages"][0]["content"]
    idx = [index for index, block in enumerate(blocks) if block["type"] == "image"]
    assert len(idx) == 2
    assert [base64.b64decode(blocks[index]["source"]["data"]) for index in idx] == packet["images"]
    if idx == [0, 1] and len(blocks) == 3 and blocks[-1]["type"] == "text":
        view_metadata = json.loads(blocks[-1]["text"])["views"]
        assert view_metadata[0]["view_index"] == 0 and "comparison_parent_version_" in view_metadata[1]["transform"]
        raise AuditBehaviorFailure("visual-image-worker-7", "Both images arrived before any inline candidate or parent labels")
    assert all(index > 0 and blocks[index - 1]["type"] == "text" for index in idx)
    assert "candidate" in blocks[idx[0] - 1]["text"].lower() and "parent" in blocks[idx[1] - 1]["text"].lower()


def _generation(client, design):
    accepted = client.post(
        f"/api/design-sessions/{design['id']}/improvements", json=improve_body(prepare(client, design, "generate")),
    )
    assert accepted.status_code == 202
    identity, = accepted.json()["accepted_operation_ids"]
    return identity


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-image-worker-8")
def test_visual_image_worker_8(funded_visual_routes):
    app, client, design, requests, _ = funded_visual_routes
    execute(app, _generation(client, design))
    generated = read(client, design)
    for operation in generated["pending_operations"]:
        execute(app, operation["id"])
    reviewed = read(client, design)
    assert reviewed["versions"][0]["coverage"]["complete"] and not reviewed["pending_operations"]
    assert [request["kind"] for request in requests] == ["generation", "vision", "vision"]
    with app.state.session_factory.begin() as session:
        row = session.get(DesignSession, design["id"])
        row.state = {**row.state, "admitted_at": row.state["admitted_at"] - 35 * 60}
    image_tasks.reconcile_image_operations(session_factory=app.state.session_factory)

    after = read(client, design)
    if after["status"] == "expired" and not after["pending_operations"]:
        raise AuditBehaviorFailure("visual-image-worker-8", "Thirty-five minutes reading completed reviews consumed the active image budget")
    assert after["status"] == "active"
    assert prepare(client, after, "edit")["blockers"] == []


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-image-worker-11")
def test_visual_image_worker_11(funded_visual_routes, monkeypatch):
    app, client, design, requests, _ = funded_visual_routes
    identity = _generation(client, design)
    received = []

    def interrupt_after_response(*args, **kwargs):
        assert [request["kind"] for request in requests] == ["generation"]
        received.append(True)
        raise SoftTimeLimitExceeded("Synthetic soft timeout during publication")

    monkeypatch.setattr(image_tasks, "commit_version", interrupt_after_response)
    try:
        image_tasks.execute_image_operation(
            identity, session_factory=app.state.session_factory, artifact_directory=app.state.settings.artifact_directory,
        )
    except SoftTimeLimitExceeded:
        pass
    assert received == [True] and not read(client, design)["versions"]
    with app.state.session_factory() as session:
        ledger = session.get(BudgetOperation, identity)
        assert ledger.run_id == design["id"] and ledger.owner_id == "owner_local"
        provider_id = ledger.metadata_json.get("provider_request_id")
        if provider_id is None and ledger.status in {"reserved", "unknown"}:
            raise AuditBehaviorFailure("visual-image-worker-11", "A soft deadline after provider response discarded the paid request identity")
        assert provider_id == "synthetic-route-1"


class _HeldImageBody(httpx.SyncByteStream):
    def __init__(self, body):
        self.body = body
        self.reading = threading.Event()
        self.released = threading.Event()
        self.closed = threading.Event()
        self.delivered = threading.Event()
        self.finished = threading.Event()

    def __iter__(self):
        self.reading.set()
        try:
            assert self.released.wait(timeout=15), "Synthetic response was never released"
            if self.closed.is_set():
                raise httpx.ReadError("Synthetic response stream closed during the read")
            self.delivered.set()
            yield self.body
        finally:
            self.finished.set()

    def close(self):
        self.closed.set()
        self.released.set()


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="visual-image-worker-12")
def test_visual_image_worker_12(funded_visual_routes, monkeypatch):
    app, client, template, _, _ = funded_visual_routes
    load_provider = image_tasks.configured_image_provider
    heartbeat = image_tasks._heartbeat
    image_body = json.dumps({"data": [{"b64_json": base64.b64encode(pixels("blue")).decode()}]}).encode()
    assert image_tasks.image_app.conf.worker_concurrency == 1

    def new_design(purpose):
        response = client.post(f"/api/meetings/{template['meeting_id']}/design-sessions", json=command(
            mode="improve", maximum_usd="2", recipients=["openai", "anthropic", "google"],
            brief={"purpose": purpose, "audience": "Test reviewer", "width": 64, "height": 64},
        ))
        assert response.status_code == 201, response.text
        return response.json()

    def cancel_during_read(request_id):
        cancelled = new_design("Hold the first image response")
        following = new_design("Generate on the same worker after cancellation")
        first_id, following_id = _generation(client, cancelled), _generation(client, following)
        held = _HeldImageBody(image_body)
        cancel_committed, heartbeat_stopped = threading.Event(), threading.Event()
        requests = []

        def respond(request):
            assert request.url.path == "/v1/images/generations"
            submitted = json.loads(json.loads(request.content)["prompt"])["brief"]["purpose"]
            requests.append(submitted)
            if submitted == cancelled["brief"]["purpose"]:
                headers = {"x-request-id": request_id} if request_id else {}
                return httpx.Response(200, headers=headers, stream=held)
            assert submitted == following["brief"]["purpose"]
            return httpx.Response(200, headers={"x-request-id": "synthetic-following"}, content=image_body)

        class CloseableTransport(httpx.MockTransport):
            held_response = None

            def handle_request(self, request):
                response = super().handle_request(request)
                if response.stream is held:
                    self.held_response = response
                return response

            def close(self):
                if self.held_response is not None:
                    self.held_response.close()

        def configured_provider(provider, configuration):
            adapter = load_provider(provider, configuration)
            adapter.transport = CloseableTransport(respond)
            return adapter

        def observed_heartbeat(operation_id, *args):
            if operation_id == first_id:
                cancel_committed.wait(timeout=15)
            heartbeat(operation_id, *args)
            if operation_id == first_id:
                heartbeat_stopped.set()

        def execute_operation(identity):
            return image_tasks.execute_image_operation(
                identity, session_factory=app.state.session_factory,
                artifact_directory=app.state.settings.artifact_directory,
            )

        with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=1) as worker:
            patch.setattr(image_tasks, "configured_image_provider", configured_provider)
            patch.setattr(image_tasks, "_heartbeat", observed_heartbeat)
            patch.setattr(image_tasks, "IMAGE_HEARTBEAT_SECONDS", 0.01)
            active = worker.submit(execute_operation, first_id)
            try:
                assert held.reading.wait(timeout=5), "The first operation never blocked on the response body"
                running = read(client, cancelled)
                assert running["state"]["request_count"] == running["state"]["submission_count"] == 1
                pending = worker.submit(execute_operation, following_id)
                response = client.post(f"/api/design-sessions/{cancelled['id']}/cancel", json=command(
                    expected_revision=running["revision"],
                ))
                assert response.status_code == 200, response.text
                assert response.json()["status"] == "cancelled"
                assert response.json()["state"]["fence"] == running["state"]["fence"] + 1
                cancel_committed.set()
                assert heartbeat_stopped.wait(timeout=5), "The first operation did not observe cancellation"
                done, _ = wait([pending], timeout=2)
                if done:
                    assert active.done() and held.closed.is_set() and held.finished.is_set()
                    assert not held.delivered.is_set()
                    slot_blocked = False
                else:
                    assert active.running() and not pending.running()
                    assert not held.released.is_set() and not held.finished.is_set()
                    assert requests == [cancelled["brief"]["purpose"]]
                    slot_blocked = True
            finally:
                # Only cleanup can deliver an un-aborted response.
                cancel_committed.set()
                held.released.set()
            assert active.result(timeout=5)["status"] in {"persisted", "cancelled", "aborted"}
            assert pending.result(timeout=5)["status"] == "persisted"

        assert held.delivered.is_set() == slot_blocked
        assert requests == [cancelled["brief"]["purpose"], following["brief"]["purpose"]]
        assert not read(client, cancelled)["versions"] and len(read(client, following)["versions"]) == 1
        with app.state.session_factory() as session:
            ledger = session.get(BudgetOperation, first_id)
            following_ledger = session.get(BudgetOperation, following_id)
            assert ledger.status == "unknown" and ledger.reserved_usd == "0.40"
            if request_id is not None:
                assert ledger.metadata_json.get("provider_request_id") == request_id
            assert following_ledger.metadata_json.get("provider_request_id") == "synthetic-following"
        return slot_blocked

    # Both transports hold the same body. A missing receipt must not affect
    # whether the read aborts and that worker can execute another operation.
    with_receipt = cancel_during_read("synthetic-cancelled")
    without_receipt = cancel_during_read(None)
    assert with_receipt == without_receipt
    if with_receipt:
        raise AuditBehaviorFailure(
            "visual-image-worker-12",
            "After cancellation stopped heartbeat renewal, the original HTTP body read still occupied the only worker slot",
        )
