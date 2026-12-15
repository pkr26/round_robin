"""Register checks for the visual, image and native subsystem (decision D2).

D2 quarantines this subsystem and then deletes it behind an archive tag. Only
these checks depend on it, so its deletion touches this module alone: each
entry then moves to removed-with-subsystem, or, where the defect class can still
occur in surviving code, its check is rewritten against that code first
(REGISTER.md, "When a subsystem or a flag is removed").
"""

from __future__ import annotations

import base64
from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from audit_register import assert_corrected, finding
from register_support import factory, run_simulated, seed  # noqa: F401
from round_robin.database.models import BudgetOperation, Meeting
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
@pytest.mark.parametrize("trigger", ["deleted_mid_call", "unknown_after_lost_worker"])
def test_a_visual_tombstone_cannot_stop_every_text_meeting(visual_app, monkeypatch, tmp_path, trigger):
    """With paid visual access enabled, the owner deletes a meeting (DELETE /api/meetings/{id}) while its image call is in
    flight, or after a lost image worker left the call unknown; purge leaves a tombstone without a kind or lease. Another
    owner's later text meeting must still run all three proposals and complete, text capacity must be untouched, and the
    tombstone may hold image capacity only until one lease after its call was authorized (fix #5, acceptance 1 and 2)."""
    from test_visual_review_regressions import configure, create, execute, prepare
    from round_robin.database.models import utcnow
    from round_robin.database.visual_models import DesignOperation
    from round_robin.orchestration.budget import aware
    from round_robin.providers import images
    from round_robin.worker import image_tasks

    app, client, meeting, _ = visual_app
    configuration = configure(app, monkeypatch, tmp_path)
    design = create(client, meeting)
    quote = prepare(client, design, "generate")
    accepted = client.post(f"/api/design-sessions/{design['id']}/improvements", json={
        "command_id": str(uuid4()), "expected_revision": design["revision"], "preflight_id": quote["id"], "intent": "Use the frozen brief"})
    assert accepted.status_code == 202, accepted.text
    operation_id = accepted.json()["accepted_operation_ids"][0]

    def delete_meeting():
        deleted = client.request("DELETE", f"/api/meetings/{meeting['id']}", json={"command_id": str(uuid4())})
        assert deleted.status_code == 200, deleted.text

    if trigger == "deleted_mid_call":
        def respond(request):
            delete_meeting()
            return httpx.Response(200, json={"data": [{"b64_json": png()}]})

        adapter = images.HTTPImageProvider("openai", configuration, api_key="synthetic", transport=httpx.MockTransport(respond))
        assert execute(app, operation_id, "openai", adapter) == {"status": "persistence_unconfirmed"}
    else:
        def killed(request):
            raise SystemExit("the image worker dies while its call is in flight")

        adapter = images.HTTPImageProvider("openai", configuration, api_key="synthetic", transport=httpx.MockTransport(killed))
        with pytest.raises(SystemExit):
            execute(app, operation_id, "openai", adapter)
        with monkeypatch.context() as patch:  # the reconciler runs once the 720 s lease has lapsed
            lapsed = utcnow() + timedelta(seconds=image_tasks.IMAGE_LEASE_SECONDS + 60)
            patch.setattr(image_tasks, "utcnow", lambda: lapsed)
            assert image_tasks.reconcile_image_operations(session_factory=app.state.session_factory) >= 1
        delete_meeting()
    with app.state.session_factory() as session:
        tombstone = session.get(DesignOperation, operation_id)
        assert tombstone is not None and "kind" not in tombstone.payload
        assert tombstone.payload["status"] == ("authorized" if trigger == "deleted_mid_call" else "unknown")
        ledger = session.get(BudgetOperation, operation_id)
        assert ledger.status in {"reserved", "unknown"}  # its unknown cost stays in the ledger
        authorized_at = aware(ledger.authorized_at)
        deleted_owner = session.get(Meeting, meeting["id"]).owner_id
        delay = capacity_delay_seconds(session)
        slots = [provider_capacity_available(session, provider, mandatory=mandatory)
                 for provider in ("openai", "anthropic", "google") for mandatory in (False, True)]
    call = "in-flight" if trigger == "deleted_mid_call" else "unknown"
    assert_corrected(delay != float("inf"), f"A deleted design's {call} image leaves an unrepairable tombstone: capacity delay is infinite")
    assert_corrected(delay == 0 and all(slots), f"The visual tombstone still holds text capacity (delay {delay}, slots {slots})")
    text = run_simulated(app.state.session_factory, suffix="text_after_tombstone")
    assert text.run.owner_id != deleted_owner  # another owner's meeting
    proposals =[(step.provider, step.status, step.error_code) for step in text.steps if step.stage == "proposal"]
    assert_corrected(text.run.status == "completed" and len(proposals) == 3 and all(status == "succeeded" for _, status, _ in proposals),
                     f"Every later text meeting fails ({text.run.stop_reason}, proposals {proposals}) because of the visual tombstone")
    # The tombstone holds image capacity until one lease after its call was authorized, and never after.
    generation = SimpleNamespace(id="later_generation", provider="openai", payload={"kind": "generation"})
    held, freed = {}, {}
    for seen, offset in ((held, -1), (freed, 1)):
        with app.state.session_factory() as session, monkeypatch.context() as patch:
            moment = authorized_at + timedelta(seconds=image_tasks.IMAGE_LEASE_SECONDS + offset)
            patch.setattr(image_tasks, "utcnow", lambda moment=moment: moment)
            seen["allowed"] = image_tasks._capacity(session, SimpleNamespace(), generation)
    assert held["allowed"] is False  # within its bound the tombstone still counts, so a new generation waits
    assert_corrected(freed["allowed"] is True, "The visual tombstone blocks every later image generation forever")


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
