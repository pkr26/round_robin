"""Text capacity is text work only, every capacity hold is bounded, and no estimate skips optional work.

Fix #5 (budget-admission-2, with visual-core-4's coupling; docs/adr/0005). Text admission once read every visual design
operation: a deleted design's purge tombstone made capacity_delay_seconds infinite and every later text meeting, for
every owner, skipped its proposals; an image call in flight did the same for its 720-second lease. These tests hold the
corrected rules as properties over every state the visual tables can hold, with the visual flag on and off
(acceptance 3), over every capacity estimate the cutoff can see (the half of fix #5 that survives D2), and over every way
a purge tombstone is left behind, through the shipped API, worker and reconciler (acceptance 1 and 2, the audit's
scenario E). Only the image worker's own capacity check still reads visual work, and it holds a tombstone for one lease
after its call's authorization and never longer.
"""
from datetime import timedelta
from itertools import product
import json
import math
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select, text

from backend.tests.test_image_provider import synthetic_image_configuration
from backend.tests.test_image_worker import seed_image
from backend.tests.test_orchestration import drain, seed
from backend.tests.test_orchestration import factory as factory  # noqa: PLC0414
from backend.tests.test_visual import upload_original, visual_app  # noqa: F401  (the visual workspace fixture)
from backend.tests.test_visual_review_regressions import configure, create, execute, prepare
from round_robin.database.models import BudgetOperation, Meeting, Owner, Run, Step, utcnow
from round_robin.database.visual_models import DesignOperation, DesignSession
from round_robin.fixtures import sample_brief
from round_robin.orchestration import admission, controller
from round_robin.orchestration.budget import aware
from round_robin.orchestration.protocol import optional_cutoff_reached
from round_robin.providers import images
from round_robin.worker import image_tasks
from round_robin.worker.image_tasks import IMAGE_LEASE_SECONDS, reconcile_image_operations

PROVIDERS = ("openai", "anthropic", "google")
UNTOUCHED = (0.0, {(provider, mandatory): True for provider in PROVIDERS for mandatory in (False, True)})


def text_capacity(session):
    return admission.capacity_delay_seconds(session), {(provider, mandatory): admission.provider_capacity_available(session, provider, mandatory=mandatory)
                                                       for provider in PROVIDERS for mandatory in (False, True)}


