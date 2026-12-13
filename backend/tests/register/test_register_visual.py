"""Register checks for the visual, image and native subsystem (decision D2).

D2 quarantines this subsystem and then deletes it behind an archive tag. Only
these checks depend on it, so its deletion touches this module alone: each
entry then moves to removed-with-subsystem, or, where the defect class can still
occur in surviving code, its check is rewritten against that code first
(REGISTER.md, "When a subsystem or a flag is removed").
"""

from __future__ import annotations

import base64
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import httpx

from audit_register import assert_corrected, finding
from register_support import factory, run_simulated, seed  # noqa: F401
from round_robin.database.models import BudgetOperation
from round_robin.orchestration.admission import capacity_delay_seconds, lock_work_run, provider_capacity_available
from round_robin.orchestration.controller import advance_run
from test_visual import visual_app  # noqa: F401  (the visual workspace fixture)


def png() -> str:
    from PIL import Image
    output = BytesIO()
    Image.new("RGB", (1024, 1024), "green").save(output, format="PNG")
    return base64.b64encode(output.getvalue()).decode()


def queue_generation(client, meeting):
    from test_visual_review_regressions import create, prepare
    design = create(client, meeting)
    quote = prepare(client, design, "generate")
    accepted = client.post(f"/api/design-sessions/{design['id']}/improvements", json={
        "command_id": str(uuid4()), "expected_revision": design["revision"], "preflight_id": quote["id"], "intent": "Use the frozen brief"})
    assert accepted.status_code == 202, accepted.text
    return accepted.json()["accepted_operation_ids"][0]


@finding("budget-admission-2")
def test_a_visual_tombstone_cannot_stop_every_text_meeting(visual_app, monkeypatch, tmp_path):
    from test_visual_review_regressions import configure, create, execute, prepare
    from round_robin.providers import images
    from round_robin.database.visual_models import DesignOperation

    app, client, meeting, _ = visual_app
    configuration = configure(app, monkeypatch, tmp_path)
    design = create(client, meeting)
    quote = prepare(client, design, "generate")
    accepted = client.post(f"/api/design-sessions/{design['id']}/improvements", json={
        "command_id": str(uuid4()), "expected_revision": design["revision"], "preflight_id": quote["id"], "intent": "Use the frozen brief"})
    assert accepted.status_code == 202, accepted.text
    operation_id = accepted.json()["accepted_operation_ids"][0]

    def respond(request):
        deleted = client.request("DELETE", f"/api/meetings/{meeting['id']}", json={"command_id": str(uuid4())})
        assert deleted.status_code == 200, deleted.text
        return httpx.Response(200, json={"data": [{"b64_json": png()}]})

    adapter = images.HTTPImageProvider("openai", configuration, api_key="synthetic", transport=httpx.MockTransport(respond))
    execute(app, operation_id, "openai", adapter)
    with app.state.session_factory() as session:
        assert session.get(DesignOperation, operation_id) is not None
        delay = capacity_delay_seconds(session)
    assert_corrected(delay != float("inf"), "A deleted design's in-flight image leaves an unrepairable tombstone: capacity delay is infinite")
    text = run_simulated(app.state.session_factory, suffix="text_after_tombstone")
    assert_corrected(text.run.status == "completed", f"Every later text meeting fails ({text.run.stop_reason}) because of the visual tombstone")


@finding("visual-core-4")
def test_an_in_flight_image_call_does_not_fail_concurrent_text_meetings(visual_app, monkeypatch, tmp_path):
    from test_visual_review_regressions import configure, execute
    from round_robin.orchestration.admission import capacity_delay_seconds
    from round_robin.providers import images

    app, client, meeting, _ = visual_app
    configuration = configure(app, monkeypatch, tmp_path)
    operation_id = queue_generation(client, meeting)
    seen = {}

    def respond(request):
        with app.state.session_factory() as session:
            seen["delay"] = capacity_delay_seconds(session)
        text = run_simulated(app.state.session_factory, suffix="vc4_text")
        seen["text"] = (text.run.status, text.run.stop_reason)
        return httpx.Response(200, json={"data": [{"b64_json": png()}]})

    adapter = images.HTTPImageProvider("openai", configuration, api_key="synthetic", transport=httpx.MockTransport(respond))
    execute(app, operation_id, "openai", adapter)
    assert "text" in seen
    assert_corrected(seen["delay"] == 0, f"One owner's in-flight image call adds a {seen['delay']:.0f} s lease to every text meeting's cutoff")
    assert_corrected(seen["text"][0] == "completed", f"A concurrent text meeting fails because of the image call: {seen['text']}")


@finding("visual-image-worker-2")
def test_a_successful_image_call_settles_its_cost(visual_app, monkeypatch, tmp_path):
    from test_visual_review_regressions import configure, execute
    from round_robin.providers import images

    app, client, meeting, _ = visual_app
    configuration = configure(app, monkeypatch, tmp_path)
    operation_id = queue_generation(client, meeting)
    adapter = images.HTTPImageProvider("openai", configuration, api_key="synthetic", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, headers={"x-request-id": "req_image_1"}, json={
            "data": [{"b64_json": png()}], "usage": {"input_tokens": 50, "output_tokens": 4160, "total_tokens": 4210}})))
    execute(app, operation_id, "openai", adapter)
    with app.state.session_factory() as session:
        ledger = session.get(BudgetOperation, operation_id)
    assert ledger is not None
    assert_corrected(ledger.status != "unknown", f"A successful, usage-reporting image call is booked as permanent unknown exposure ({ledger.reserved_usd} reserved)")


@finding("SESSION-RUNTIME-01")
def test_optional_image_work_respects_mandatory_text_finishing_priority(factory):
    from round_robin.worker.image_tasks import _capacity

    run_id = seed(factory, suffix="rt1")
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        advance_run(session, run)
        run.stage = "synthesis"
        text_allowed = provider_capacity_available(session, "openai")
        image_allowed = _capacity(session, SimpleNamespace(), SimpleNamespace(id="optional_generation", provider="openai", payload={"kind": "generation"}))
    assert text_allowed is False
    assert_corrected(image_allowed is False, "Optional image generation acquires shared capacity that optional text work is denied while a text run finishes")