def meeting_outcome(factory, suffix):
    """Run an ordinary simulated text meeting of owner_test to its end: (status, stop reason, proposal outcomes)."""
    run_id = seed(factory, suffix=suffix)
    drain(factory)
    with factory() as session:
        run = session.get(Run, run_id)
        proposals = sorted((step.provider, step.status, step.error_code) for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal")))
        return run.status, run.stop_reason, proposals


COMPLETED = ("completed", "protocol_complete", [(provider, "succeeded", None) for provider in sorted(PROVIDERS)])


def visual_payloads(now):
    """Every payload shape the design_operations table can hold: each status, kind and lease, and non-mappings."""
    leases = [None, (now - timedelta(seconds=1)).isoformat(), (now + timedelta(seconds=IMAGE_LEASE_SECONDS)).isoformat(), "invalid", 7]
    statuses = [None, "queued", "authorized", "unknown", "claimed", "running", "completed", "failed", "fenced", "blocked",
                "reserved", "released", "settled", "refused", "unrecognized"]
    kinds = [None, "generation", "edit", "vision", "review_supplement", "asset_reservation"]
    for status, kind, lease in product(statuses, kinds, leases):
        payload = {} if status is None else {"status": status}
        if kind is not None:
            payload["kind"] = kind
        if lease is not None:
            payload["lease_expires_at"] = lease
        yield payload
    yield from (None, [], "a string", 7, {"status": 7}, {"status": "authorized", "lease_expires_at": []})


@pytest.mark.parametrize("visual_flag", ["off", "on"])
def test_no_design_operation_state_reaches_text_admission(factory, monkeypatch, visual_flag):
    """Acceptance (3), as a property: design operations of every saved shape, in sessions of every status, for the
    meeting's own owner and another, with every provider and some saved JSON that cannot even be decoded, change
    nothing in text admission, and an ordinary meeting runs all three proposals and completes."""
    if visual_flag == "on":
        monkeypatch.setenv("ROUND_ROBIN_VISUAL_ENABLED", "1")
    else:
        monkeypatch.delenv("ROUND_ROBIN_VISUAL_ENABLED", raising=False)
    now = utcnow()
    with factory.begin() as session:
        for owner in ("owner_test", "owner_visual"):
            if session.get(Owner, owner) is None:
                session.add(Owner(id=owner))
        session.flush()
        sessions = []
        for owner, status in product(("owner_test", "owner_visual"), ("active", "deleted", "quarantined", "expired")):
            meeting_id = f"meeting_visual_{owner}_{status}"
            session.add(Meeting(id=meeting_id, owner_id=owner, title="", deleted_at=now if status == "deleted" else None))
            session.flush()
            sessions.append(DesignSession(id=f"design_{owner}_{status}", meeting_id=meeting_id, owner_id=owner, mode="improve", status=status, frozen_brief={}))
        session.add_all(sessions)
        session.flush()
        rows = 0
        for index, (payload, provider) in enumerate(product(list(visual_payloads(now)), (*PROVIDERS, "not_a_provider"))):
            session.add(DesignOperation(id=f"visual_operation_{index}", session_id=sessions[index % len(sessions)].id, provider=provider, payload=payload))
            rows += 1
        session.flush()
        for index in range(2):  # SQLite keeps whatever bytes it was given: these cannot be decoded at all
            session.execute(text("UPDATE design_operations SET payload = :raw WHERE id = :id"), {"raw": "{not json", "id": f"visual_operation_{index}"})
    assert rows > 1800
    with factory() as session:
        assert text_capacity(session) == UNTOUCHED
    assert meeting_outcome(factory, f"text_{visual_flag}") == COMPLETED


def test_a_text_meeting_reads_no_visual_table(factory, tmp_path, monkeypatch):
    """The rule at the database: from its queued run to its report, a text meeting sends no statement that names a
    visual table, with the visual flag on and a deleted design's tombstone present. At the item's base the kit's
    visual-core-4 probe (test_v4_inflight_coupling.py, V3) counted 10 such statements in one meeting."""
    from sqlalchemy import event
    from round_robin.visual.service import purge_designs
    monkeypatch.setenv("ROUND_ROBIN_VISUAL_ENABLED", "1")
    seed_image(factory, synthetic_image_configuration())
    with factory.begin() as session:
        operation = session.get(DesignOperation, "image_operation_one")
        operation.payload = {**operation.payload, "status": "authorized", "lease_expires_at": (utcnow() + timedelta(seconds=IMAGE_LEASE_SECONDS)).isoformat()}
    with factory.begin() as session:
        purge_designs(session, "meeting_image", tmp_path / "artifacts")
    statements = []
    engine = factory.kw["bind"]
    listener = lambda connection, cursor, statement, *rest: statements.append(statement)  # noqa: E731
    event.listen(engine, "before_cursor_execute", listener)
    try:
        outcome = meeting_outcome(factory, "watched")
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    assert outcome == COMPLETED and len(statements) > 100
    assert [statement for statement in statements if "design_" in statement] == []


@pytest.mark.parametrize("estimate", [math.inf, math.nan, -math.inf, -1.0, -1e9, 0.0])
def test_no_capacity_estimate_that_cannot_be_trusted_skips_optional_work(estimate):
    """The half of fix #5 that survives D2: an infinite, undefined or negative estimate cuts optional work exactly as
    no delay does, for every remaining time and finishing reserve, while a real delay still moves the cutoff."""
    for remaining, reserved in product([0, 100, 214, 215, 216, 300, 365, 366, 600, 1e6], [190, 250, 400]):
        assert optional_cutoff_reached(remaining_seconds=remaining, reserved_finish_seconds=reserved, capacity_delay_seconds=estimate) \
            == optional_cutoff_reached(remaining_seconds=remaining, reserved_finish_seconds=reserved, capacity_delay_seconds=0)
    assert optional_cutoff_reached(remaining_seconds=300, capacity_delay_seconds=150) is True
    assert optional_cutoff_reached(remaining_seconds=300, capacity_delay_seconds=0) is False


@pytest.mark.parametrize("estimate", [math.inf, math.nan, -math.inf])
def test_a_meeting_whose_capacity_estimate_cannot_be_trusted_still_runs_its_proposals(factory, monkeypatch, estimate):
    """Before fix #5 an infinite estimate skipped every proposal (mandatory_finish_cutoff), so every meeting failed."""
    monkeypatch.setattr(controller, "capacity_delay_seconds", lambda session, run_id=None: estimate)
    assert meeting_outcome(factory, "untrusted_estimate") == COMPLETED


def test_a_real_capacity_delay_still_cuts_optional_work(factory, monkeypatch):
    """The control: the guard ignores only estimates that cannot be trusted. A finite delay that leaves no time for the
    finish still skips an unsent proposal, as the cutoff requires, but since fix #13 (orchestration-control-2;
    docs/adr/0009) never below quorum: the first two proposals are sent, and only the third, unsent, is skipped."""
    monkeypatch.setattr(controller, "capacity_delay_seconds", lambda session, run_id=None: 10_000.0)
    status, reason, proposals = meeting_outcome(factory, "real_delay")
    assert (status, reason) == ("completed_with_limitations", "protocol_complete")
    assert [outcome for _, *outcome in proposals].count(["succeeded", None]) == 2
    assert [outcome for _, *outcome in proposals].count(["skipped", "mandatory_finish_cutoff"]) == 1


def image_capacity_at(session, monkeypatch, moment, *, kind="generation", provider="openai"):
    with monkeypatch.context() as patch:
        patch.setattr(image_tasks, "utcnow", lambda: moment)
        return image_tasks._capacity(session, SimpleNamespace(), SimpleNamespace(id="another_design_call", provider=provider, payload={"kind": kind}))


@pytest.mark.parametrize("status", ["authorized", "unknown"])
@pytest.mark.parametrize("source", ["ledger", "no_ledger", "foreign_ledger"])
def test_a_purge_tombstone_holds_image_capacity_for_one_lease_after_its_authorization(factory, tmp_path, monkeypatch, status, source):
    """The bound for every way the authorization time can be found: the ledger row the authorization wrote, or, when it
    is missing or belongs elsewhere, the operation's own creation. Its money stays in the ledger untouched."""
    from round_robin.visual.service import purge_designs
    seed(factory)
    seed_image(factory, synthetic_image_configuration())
    authorized = utcnow() - timedelta(seconds=100)
    with factory.begin() as session:
        operation = session.get(DesignOperation, "image_operation_one")
        operation.payload = {**operation.payload, "status": status, "authorized_at": authorized.isoformat(),
                             "lease_expires_at": (authorized + timedelta(seconds=IMAGE_LEASE_SECONDS)).isoformat()}
        if source != "no_ledger":
            session.add(BudgetOperation(id="image_operation_one", run_id="design_image" if source == "ledger" else "design_elsewhere", owner_id="owner_image",
                                        kind="visual_generation", status="reserved" if status == "authorized" else "unknown", reserved_usd="0.40",
                                        authorized_at=authorized, metadata_json={"model_call": True}))
    with factory.begin() as session:
        purge_designs(session, "meeting_image", tmp_path)
    with factory() as session:
        created = aware(session.get(DesignOperation, "image_operation_one").created_at)
        bound = (aware(authorized) if source == "ledger" else created) + timedelta(seconds=IMAGE_LEASE_SECONDS)
        for moment, allowed in ((bound - timedelta(seconds=1), False), (bound + timedelta(seconds=1), True), (bound + timedelta(days=30), True)):
            assert image_capacity_at(session, monkeypatch, moment) is allowed, moment
            with monkeypatch.context() as patch:
                patch.setattr(admission, "utcnow", lambda moment=moment: moment)
                assert text_capacity(session) == UNTOUCHED
        ledger = session.get(BudgetOperation, "image_operation_one")
        if ledger is not None:
            assert (ledger.status, ledger.reserved_usd) == ("reserved" if status == "authorized" else "unknown", "0.40")


@pytest.mark.parametrize("damage", ["end_of_time", "unparseable"])
def test_a_tombstone_whose_authorization_time_cannot_be_bounded_fails_only_image_work_closed(factory, tmp_path, monkeypatch, damage):
    """A ledger time that cannot be read, or that no bound can follow, cannot prove the call over: new image work fails
    closed, as for any visual record the image worker cannot read, and text admission is untouched."""
    from datetime import datetime, timezone
    from round_robin.visual.iterations import VisualLimit
    from round_robin.visual.service import purge_designs
    seed(factory)
    seed_image(factory, synthetic_image_configuration())
    with factory.begin() as session:
        operation = session.get(DesignOperation, "image_operation_one")
        operation.payload = {**operation.payload, "status": "authorized"}
        session.add(BudgetOperation(id="image_operation_one", run_id="design_image", owner_id="owner_image", kind="visual_generation", status="reserved",
                                    reserved_usd="0.40", authorized_at=datetime(9999, 12, 31, 23, 59, tzinfo=timezone.utc), metadata_json={"model_call": True}))
    with factory.begin() as session:
        purge_designs(session, "meeting_image", tmp_path)
        if damage == "unparseable":
            session.execute(text("UPDATE budget_operations SET authorized_at = 'not a time' WHERE id = 'image_operation_one'"))
    with factory() as session:
        with pytest.raises(VisualLimit):
            image_capacity_at(session, monkeypatch, utcnow())
    with factory() as session:
        assert text_capacity(session) == UNTOUCHED
    assert meeting_outcome(factory, "unbounded_tombstone") == COMPLETED


def test_three_tombstones_across_every_provider_leave_text_capacity_untouched(visual_app, monkeypatch, tmp_path):
    """The audit's scenario E through the shipped API, worker and reconciler: a lost-worker generation reconciled to
    unknown, then a review-only meeting deleted while both its critiques are in flight. Before fix #5 these three
    tombstones took every text slot, so a new meeting's intake waited for capacity until its deadline; and the delay was
    infinite. Now another owner's meetings complete, with the visual flag on and off, and new image work waits only
    until the last tombstone's bound."""
    app, client, meeting, _ = visual_app
    configuration = configure(app, monkeypatch, tmp_path)
    factory = app.state.session_factory
    design = create(client, meeting)
    quote = prepare(client, design, "generate")
    accepted = client.post(f"/api/design-sessions/{design['id']}/improvements", json={
        "command_id": str(uuid4()), "expected_revision": design["revision"], "preflight_id": quote["id"], "intent": "Use the frozen brief"})
    assert accepted.status_code == 202, accepted.text
    generation = accepted.json()["accepted_operation_ids"][0]

    def killed(request):
        raise SystemExit("the image worker dies while its call is in flight")

    with pytest.raises(SystemExit):
        execute(app, generation, "openai", images.HTTPImageProvider("openai", configuration, api_key="synthetic", transport=httpx.MockTransport(killed)))
    with monkeypatch.context() as patch:
        lapsed = utcnow() + timedelta(seconds=IMAGE_LEASE_SECONDS + 60)
        patch.setattr(image_tasks, "utcnow", lambda: lapsed)
        assert reconcile_image_operations(session_factory=factory) >= 1
    second = client.post("/api/meetings", json={"command_id": str(uuid4()), "brief": sample_brief().model_dump(mode="json")}).json()
    review = upload_original(client, create(client, second, maximum="0.20", mode="review_only"))
    review_quote = prepare(client, review, "review")
    assert review_quote["blockers"] == [], review_quote["blockers"]
    started = client.post(f"/api/design-sessions/{review['id']}/reviews", json={"command_id": str(uuid4()), "expected_revision": review["revision"], "preflight_id": review_quote["id"]})
    assert started.status_code == 202, started.text
    with factory() as session:
        critiques = {row.provider: row.id for row in session.scalars(select(DesignOperation).where(DesignOperation.session_id == review["id"])) if row.payload.get("kind") == "vision"}
    assert sorted(critiques) == ["anthropic", "google"]
    answer = json.dumps({"findings": [], "limitations": []})
    results = {}

    def delete(meeting_id):
        response = client.request("DELETE", f"/api/meetings/{meeting_id}", json={"command_id": str(uuid4())})
        assert response.status_code == 200, response.text

    def google_respond(request):
        delete(second["id"])
        return httpx.Response(200, json={"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": answer}]}}]})

    def anthropic_respond(request):
        results["google"] = execute(app, critiques["google"], "google", images.HTTPImageProvider("google", configuration, api_key="synthetic", transport=httpx.MockTransport(google_respond)))
        return httpx.Response(200, json={"stop_reason": "end_turn", "content": [{"type": "text", "text": answer}]})

    results["anthropic"] = execute(app, critiques["anthropic"], "anthropic", images.HTTPImageProvider("anthropic", configuration, api_key="synthetic", transport=httpx.MockTransport(anthropic_respond)))
    assert results == {"google": {"status": "persistence_unconfirmed"}, "anthropic": {"status": "persistence_unconfirmed"}}
    delete(meeting["id"])
    with factory() as session:
        tombstones = {row.provider: row.payload["status"] for row in session.scalars(select(DesignOperation)) if row.id in {generation, *critiques.values()}}
        assert tombstones == {"openai": "unknown", "anthropic": "authorized", "google": "authorized"}
        assert not any("kind" in row.payload for row in session.scalars(select(DesignOperation)) if row.id in {generation, *critiques.values()})
        bounds = [aware(session.get(BudgetOperation, identity).authorized_at) + timedelta(seconds=IMAGE_LEASE_SECONDS) for identity in (generation, *critiques.values())]
        assert text_capacity(session) == UNTOUCHED
    assert meeting_outcome(factory, "after_three_tombstones") == COMPLETED
    monkeypatch.delenv("ROUND_ROBIN_VISUAL_ENABLED")
    assert meeting_outcome(factory, "visual_flag_off") == COMPLETED
    with factory() as session:
        assert image_capacity_at(session, monkeypatch, min(bounds) - timedelta(seconds=1), kind="vision") is False
        assert image_capacity_at(session, monkeypatch, max(bounds) + timedelta(seconds=1)) is True
