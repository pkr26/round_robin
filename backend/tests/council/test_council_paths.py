"""Council-Quick's paths that a meeting's outcome alone does not show (rd-7-quick-executor): what finalize skips, releases
and records, what a waiting meeting queues, how admission retries a meeting, the worker's claim, its failures and the
ledger's denials, the routes' error bodies, the setting's parsing and a meeting deleted while it runs; council tables
damaged after framing, at the claim, the deciding advance and the deadline; the mode finalize validates a ledger in;
the stop reason of a run finalized with no pin or no frame; a meeting beside other meetings; and each check that
admission, the worker's claim and its receipt share with legacy runs, for a council run as for a legacy one."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import itertools
import json
import time
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select

from backend.tests.council.documented import pins
from backend.tests.council.meeting_support import (advanced, application, attempts, brief, broken_ledger, council_run_configuration, drain,
                                                   legacy_run_configuration, on_v1, registry, scripts, sealed, seed, start, steps, to_clerk)  # noqa: F401
from round_robin.database.council_models import COUNCIL_MODELS, CouncilDecision
from round_robin.database.models import Attempt, BudgetOperation, Event, Outbox, ReportVersion, Run, Step, utcnow
from round_robin.deliberation import spec as spec_module
from round_robin.orchestration import council, controller
from round_robin.orchestration.budget import BudgetDenied, aware
from round_robin.providers.base import ProviderFailure
from round_robin.reports.read_adapters import UnreadableReport, read_council_report

#: The meetings of this module run council-quick-v1, whose steps they count, but for the deleted ones; the clerk's paths are
#: in test_clerk_contract.py.
pytestmark = pytest.mark.usefixtures("on_v1")


@pytest.fixture
def app(tmp_path):
    made = application(tmp_path)
    yield made
    made.state.session_factory.kw["bind"].dispose()


def events(factory, run_id: str) -> list[tuple[str, dict]]:
    with factory() as session:
        return [(item.event_type, item.payload) for item in session.scalars(select(Event).where(Event.run_id == run_id).order_by(Event.sequence))]


def outbox(factory, run_id: str) -> list[tuple]:
    with factory() as session:
        return sorted((item.kind, item.step_id, item.status) for item in session.scalars(select(Outbox).where(Outbox.run_id == run_id)))


def openings(factory, run_id: str) -> dict:
    return {letter: (step.status, step.error_code) for letter, step in steps(factory, run_id).items()}


def hold(factory, run_id: str) -> str:
    with factory() as session:
        return session.get(BudgetOperation, f"finish_{run_id}").status


# --- finalize -----------------------------------------------------------------------------------------------------------


@pins("finalize-skips")
def test_finalize_skips_each_unsettled_opening_and_clears_its_lease(app):
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    advanced(factory, run_id)
    lease = utcnow() + timedelta(seconds=150)
    with factory.begin() as session:
        by = {step.role_slot_id: step for step in session.scalars(select(Step).where(Step.run_id == run_id))}
        by["A"].status, by["A"].lease_owner, by["A"].lease_expires_at = "authorized", "lease_a", lease
        by["B"].status, by["B"].lease_owner, by["B"].lease_expires_at = "claimed", "lease_b", lease
    with factory.begin() as session:
        council.finalize(session, session.get(Run, run_id), reason="active_deadline_exceeded")
    with factory() as session:
        found = {step.role_slot_id: (step.status, step.error_code, step.lease_owner, step.lease_expires_at)
                 for step in session.scalars(select(Step).where(Step.run_id == run_id))}
    assert found == {letter: ("skipped", "active_deadline_exceeded", None, None) for letter in "ABC"}


@pins("finalize-reason", "finalize-status-voters", "finalize-release", "finalize-decides", "finalize-skips", "adr-finish-release")
def test_finalize_with_no_reason_ends_with_protocol_complete_and_a_status_its_voters_give(app):
    from round_robin.worker.tasks import execute_step
    factory = app.state.session_factory
    outcomes = {}
    for suffix, sent in (("voted", "AB"), ("none", "")):
        run_id = seed(factory, council_run_configuration(), suffix=suffix)
        advanced(factory, run_id)
        adapters = registry(scripts("BBA"))
        for letter in sent:
            execute_step(steps(factory, run_id)[letter].id, session_factory=factory, adapter_registry=adapters)
        with factory.begin() as session:
            council.finalize(session, session.get(Run, run_id))
        with factory() as session:
            run = session.get(Run, run_id)
            decided = session.get(CouncilDecision, (run_id, 1))
            outcomes[suffix] = (run.status, run.stop_reason, decided.status, decided.recommended_option_id)
        outcomes[suffix] += (openings(factory, run_id), hold(factory, run_id))
    skipped = ("skipped", "protocol_complete")
    assert outcomes == {"voted": ("completed_with_limitations", "protocol_complete", "consensus", "O2",
                                  {"A": ("succeeded", None), "B": ("succeeded", None), "C": skipped}, "released"),
                        "none": ("failed", "protocol_complete", "insufficient_openings", None, {"A": skipped, "B": skipped, "C": skipped}, "released")}


@pins("finalize-cancel", "council-handoff", "adr-cancelled", "adr-finish-release", "adr-handoff")
def test_a_cancelled_run_ends_with_the_reason_it_was_given_else_its_own_else_user_cancellation(app):
    factory = app.state.session_factory
    found = {}
    for suffix, reason, saved in (("given", "x_given", "y_saved"), ("saved", None, "y_saved"), ("neither", None, None)):
        run_id = seed(factory, council_run_configuration(), suffix=suffix)
        advanced(factory, run_id)
        with factory.begin() as session:
            run = session.get(Run, run_id)
            run.status, run.stop_reason = "cancel_requested", saved
            council.finalize(session, run, reason=reason)
        with factory() as session:
            run = session.get(Run, run_id)
            found[suffix] = (run.status, run.stop_reason, session.scalar(select(func.count()).select_from(CouncilDecision).where(CouncilDecision.run_id == run_id)),
                             events(factory, run_id)[-1], hold(factory, run_id))
    # finalize_run hands a council run to council.finalize alone: the legacy finalization does not run after it.
    run_id = seed(factory, council_run_configuration(), suffix="handed")
    advanced(factory, run_id)
    with factory.begin() as session:
        run = session.get(Run, run_id)
        run.status = "cancel_requested"
        controller.finalize_run(session, run)
    with factory() as session:
        run = session.get(Run, run_id)
        found["handed"] = (run.status, run.stop_reason, session.scalar(select(func.count()).select_from(ReportVersion).where(ReportVersion.run_id == run_id)),
                           events(factory, run_id)[-1], hold(factory, run_id))
        assert run.configuration == council_run_configuration() | {"input_manifest": [], "reuse_manifest": []}
    assert found.pop("handed") == ("cancelled", "user_cancellation", 0, ("run.cancelled", {"status": "cancelled", "stop_reason": "user_cancellation"}), "released")
    assert found == {"given": ("cancelled", "x_given", 0, ("run.cancelled", {"status": "cancelled", "stop_reason": "x_given"}), "released"),
                     "saved": ("cancelled", "y_saved", 0, ("run.cancelled", {"status": "cancelled", "stop_reason": "y_saved"}), "released"),
                     "neither": ("cancelled", "user_cancellation", 0, ("run.cancelled", {"status": "cancelled", "stop_reason": "user_cancellation"}), "released")}


def broken_hold(session, run) -> None:
    """The run's finish hold with a metadata key no hold holds (orchestration/budget.py checked_finish_hold)."""
    finish = session.get(BudgetOperation, f"finish_{run.id}")
    finish.metadata_json = {**finish.metadata_json, "unexpected": 1}


@pins("finalize-ledger", "finalize-ledger-holds", "adr-finish-ledger")
def test_a_ledger_that_does_not_verify_fences_the_run_records_its_event_and_releases_no_hold(app):
    factory = app.state.session_factory
    found = {}
    for suffix, breaking in (("operation", broken_ledger), ("hold", broken_hold)):
        run_id = seed(factory, council_run_configuration(), suffix=suffix)
        advanced(factory, run_id)
        with factory.begin() as session:
            run = session.get(Run, run_id)
            fence, version = run.execution_fence, run.version
            breaking(session, run)
            session.flush()
            council.finalize(session, run, reason="active_deadline_exceeded")
        with factory() as session:
            run = session.get(Run, run_id)
            found[suffix] = (run.status, run.stop_reason, run.stage, run.execution_fence - fence, run.version - version, openings(factory, run_id),
                             events(factory, run_id)[-1], session.get(BudgetOperation, f"finish_{run_id}").status,
                             session.scalar(select(func.count()).select_from(ReportVersion).where(ReportVersion.run_id == run_id)))
    skipped = ("skipped", "ledger_integrity_failed")
    expected = ("failed", "ledger_integrity_failed", "finished", 1, 1, {"A": skipped, "B": skipped, "C": skipped},
                ("run.accounting_unavailable", {"status": "failed"}), "held", 0)
    assert found == {"operation": expected, "hold": expected}


def flagged(session, run) -> None:
    """A broken ledger (``broken_ledger``), and the run's saved state flagged unreadable."""
    broken_ledger(session, run)
    run.configuration = {**run.configuration, "saved_state_unavailable": True}


@pins("finalize-ledger-holds", "adr-finish-reconciler")
def test_the_reconcilers_next_pass_releases_a_kept_finish_hold_after_a_broken_operation_and_keeps_a_broken_or_flagged_runs_hold(app):
    # Finalize keeps the hold when the ledger does not verify. Here the reconciler's next pass (dispatcher/service.py
    # reconcile_once) releases it after a broken operation, for a council run as for this legacy one, and keeps a hold
    # that does not verify itself (orchestration/budget.py checked_finish_hold) and the hold of a run whose saved state is
    # flagged unreadable.
    from round_robin.dispatcher.service import reconcile_once
    factory = app.state.session_factory
    found = {}
    for state, breaking in (("operation", broken_ledger), ("hold", broken_hold), ("flagged", flagged)):
        for kind, configuration in (("council", council_run_configuration()), ("legacy", legacy_run_configuration())):
            run_id = seed(factory, configuration, suffix=f"{kind}_{state}")
            advanced(factory, run_id)
            with factory.begin() as session:
                run = session.get(Run, run_id)
                breaking(session, run)
                session.flush()
                controller.finalize_run(session, run, reason="active_deadline_exceeded")
            with factory() as session:
                found[(state, kind)] = [session.get(Run, run_id).stop_reason, hold(factory, run_id)]
    reconcile_once(session_factory=factory)
    for state, kind in found:
        found[(state, kind)].append(hold(factory, f"run_{kind}_{state}"))
    assert found == {(state, kind): ["ledger_integrity_failed", "held", "released" if state == "operation" else "held"]
                     for state in ("operation", "hold", "flagged") for kind in ("council", "legacy")}


@pins("finalize-ledger")
def test_finalize_with_a_finish_hold_that_does_not_decode_is_quarantined_and_keeps_the_hold(app):
    # A hold whose saved JSON does not decode (meeting_support.py unreadable_json, on either database) is not refused by
    # checked_finish_hold or validate_run_ledger: loading it raises, and isolate_transition stops only this run
    # (orchestration/controller.py quarantine_run), its hold still held.
    from sqlalchemy import text
    from backend.tests.council.meeting_support import unreadable_json
    from round_robin.orchestration.admission import lock_work_run
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    advanced(factory, run_id)
    value, parameters = unreadable_json(factory)
    with factory.begin() as session:
        session.execute(text(f"UPDATE budget_operations SET metadata_json = {value} WHERE id = :id"), {"id": f"finish_{run_id}", **parameters})
    with factory() as session, session.begin():
        outcome = controller.isolate_transition(session, lock_work_run(session, run_id),
                                                lambda session, run: controller.finalize_run(session, run, reason="active_deadline_exceeded"), where="test")
    with factory() as session:
        run = session.get(Run, run_id)
        status = session.execute(text("SELECT status FROM budget_operations WHERE id = :id"), {"id": f"finish_{run_id}"}).scalar()
        assert (outcome, run.status, run.stop_reason, run.configuration.get("report_publication_blocked"), status) == \
               ("quarantined", "failed", "report_publication_blocked", True, "held")


@pins("finalize-scope", "finalize-skips", "finalize-ledger")
def test_finalize_skips_and_checks_only_its_own_runs_openings_and_ledger(app):
    factory = app.state.session_factory
    x, y = seed(factory, council_run_configuration(), suffix="x"), seed(factory, council_run_configuration(), suffix="y")
    advanced(factory, x)
    # admit_run admits no run while another runs (orchestration/admission.py), so X awaits input while Y is admitted and
    # framed, then runs again.
    with factory.begin() as session:
        session.get(Run, x).status = "awaiting_input"
    advanced(factory, y)
    with factory.begin() as session:
        session.get(Run, x).status = "running"
        broken_ledger(session, session.get(Run, y))
    with factory.begin() as session:
        council.finalize(session, session.get(Run, x), reason="active_deadline_exceeded")
    with factory() as session:
        found = {run_id: (session.get(Run, run_id).status, session.get(Run, run_id).stop_reason,
                          sorted(step.status for step in session.scalars(select(Step).where(Step.run_id == run_id)))) for run_id in (x, y)}
    assert found == {x: ("failed", "active_deadline_exceeded", ["skipped"] * 3), y: ("running", None, ["pending"] * 3)}


@pins("finalize-ledger")
def test_a_broken_operation_fences_the_run_whether_it_is_the_runs_only_operation_or_follows_its_finish_hold(app):
    # Recorded before admission, the broken operation is the run's only one: admit_run's check_eligible refuses the run
    # before any finish hold is reserved, and the denial ends the run through finalize. Recorded after framing, it is
    # written after the finish hold.
    factory = app.state.session_factory
    found = {}
    for suffix in ("alone", "after"):
        run_id = seed(factory, council_run_configuration(), suffix=suffix)
        if suffix == "after":
            advanced(factory, run_id)
        with factory.begin() as session:
            broken_ledger(session, session.get(Run, run_id))
        if suffix == "alone":
            advanced(factory, run_id)
        else:
            with factory.begin() as session:
                council.finalize(session, session.get(Run, run_id), reason="active_deadline_exceeded")
        with factory() as session:
            run = session.get(Run, run_id)
            found[suffix] = (run.status, run.stop_reason, [(item.event_type, item.payload) for item in session.scalars(select(Event).where(Event.run_id == run_id).order_by(Event.sequence))],
                             sorted(item.id for item in session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id))))
    assert found["alone"] == ("failed", "ledger_integrity_failed", [("run.accounting_unavailable", {"status": "failed"})], ["broken_run_alone"])
    assert found["after"][:2] == ("failed", "ledger_integrity_failed") and found["after"][2][-1] == ("run.accounting_unavailable", {"status": "failed"})
    assert found["after"][3] == ["broken_run_after", "finish_run_after"]


@pins("finalize-scope")
def test_finalize_leaves_a_run_whose_meeting_does_not_exist_as_it_is(app):
    factory = app.state.session_factory
    with factory() as session:
        run = Run(id="run_unmet", meeting_id="meeting_missing", owner_id="owner_council", status="running", version=4, configuration=council_run_configuration())
        council.finalize(session, run, reason="active_deadline_exceeded")
        assert (run.status, run.version, run.stop_reason) == ("running", 4, None)


# --- advance: admission, waiting and ended runs -------------------------------------------------------------------------


@pins("wait-action", "advance-steps")
def test_a_waiting_meeting_queues_an_execution_only_for_a_pending_opening_with_no_intention_pending_or_published(app):
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    advanced(factory, run_id)
    by = steps(factory, run_id)
    with factory.begin() as session:
        for item in session.scalars(select(Outbox).where(Outbox.run_id == run_id, Outbox.kind == "execute")):
            item.status = {by["A"].id: "done", by["C"].id: "published"}.get(item.step_id, item.status)
    advanced(factory, run_id)
    with factory() as session:
        found = {letter: sorted((item.kind, item.status) for item in session.scalars(select(Outbox).where(Outbox.step_id == step.id)))
                 for letter, step in by.items()}
    assert found == {"A": [("execute", "done"), ("execute", "pending")], "B": [("execute", "pending")], "C": [("execute", "published")]}


@pins("wait-action", "advance-steps")
def test_a_waiting_meeting_queues_an_execution_again_for_each_lost_intention_whichever_seats_lost_them(app):
    # Each seat's opening is kept (pending, its intention pending for the first such seat and published for the others),
    # lost (pending, its intention done) or claimed (claimed, its intention done), in each of the 27 combinations: one
    # advance queues an execution again for each lost opening and for no other.
    factory = app.state.session_factory
    wrong = []
    for combination in itertools.product(("kept", "lost", "claimed"), repeat=3):
        given = dict(zip("ABC", combination))
        run_id = seed(factory, council_run_configuration(), suffix="_".join(combination))
        advanced(factory, run_id)
        by = steps(factory, run_id)
        letters = {step.id: letter for letter, step in by.items()}
        kept = [letter for letter in "ABC" if given[letter] == "kept"]
        intents = {letter: ("pending" if letter == kept[0] else "published") if given[letter] == "kept" else "done" for letter in "ABC"}
        with factory.begin() as session:
            for item in session.scalars(select(Outbox).where(Outbox.run_id == run_id, Outbox.kind == "execute")):
                item.status = intents[letters[item.step_id]]
            for letter in "ABC":
                if given[letter] == "claimed":
                    session.get(Step, by[letter].id).status = "claimed"
        advanced(factory, run_id)
        with factory() as session:
            found = {letter: sorted(item.status for item in session.scalars(select(Outbox).where(Outbox.step_id == step.id))) for letter, step in by.items()}
        if found != {letter: ["done", "pending"] if given[letter] == "lost" else [intents[letter]] for letter in "ABC"}:
            wrong.append((combination, found))
        # admit_run admits no run while another runs (orchestration/admission.py): this one ends before the next starts.
        with factory.begin() as session:
            council.finalize(session, session.get(Run, run_id), reason="active_deadline_exceeded")
    assert wrong == []


FIXED = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)


@pins("advance-admits", "admission-retry", "admission-retry-kept")
def test_a_meeting_admission_cannot_take_yet_gets_one_advance_five_seconds_later_as_a_legacy_one(app, monkeypatch):
    factory = app.state.session_factory
    advanced(factory, seed(factory, council_run_configuration(), suffix="first"))
    found = {}
    for suffix, configuration in (("council", council_run_configuration()), ("legacy", legacy_run_configuration())):
        run_id = seed(factory, configuration, suffix=suffix)
        with factory.begin() as session:
            for item in session.scalars(select(Outbox).where(Outbox.run_id == run_id, Outbox.kind == "advance")):
                item.status = "published"
        advanced(factory, run_id)
        kept = outbox(factory, run_id)
        with factory.begin() as session:
            for item in session.scalars(select(Outbox).where(Outbox.run_id == run_id, Outbox.kind == "advance")):
                item.status = "done"
        monkeypatch.setattr(council, "utcnow", lambda: FIXED)
        monkeypatch.setattr(controller, "utcnow", lambda: FIXED)
        advanced(factory, run_id)
        monkeypatch.undo()
        with factory() as session:
            due = [aware(item.due_at) for item in session.scalars(select(Outbox).where(Outbox.run_id == run_id, Outbox.kind == "advance", Outbox.status == "pending"))]
            found[suffix] = (session.get(Run, run_id).status, kept, due)
    for suffix in found:
        assert found[suffix] == ("queued", [("advance", None, "published")], [FIXED + timedelta(seconds=5)]), suffix


@pins("advance-ended")
def test_advance_leaves_an_ended_or_waiting_run_as_it_is(app):
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    advanced(factory, run_id)
    for status in ("completed", "failed", "cancelled", "completed_with_limitations", "awaiting_input"):
        # With no advance left in the outbox, an advance that admitted the run would queue one.
        with factory.begin() as session:
            session.get(Run, run_id).status = status
            for item in session.scalars(select(Outbox).where(Outbox.run_id == run_id, Outbox.kind == "advance")):
                item.status = "done"
        before = (outbox(factory, run_id), events(factory, run_id))
        with factory.begin() as session:
            run = session.get(Run, run_id)
            version = run.version
            council.advance(session, run)
            assert (run.status, run.version) == (status, version), status
        assert (outbox(factory, run_id), events(factory, run_id)) == before, status
    # A queued run is not left as it is: its advance admits it.
    queued = seed(factory, council_run_configuration(), suffix="queued")
    with factory.begin() as session:
        session.get(Run, run_id).status = "completed"
    with factory.begin() as session:
        council.advance(session, session.get(Run, queued))
    with factory() as session:
        assert (session.get(Run, queued).status, session.get(Run, queued).stage) == ("running", "opening")


# --- the worker ---------------------------------------------------------------------------------------------------------


@pins("claim-floor", "adr-send-floor")
def test_a_claim_with_less_than_the_sending_floor_left_yields_the_opening_to_a_fresh_task(app):
    from round_robin.worker.app import CLEANUP_SECONDS, MODEL_CALL_SOFT_TIME_LIMIT, PERSISTENCE_SECONDS
    from round_robin.worker.tasks import execute_step, sending_floor
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    advanced(factory, run_id)
    opening = steps(factory, run_id)["A"]
    budget = MODEL_CALL_SOFT_TIME_LIMIT - PERSISTENCE_SECONDS - CLEANUP_SECONDS
    # 30 s left, under the opening's 60 s sending floor and above 1 s.
    assert sending_floor("opening") == 60
    adapters = registry(scripts("BBA"))
    outcome = execute_step(opening.id, session_factory=factory, adapter_registry=adapters, task_started=time.monotonic() - budget + 30)
    assert outcome == {"status": "task_time_wait"}
    with factory() as session:
        step = session.get(Step, opening.id)
        assert (step.status, step.calls, step.infrastructure_claims, step.lease_owner) == ("pending", 0, 1, None)
        assert session.scalars(select(Attempt).where(Attempt.step_id == opening.id)).first() is None
    assert [request for adapter in adapters.values() for request in adapter.requests] == []


@pins("claim-floor", "claim-timeout", "adr-send-task-time", "adr-send-floor")
def test_a_claim_with_exactly_the_sending_floor_left_is_sent_with_that_time(app, monkeypatch):
    from round_robin.worker import tasks
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    advanced(factory, run_id)
    adapters = registry(scripts("BBA"))
    with factory() as session:
        run = session.get(Run, run_id)
        step = session.scalar(select(Step).where(Step.run_id == run_id, Step.role_slot_id == "A"))
        monkeypatch.setattr(tasks.time, "monotonic", lambda: 1_000.0)
        provider, request = tasks.council_claim(session, run, step, adapters, task_deadline=1_060.0)
        assert (provider is adapters["openai"], request.timeout_seconds) == (True, 60.0)
        with pytest.raises(tasks.TaskTimeExhausted):
            tasks.council_claim(session, run, step, adapters, task_deadline=1_059.5)
        assert tasks.council_claim(session, run, step, adapters)[1].timeout_seconds == current_spec_ceiling()
        # With more time left than the stage's ceiling, even only half a second more, the request keeps its own timeout; with
        # half a second less than the ceiling, it is sent with the task's time.
        assert tasks.council_claim(session, run, step, adapters, task_deadline=1_500.0)[1].timeout_seconds == current_spec_ceiling() < 500
        assert [tasks.council_claim(session, run, step, adapters, task_deadline=1_000.0 + current_spec_ceiling() + offset)[1].timeout_seconds
                for offset in (0.5, -0.5)] == [current_spec_ceiling(), current_spec_ceiling() - 0.5]
        # With 200 s of the spec's 300 spent on a stopped clock, the request's own timeout is the 75 s left after the 25 s
        # margin: a task with 100 s left sends it, one with 70 s sends 70, and one with 59.5 s, under the floor, yields.
        run.active_seconds, run.active_started_at = 200, None
        assert [tasks.council_claim(session, run, step, adapters, task_deadline=deadline)[1].timeout_seconds for deadline in (1_100.0, 1_070.0)] == [75, 70.0]
        with pytest.raises(tasks.TaskTimeExhausted):
            tasks.council_claim(session, run, step, adapters, task_deadline=1_059.5)


def current_spec_ceiling() -> float:
    from round_robin.deliberation.spec import current_spec
    return current_spec("quick").stage("opening").ceiling_seconds


@pins("request-timeout", "request-floor", "adr-request-timeout", "adr-send-floor", "adr-skip-infeasible")
def test_openings_claimed_after_the_run_has_spent_active_time_are_sent_with_what_is_left_and_none_under_the_floor(app, monkeypatch):
    # council-quick-v1 gives 300 s of active time and a 240 s ceiling; the receipt keeps a 25 s margin and an opening's
    # floor is 60 s. The run's active clock is held still once its time spent is set (orchestration/budget.py utcnow), so
    # each opening is claimed with exactly that time spent: 215 s leave exactly the floor, and 216 s leave 59 s.
    from round_robin.deliberation.spec import current_spec
    from round_robin.orchestration import budget
    quick = current_spec("quick")
    factory = app.state.session_factory
    found, sent = {}, {}
    for spent in (0, 100, 200, 215, 216):
        run_id = seed(factory, council_run_configuration(), suffix=f"spent{spent}")
        advanced(factory, run_id)
        now = utcnow()
        with factory.begin() as session:
            run = session.get(Run, run_id)
            run.active_seconds, run.active_started_at = spent, now
        monkeypatch.setattr(budget, "utcnow", lambda: now)
        adapters = registry(scripts("BBA"))
        drain(factory, adapters)
        monkeypatch.undo()
        sent[spent] = sorted(request.timeout_seconds for adapter in adapters.values() for request in adapter.requests)
        with factory() as session:
            run = session.get(Run, run_id)
            versions = [(row.content["decision"]["status"], row.content["execution_status"])
                        for row in session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id))]
            found[spent] = (openings(factory, run_id), run.status, run.stop_reason, versions)
    left = {spent: min(quick.stage("opening").ceiling_seconds, quick.active_seconds - spent - 25) for spent in (0, 100, 200, 215)}
    assert left == {0: 240, 100: 175, 200: 75, 215: 60}
    assert sent == {**{spent: [value] * 3 for spent, value in left.items()}, 216: []}
    for spent in left:
        assert found[spent] == ({letter: ("succeeded", None) for letter in "ABC"}, "completed", "protocol_complete", [("majority", "completed")]), spent
    assert found[216] == ({letter: ("skipped", "deadline_infeasible") for letter in "ABC"}, "failed", "insufficient_openings",
                          [("insufficient_openings", "failed")])


@pins("fail-opening", "fail-opening-once", "fail-opening-configuration", "fail-opening-seat", "adr-failed-opening")
def test_a_truncated_opening_fails_its_seat_and_saves_no_rung(app):
    # A legacy step whose answer stops at its output cap is sent again on the truncation ladder's next rung, saved in the
    # run's configuration (worker/tasks.py _settle_failure); a council opening fails with its code and is not sent again.
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    adapters = registry(scripts("BBA"))
    google = adapters["google"]

    def truncated(request):
        google.requests.append(request)
        raise ProviderFailure("truncated", retryable=True, truncation={"reason": "MAX_TOKENS", "output_tokens": 16_000, "reasoning_tokens": 0})

    google.generate = truncated
    drain(factory, adapters)
    by = steps(factory, run_id)
    assert (by["C"].status, by["C"].error_code, by["C"].calls, by["C"].provider) == ("failed", "truncated", 1, "google")
    assert [request.role_slot for request in google.requests] == ["C"]
    with factory() as session:
        run = session.get(Run, run_id)
        decided = session.get(CouncilDecision, (run_id, 1))
        assert "step_dispatch" not in run.configuration and (run.status, run.stop_reason) == ("completed_with_limitations", "openings_incomplete")
        assert (decided.agreement, sorted(decided.computed_from_step_ids)) == ("2-0", sorted((by["A"].id, by["B"].id)))
    assert not [name for name, _ in events(factory, run_id) if name in ("step.retry_scheduled", "role.reassigned")]


@pins("claim-refused")
def test_a_claim_whose_state_cannot_be_read_sends_nothing_and_leaves_the_opening_pending(app):
    # Another opening's saved JSON that does not decode (meeting_support.py unreadable_json, on either database) makes
    # the state's load raise SavedStateUnreadable, which is not a ValueError: the claim is not refused as
    # invalid_frozen_inputs, and the worker answers as it does for a legacy step whose saved state cannot be read.
    from sqlalchemy import text
    from backend.tests.council.meeting_support import unreadable_json
    from round_robin.worker.tasks import execute_step
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    advanced(factory, run_id)
    adapters = registry(scripts("BBA"))
    by = steps(factory, run_id)
    execute_step(by["A"].id, session_factory=factory, adapter_registry=adapters)
    value, parameters = unreadable_json(factory)
    with factory.begin() as session:
        session.execute(text(f"UPDATE steps SET result_json = {value} WHERE id = :id"), {"id": by["A"].id, **parameters})
    outcome = execute_step(by["B"].id, session_factory=factory, adapter_registry=adapters)
    with factory() as session:
        seat = session.execute(text("SELECT status, error_code, calls FROM steps WHERE id = :id"), {"id": by["B"].id}).one()
        assert (outcome, tuple(seat), session.get(Run, run_id).status) == ({"status": "saved_state_unavailable"}, ("pending", None, 0), "running")
    assert [request.role_slot for adapter in adapters.values() for request in adapter.requests] == ["A"]


@pins("decide-publish")
def test_the_advance_after_the_last_opening_decides_and_publishes_the_meeting(app):
    from round_robin.worker.tasks import execute_step
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    advanced(factory, run_id)
    adapters = registry(scripts("BBA"))
    by = steps(factory, run_id)
    for letter in "AB":
        execute_step(by[letter].id, session_factory=factory, adapter_registry=adapters)
    with factory() as session:
        assert (session.get(Run, run_id).status, session.get(Run, run_id).report_version) == ("running", 0)
    execute_step(by["C"].id, session_factory=factory, adapter_registry=adapters)
    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stop_reason, run.report_version) == ("completed", "protocol_complete", 1)
    assert [name for name, _ in events(factory, run_id)][-3:] == ["stage.settled", "decision.recorded", "report.published"]


@pins("fail-opening", "decide-publish")
def test_a_failed_opening_fails_its_step_records_its_event_and_its_worker_advances_the_meeting(app):
    from round_robin.worker.tasks import execute_step
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    advanced(factory, run_id)
    adapters = registry(scripts("BBA"), faults={"C": "refusal"})
    by = steps(factory, run_id)
    for letter in "AB":
        execute_step(by[letter].id, session_factory=factory, adapter_registry=adapters)
    execute_step(by["C"].id, session_factory=factory, adapter_registry=adapters)
    with factory() as session:
        run = session.get(Run, run_id)
        step = session.get(Step, by["C"].id)
        assert (run.status, run.stop_reason) == ("completed_with_limitations", "openings_incomplete")
        assert (step.status, step.error_code, step.provider, step.lease_owner, step.lease_expires_at) == ("failed", "refusal", "google", None, None)
    assert ("step.failed", {"step_id": by["C"].id, "stage": "opening", "provider": "google", "error_code": "refusal"}) in events(factory, run_id)
    assert not [name for name, _ in events(factory, run_id) if name in ("role.reassigned", "step.retry_scheduled")]


@pins("fail-opening", "fail-opening-once", "adr-not-sent-again", "adr-failed-opening")
def test_an_open_circuit_fails_one_seat_unsent_and_the_meeting_decides_from_the_others(app, monkeypatch):
    from round_robin.worker import tasks
    real = tasks.before_attempt

    def circuit(session, run, provider, **keywords):
        if provider == "google":
            # As orchestration/circuits.py before_attempt refuses: proven not sent, with the circuit's wait.
            raise ProviderFailure("circuit_open", may_have_sent=False, cost_usd=None, retry_after=30)
        return real(session, run, provider, **keywords)

    monkeypatch.setattr(tasks, "before_attempt", circuit)
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    adapters = registry(scripts("BBA"))
    drain(factory, adapters)
    seat = steps(factory, run_id)["C"]
    assert (seat.status, seat.error_code, seat.calls, seat.provider) == ("failed", "circuit_open", 0, "google")
    with factory() as session:
        assert "step_dispatch" not in session.get(Run, run_id).configuration
    assert not [name for name, _ in events(factory, run_id) if name in ("step.retry_scheduled", "role.reassigned")]
    assert [attempt.step_id for attempt in attempts(factory, run_id) if attempt.step_id == seat.id] == []
    assert [request.role_slot for adapter in adapters.values() for request in adapter.requests if request.role_slot == "C"] == []
    with factory() as session:
        decided = session.get(CouncilDecision, (run_id, 1))
        assert (decided.status, decided.agreement, session.get(Run, run_id).stop_reason) == ("consensus", "2-0", "openings_incomplete")


@pins("fail-opening-once", "adr-not-sent-again", "adr-send-floor")
def test_an_opening_the_task_time_check_before_sending_stops_fails_its_seat_and_is_not_sent_again(app, monkeypatch):
    # The claim passes its sending floor, and the same check just before sending finds too little time (here a floor
    # that grows between the two reads): the call is proven not sent, and the seat still fails for good (ADR 0029,
    # Known limits).
    from round_robin.worker import tasks
    from round_robin.worker.tasks import execute_step
    real, reads = tasks.sending_floor, []

    def growing(stage):
        reads.append(stage)
        return real(stage) if len(reads) % 2 else 10 ** 9

    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    advanced(factory, run_id)
    adapters = registry(scripts("BBA"))
    monkeypatch.setattr(tasks, "sending_floor", growing)
    outcome = execute_step(steps(factory, run_id)["A"].id, session_factory=factory, adapter_registry=adapters)
    monkeypatch.undo()
    seat = steps(factory, run_id)["A"]
    assert (outcome["status"], seat.status, seat.error_code, seat.calls) == ("persisted", "failed", "task_time_exhausted", 1)
    assert [(attempt.status, attempt.usage_certainty) for attempt in attempts(factory, run_id)] == [("failed", "proven_not_sent")]
    assert [request for adapter in adapters.values() for request in adapter.requests] == [] and reads == ["opening", "opening"]
    # No retry is queued: the one execution intention is framing's.
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(Outbox).where(Outbox.step_id == seat.id, Outbox.kind == "execute")) == 1


@pins("skipped-stages")
def test_a_ledger_denial_in_the_skip_list_skips_one_opening_and_another_denial_ends_the_run(app, monkeypatch):
    from round_robin.worker import tasks
    real = tasks.authorize_operation
    denials = {}

    def authorize(session, run, operation_id, kind, bound, *, step=None, **keywords):
        if step is not None and step.role_slot_id in denials.get(run.id, {}):
            raise BudgetDenied(denials[run.id][step.role_slot_id])
        return real(session, run, operation_id, kind, bound, step=step, **keywords)

    monkeypatch.setattr(tasks, "authorize_operation", authorize)
    factory = app.state.session_factory
    skipped = seed(factory, council_run_configuration(), suffix="skipped")
    denials[skipped] = {"C": "owner_daily_budget_exhausted"}
    ended = seed(factory, council_run_configuration(), suffix="ended")
    denials[ended] = {"C": "unknown_price"}
    drain(factory, registry(scripts("BBA")))
    with factory() as session:
        found = {run_id: (session.get(Run, run_id).status, session.get(Run, run_id).stop_reason, session.get(CouncilDecision, (run_id, 1)).agreement)
                 for run_id in (skipped, ended)}
    assert found == {skipped: ("completed_with_limitations", "openings_incomplete", "2-0"), ended: ("completed_with_limitations", "unknown_price", "2-0")}
    assert openings(factory, skipped)["C"] == ("skipped", "owner_daily_budget_exhausted")
    assert openings(factory, ended)["C"] == ("failed", "unknown_price")
    # A pause neither skips the opening nor ends the run: nothing is authorized, and the run waits.
    from round_robin.worker.tasks import execute_step
    paused = seed(factory, council_run_configuration(), suffix="paused")
    advanced(factory, paused)
    denials[paused] = {"A": "dispatch_paused"}
    outcome = execute_step(steps(factory, paused)["A"].id, session_factory=factory, adapter_registry=registry(scripts("BBA")))
    with factory() as session:
        assert (outcome, session.get(Run, paused).status, attempts(factory, paused)) == ({"status": "dispatch_paused", "code": "dispatch_paused"}, "running", [])


@pins("adr-legacy-limits-calls")
def test_the_legacy_finish_reserve_still_bounds_a_council_runs_calls(app):
    # The finish hold keeps two calls for the legacy synthesis and audit (orchestration/budget.py authorize_operation), so
    # with three requests in all only the first opening is sent; the others are skipped as ADR 0014 lists.
    factory = app.state.session_factory
    configuration = council_run_configuration()
    run_id = seed(factory, {**configuration, "limits": {**configuration["limits"], "max_requests": 3}})
    drain(factory, registry(scripts("BBA")))
    assert openings(factory, run_id) == {"A": ("succeeded", None), "B": ("skipped", "finish_call_reserve"), "C": ("skipped", "finish_call_reserve")}
    with factory() as session:
        assert (session.get(Run, run_id).stop_reason, session.get(CouncilDecision, (run_id, 1)).status) == ("insufficient_openings", "insufficient_openings")


@pins("receipt-record")
def test_an_answer_salvage_keeps_nothing_of_settles_its_attempt_failed_or_unknown_as_its_cost_is_known(app):
    from backend.tests.council.meeting_support import Answers
    from round_robin.providers.base import PROVIDERS, ProviderResult

    class Unknown(Answers):
        def generate(self, request):
            self.requests.append(request)
            return ProviderResult(None, None, {}, True, self.provider, self.model, None, "not an opening")

    factory = app.state.session_factory
    found = {}
    for suffix, kind in (("reported", Answers), ("unknown", Unknown)):
        run_id = seed(factory, council_run_configuration(), suffix=suffix)
        drain(factory, {provider: kind(provider, {letter: "not an opening" for letter in "ABC"}) for provider in PROVIDERS})
        found[suffix] = {(attempt.status, attempt.usage_certainty, attempt.response_json["error_code"], json.dumps(attempt.response_json["salvage"]["rules"]))
                         for attempt in attempts(factory, run_id)}
    rules = json.dumps({"not_json": 1})
    assert found == {"reported": {("failed", "reported", "answer_not_kept", rules)}, "unknown": {("unknown", "unknown", "answer_not_kept", rules)}}


# --- the routes and the readers ------------------------------------------------------------------------------------------


@pins("decision-route", "council-reader", "council-reader-identity", "council-run-view", "report-readiness-unreadable", "current-report-row",
      "doc-adr0012-read")
def test_the_decision_route_reads_the_newest_version_and_the_reader_refuses_one_that_is_not_its_rows(app):
    factory = app.state.session_factory
    # Another kind, and near misses of KIND: another version, a character less or more, another case, a space at either end,
    # and a fullwidth digit, which Unicode normalization (NFKC) would make KIND.
    kinds = ("other", council.KIND[:-1] + "9", council.KIND[:-1], council.KIND + "x", council.KIND.title(), f" {council.KIND}", f"{council.KIND} ",
             council.KIND[:-1] + "\uff11")
    changes = [("id", "report_other"), ("run_id", "run_other"), ("version", 9), ("event_cutoff", 99), *(("kind", kind) for kind in kinds)]
    with TestClient(app) as client:
        run = start(client)
        drain(factory, registry(scripts("BBA")))

        def readiness() -> str | None:
            return client.get(f"/api/runs/{run['id']}").json()["readiness"]

        with factory.begin() as session:
            sealed(session, run["id"], 2)
        newest = client.get(f"/api/runs/{run['id']}/decision").json()
        assert (newest["version"], newest["kind"], readiness()) == (2, council.KIND, "conditional")
        refused = {}
        for version, (field, value) in enumerate(changes, 3):
            with factory.begin() as session:
                row_id = sealed(session, run["id"], version, {field: value}).id
            response = client.get(f"/api/runs/{run['id']}/decision")
            assert response.status_code == 503, (field, value)
            with factory() as session, pytest.raises(UnreadableReport) as unreadable:
                read_council_report(session, session.get(ReportVersion, row_id))
            refused[(field, value)] = (response.json()["error"]["code"], str(unreadable.value), readiness())
            with factory.begin() as session:
                session.delete(session.get(ReportVersion, row_id))
        with factory.begin() as session:
            row_id = sealed(session, run["id"], 3 + len(changes), content=["not", "a", "report"]).id
        listed = client.get(f"/api/runs/{run['id']}/decision")
        with factory() as session, pytest.raises(UnreadableReport) as unreadable:
            read_council_report(session, session.get(ReportVersion, row_id))
        refused["content"] = (listed.json()["error"]["code"], str(unreadable.value), readiness())
    message = "Saved council report identity, version and cutoff must match its immutable record"
    assert listed.status_code == 503 and refused == {key: ("saved_result_unavailable", message, None) for key in (*changes, "content")}


def error(response) -> tuple:
    body = response.json()["error"]
    return response.status_code, body["code"], body["retry_scope"]


@pins("decision-route-current", "route-refusals-404", "route-refusals-503", "council-run-reports", "council-run-view", "adr-report-routes-409",
      "adr-council-routes-503")
def test_the_council_routes_and_the_legacy_report_routes_answer_their_documented_errors(app):
    from round_robin.api import council_views
    from round_robin.database.council_models import CouncilFrame
    factory = app.state.session_factory
    with TestClient(app) as client:
        run = start(client)
        pending = client.get(f"/api/runs/{run['id']}/decision")
        assert error(pending) == (404, "report_pending", "read") and pending.json()["error"]["message"] == "A saved report is not available yet"
        # Before it has a report version, a council run's view has no readiness.
        view = client.get(f"/api/runs/{run['id']}")
        assert (view.status_code, view.json()["readiness"], view.json()["report_version"]) == (200, None, 0)
        legacy = start(client, council=False)
        for route in ("decision", "board"):
            assert error(client.get(f"/api/runs/{legacy['id']}/{route}")) == (404, "not_a_council_meeting", "read")
            assert error(client.get(f"/api/runs/run_missing/{route}")) == (404, "not_found", "none")
        drain(factory, registry(scripts("BBA")))
        for path in (f"/api/runs/{run['id']}/reports/1", f"/api/runs/{run['id']}/report"):
            assert error(client.get(path)) == (409, "council_report", "read"), path
        with factory.begin() as session:
            session.get(CouncilFrame, run["id"]).question = "Another question."
        assert error(client.get(f"/api/runs/{run['id']}/board")) == (503, "saved_result_unavailable", "read")
        with factory() as session, pytest.raises(UnreadableReport):
            council_views.board(run["id"], owner="owner_local", session=session)


# --- the setting, the preflight and a deleted meeting --------------------------------------------------------------------


@pins("adr-preflight-setting", "doc-operations-setting")
def test_only_an_explicit_one_turns_the_council_setting_on(monkeypatch):
    from round_robin.configuration import Settings
    found = {}
    for value in ("1", "0", "", "true", "yes", " 1", "1 ", "01", "on"):
        monkeypatch.setenv("ROUND_ROBIN_COUNCIL", value)
        found[value] = Settings().council
    monkeypatch.delenv("ROUND_ROBIN_COUNCIL")
    found[None] = Settings().council
    assert found == {"1": True, "0": False, "": False, "true": False, "yes": False, " 1": False, "1 ": False, "01": False, "on": False, None: False}


@pins("input-error-brief", "input-error")
def test_a_brief_whose_evidence_pack_cannot_be_built_is_blocked_and_its_error_is_cut_at_300_characters(app, monkeypatch):
    from types import SimpleNamespace
    from round_robin.api.preflight import council_input_error
    configuration = council_run_configuration()
    payload = brief()
    template = payload["options"][0]
    # Five options of 30 quote lines from 30 sources each: 150 quote-lines items and the owner's facts, past the pack's 150.
    extra = [{**template, "id": f"option_extra_{index}", "label": f"Option extra {index}"} for index in range(2)]
    payload["options"] = [{**option, "cost_components": [{**template["cost_components"][0], "id": f"cost_{index}_{line}", "source_ref": f"source_{index}_{line}"}
                                                         for line in range(30)]}
                          for index, option in enumerate([*payload["options"], *extra])]
    blocked = council_input_error(SimpleNamespace(payload=payload, parent_run_id=None), [], configuration)
    assert blocked == ("council_brief_unsupported", "The brief cannot be framed for a council meeting: An evidence pack holds at most 150 E items")

    def failing(brief_value):
        raise ValueError("x" * 400)

    monkeypatch.setattr("round_robin.domain.frame.frame_from_brief", failing)
    long = council_input_error(SimpleNamespace(payload=brief(), parent_run_id=None), [], configuration)
    assert long == ("council_brief_unsupported", "The brief cannot be framed for a council meeting: " + "x" * 300)


@pins("input-error-seats", "seat-plans-model", "adr-model-length")
def test_a_council_preflight_and_start_block_a_model_name_longer_than_a_seat_holds(tmp_path):
    from backend.tests.council.meeting_support import command, create, fund, operator_configuration, preflight
    from round_robin.app import create_app
    from round_robin.configuration import Settings
    message = "A council seat takes a model name of 1 to 120 characters; configure one for each provider or start a standard meeting."
    found = {}
    # The operator file takes model names of up to 128 characters (schemas/provider_configuration.py), and a seat 120.
    for length in (120, 121, 128):
        path = tmp_path / f"providers-{length}.json"
        path.write_text(json.dumps(operator_configuration({"openai": "o" * length})), encoding="utf-8")
        settings = replace(Settings(), artifact_directory=tmp_path / f"artifacts-{length}", council=True, provider_config_file=path, paid_access_enabled=True)
        made = create_app(f"sqlite:///{tmp_path / f'live-{length}.db'}", settings=settings, initialize=True)
        try:
            with TestClient(made) as client:
                meeting = create(client)
                fund(made.state.session_factory, "owner_local")
                quote = preflight(client, meeting, mode="live")
                assert quote.status_code == 200, quote.text
                started = client.post(f"/api/meetings/{meeting['id']}/runs", json=command(preflight_id=quote.json()["id"], expected_draft_revision=meeting["draft_revision"]))
                found[length] = (quote.json()["blockers"], started.status_code, started.json().get("error", {}).get("code"))
        finally:
            made.state.session_factory.kw["bind"].dispose()
    assert found == {120: ([], 202, None), 121: ([message], 409, "council_seat_unsupported"), 128: ([message], 409, "council_seat_unsupported")}
    # The seat check comes after the spec's and before the draft's inputs and parent (api/preflight.py council_input_error).
    from types import SimpleNamespace
    from round_robin.api.preflight import council_input_error
    long = {**council_run_configuration(), "models": {**council_run_configuration()["models"], "openai": "o" * 121}}
    assert council_input_error(SimpleNamespace(payload={**brief(), "selected_attachment_ids": ["upload_x"]}, parent_run_id="run_parent"), [], long) == \
        ("council_seat_unsupported", message)
    assert council_input_error(SimpleNamespace(payload=brief(), parent_run_id=None), [], {**long, "spec_hash": "0" * 64})[0] == "protocol_spec_unsupported"


@pins("advance-denial", "finalize-unpinned", "finalize-decides", "doc-operations-protocol-refused", "doc-operations-protocol-ends", "doc-adr0013")
def test_a_council_meeting_whose_protocol_version_the_running_code_lacks_is_refused_and_ends_as_finalize_ends_it(app):
    # docs/OPERATIONS.md and ADR 0013, as ADR 0029 amends them: a council meeting pins the discussion-protocol version too,
    # and admission refuses it when the running code lacks that version; it then ends as council.finalize ends it.
    from round_robin.worker.tasks import execute_step
    factory = app.state.session_factory
    found = {}
    for suffix, framed in (("unframed", False), ("framed", True)):
        run_id = seed(factory, council_run_configuration(), suffix=suffix)
        if framed:
            advanced(factory, run_id)
            execute_step(steps(factory, run_id)["A"].id, session_factory=factory, adapter_registry=registry(scripts("BBA")))
        with factory.begin() as session:
            run = session.get(Run, run_id)
            run.configuration = {**run.configuration, "discussion_policy": {**run.configuration["discussion_policy"], "version": "bounded-independent-review-v99"}}
        advanced(factory, run_id)
        with factory() as session:
            run = session.get(Run, run_id)
            decided = session.get(CouncilDecision, (run_id, 1))
            found[suffix] = (run.status, run.stop_reason, run.report_version, decided.status if decided else None, openings(factory, run_id))
    skipped = ("skipped", "discussion_policy_incompatible")
    assert found == {"unframed": ("failed", "discussion_policy_incompatible", 0, None, {}),
                     "framed": ("completed_with_limitations", "discussion_policy_incompatible", 1, "insufficient_openings",
                                {"A": ("succeeded", None), "B": skipped, "C": skipped})}


@pins("doc-adr0012-ledger", "doc-adr0013", "doc-operations-protocol-runs")
def test_a_council_run_keeps_no_discussion_ledger_and_admission_checks_none_for_it(app, monkeypatch):
    # The legacy discussion ledger is a run's saved discussion issues and its discussion.obligation_recorded events, which
    # admission checks (orchestration/configuration.py verify_saved_discussion) for a legacy run at each eligibility check.
    from round_robin.orchestration import configuration as frozen
    from round_robin.research.discussion import saved_discussion_issues
    checked, real = [], frozen.verify_saved_discussion

    def counting(session, run):
        checked.append(run.id)
        return real(session, run)

    monkeypatch.setattr(frozen, "verify_saved_discussion", counting)
    factory = app.state.session_factory
    found = {}
    for kind, configuration in (("council", council_run_configuration()), ("legacy", legacy_run_configuration())):
        run_id = seed(factory, configuration, suffix=kind)
        drain(factory, registry(scripts("BBA")))
        with factory() as session:
            run = session.get(Run, run_id)
            recorded = session.scalar(select(func.count()).select_from(Event).where(Event.run_id == run_id, Event.event_type == "discussion.obligation_recorded"))
            found[kind] = (run.status, recorded, saved_discussion_issues(run), run_id in checked)
    assert found["council"] == ("completed", 0, {}, False) and found["legacy"][3] is True


def test_a_council_preflight_carries_no_legacy_intake_warnings(app):
    from backend.tests.council.meeting_support import create, preflight
    payload = brief()
    candidate = next(option for option in payload["options"] if option["role"] == "candidate")
    payload["options"] = [candidate]
    with TestClient(app) as client:
        meeting = create(client, payload)
        legacy = preflight(client, meeting, council=False).json()
        quote = preflight(client, meeting).json()
    assert legacy["warnings"] == ["An intake confirmation will be required before proposals; missing facts remain unknown.",
                                  "No status-quo option was supplied; intake must consider keeping or deferring the current approach."]
    assert (quote["protocol"], quote["warnings"], quote["blockers"]) == ("council-v1", [], [])
    # Two candidates and a status quo, but no horizon: the legacy preflight warns of the intake confirmation alone; with a
    # horizon too (the sample brief) it warns of nothing.
    with TestClient(app) as client:
        meeting = create(client, brief(horizon_months=None))
        legacy = preflight(client, meeting, council=False).json()
        quote = preflight(client, meeting).json()
        sample = preflight(client, create(client), council=False).json()
    assert (legacy["warnings"], quote["warnings"]) == (["An intake confirmation will be required before proposals; missing facts remain unknown."], [])
    assert sample["warnings"] == []
    # The legacy preflight's status-quo warning, with the status quo listed first, last and not at all.
    status_quo = [option for option in brief()["options"] if option["role"] == "status_quo"]
    others = [option for option in brief()["options"] if option["role"] != "status_quo"]
    found = {}
    with TestClient(app) as client:
        for where, options in (("first", status_quo + others), ("last", others + status_quo), ("none", others)):
            legacy = preflight(client, create(client, brief(options=options)), council=False).json()
            found[where] = [warning for warning in legacy["warnings"] if "status-quo" in warning]
    assert found == {"first": [], "last": [], "none": ["No status-quo option was supplied; intake must consider keeping or deferring the current approach."]}


@pytest.mark.parametrize("when", ["an opening's call is out", "the clerk's call is out", "the clerk's step waits"])
def test_a_meeting_deleted_while_it_runs_purges_its_council_rows_and_sends_and_records_nothing_more(app, monkeypatch, when):
    from round_robin.worker.tasks import execute_step
    factory = app.state.session_factory
    monkeypatch.setattr(spec_module, "CURRENT_SPECS", {"quick": "council-quick-v2"})
    with TestClient(app) as client:
        run = start(client)
        adapters = registry(scripts("BBA"))

        def delete() -> None:
            deleted = client.request("DELETE", f"/api/meetings/{run['meeting_id']}", json={"command_id": str(uuid4())})
            assert deleted.status_code == 200, deleted.text

        class Deleting:
            """A step's adapter: the owner deletes the meeting while its call is out, then the answer arrives."""

            def __init__(self, adapter):
                self.adapter, self.model = adapter, adapter.model

            def conservative_bound(self, request):
                return self.adapter.conservative_bound(request)

            def generate(self, request):
                delete()
                return self.adapter.generate(request)

        if when == "an opening's call is out":
            advanced(factory, run["id"])
            by = steps(factory, run["id"])
            execute_step(by["A"].id, session_factory=factory, adapter_registry=adapters)
            out, waiting = by["B"].id, by["C"].id
        else:
            out = waiting = to_clerk(factory, run["id"], adapters)
        if when == "the clerk's step waits":
            delete()
        else:
            late = execute_step(out, session_factory=factory, adapter_registry={vendor: Deleting(adapter) for vendor, adapter in adapters.items()})
            assert late["status"] == "late_result_fenced"
        sent = sum(len(adapter.requests) for adapter in adapters.values())
        assert execute_step(waiting, session_factory=factory, adapter_registry=adapters)["status"] != "persisted"
        assert sum(len(adapter.requests) for adapter in adapters.values()) == sent
    with factory() as session:
        # The journal was purged with the meeting, and neither the late answer nor the step delivered after it wrote into it.
        assert session.scalar(select(func.count()).select_from(Event).where(Event.run_id == run["id"])) == 0
        assert {model.__tablename__: session.scalar(select(func.count()).select_from(model).where(model.run_id == run["id"])) for model in COUNCIL_MODELS} == \
               {model.__tablename__: 0 for model in COUNCIL_MODELS}
        assert {step.packet_sha256 for step in session.scalars(select(Step).where(Step.run_id == run["id"]))} == {None}
        saved = session.get(Run, run["id"])
        assert (saved.status, saved.stop_reason) == ("cancelled", "meeting_deleted")


# --- council tables damaged after framing, at each reader of the worker and T3 (rd-7 round 6) ---------------------------


@pins("claim-refused", "load-refuses-undecodable", "undecodable")
def test_council_tables_damaged_after_framing_end_only_their_run_at_the_claim_the_advance_and_the_deadline(app, monkeypatch):
    from sqlalchemy import text
    from backend.tests.council.meeting_support import TOO_DEEP
    from round_robin.dispatcher.service import reconcile_once
    from round_robin.orchestration.admission import lock_work_run
    from round_robin.worker import tasks
    from round_robin.worker.tasks import execute_step
    factory = app.state.session_factory
    sqlite = factory.kw["bind"].dialect.name == "sqlite"
    cast = ":value" if sqlite else "CAST(:value AS json)"
    columns = {"frames.facts": ("frames", "facts", "run_id = :run", "list"), "frames.unknowns": ("frames", "unknowns", "run_id = :run", "list"),
               "frame_options.quote_lines": ("frame_options", "quote_lines", "run_id = :run AND option_id = 'O2'", "dict")}
    # Each shape a stored value takes: on SQLite, which stores JSON as text, text cut short and the texts NaN, Infinity and
    # 1e400 are damages too, which PostgreSQL's JSON columns, holding only valid JSON, are not given here.
    shapes = {"nested too deep": TOO_DEEP, "a number": "5", "null": "null", "the wrong container": None, "over-sized": json.dumps(list(range(100_001)))}
    if sqlite:
        shapes.update({"text cut short": "{", "NaN": "NaN", "Infinity": "Infinity", "1e400": "1e400"})
    found = {}
    for leg in ("claim", "advance", "deadline"):
        for column, (table, name, where, kind) in columns.items():
            for shape, value in shapes.items():
                value = value if value is not None else ("{}" if kind == "list" else "[]")
                run_id = seed(factory, council_run_configuration(), suffix=f"{leg}_{len(found)}")
                advanced(factory, run_id)
                if leg == "advance":
                    # Each receipt runs its advance at once (worker/tasks.py _after_commit): it is held back here, so that the
                    # damage lands between the last receipt and the advance that decides.
                    with monkeypatch.context() as patch:
                        patch.setattr(tasks, "_after_commit", lambda *arguments, **keywords: None)
                        for step in steps(factory, run_id).values():
                            assert execute_step(step.id, session_factory=factory, adapter_registry=registry(scripts("BBA")))["status"] == "persisted"
                with factory.begin() as session:
                    session.execute(text(f"UPDATE {table} SET {name} = {cast} WHERE {where}"), {"run": run_id, "value": value})
                if leg == "claim":
                    adapters = registry(scripts("BBA"))
                    outcome = execute_step(steps(factory, run_id)["B"].id, session_factory=factory, adapter_registry=adapters)
                    outcome = (outcome["status"], outcome.get("code"), sum(len(adapter.requests) for adapter in adapters.values()))
                elif leg == "advance":
                    with factory() as session, session.begin():
                        outcome = controller.isolate_transition(session, lock_work_run(session, run_id), controller.advance_run, where="test")
                else:
                    with factory.begin() as session:
                        run = session.get(Run, run_id)
                        run.active_seconds = run.configuration["limits"]["active_seconds"] + 1
                    reconcile_once(session_factory=factory)
                    outcome = None
                with factory() as session:
                    run = session.get(Run, run_id)
                    found[(leg, column, shape)] = (outcome, run.status, run.stop_reason, openings(factory, run_id), len(attempts(factory, run_id)),
                                                   session.scalar(select(func.count()).select_from(ReportVersion).where(ReportVersion.run_id == run_id)))
    # Another meeting in the same database, after all of them, completes as ever.
    run_id = seed(factory, council_run_configuration(), suffix="after")
    drain(factory, registry(scripts("BBA")))
    with factory() as session:
        assert (session.get(Run, run_id).status, session.get(Run, run_id).stop_reason) == ("completed", "protocol_complete")
    blocked = "report_publication_blocked"
    ends = {"claim": (("policy_blocked", "invalid_frozen_inputs", 0), "failed", blocked,
                      {"A": ("skipped", blocked), "B": ("failed", "invalid_frozen_inputs"), "C": ("skipped", blocked)}, 0, 0),
            "advance": ("quarantined", "failed", blocked, {letter: ("succeeded", None) for letter in "ABC"}, 3, 0),
            "deadline": (None, "failed", blocked, {letter: ("skipped", blocked) for letter in "ABC"}, 0, 0)}
    assert found == {(leg, column, shape): ends[leg] for leg in ends for column in columns for shape in shapes}


# --- finalize: the ledger's mode, and the stop reason of a run that ends with no decision (rd-7 round 6) ----------------


@pins("finalize-ledger", "finalize-decides", "simulated-run")
def test_finalize_validates_a_live_runs_ledger_as_live_and_a_simulated_runs_as_simulated(app, monkeypatch):
    from decimal import Decimal
    from backend.tests.council.meeting_support import Vendors, frame_and_pack, fund, live_configuration
    from round_robin.deliberation.packets import NEUTRAL
    from round_robin.deliberation.simulator import ScriptedSeat
    from round_robin.orchestration import configuration as frozen_configuration
    from round_robin.orchestration.budget import validate_run_ledger
    from round_robin.worker.tasks import execute_step
    real = frozen_configuration.verify_frozen_configuration
    monkeypatch.setattr(frozen_configuration, "verify_frozen_configuration",
                        lambda run, **kwargs: None if run.configuration.get("mode") == "live" else real(run, **kwargs))
    factory = app.state.session_factory
    frame, pack = frame_and_pack()
    text = ScriptedSeat("A", scripts("BBA")["A"], 0).opening(frame, pack, NEUTRAL)
    found = {}

    def ledger(run_id: str) -> tuple:
        with factory() as session:
            operations = list(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id)))
        modes = []
        for simulated in (False, True):
            try:
                validate_run_ledger(operations, simulated=simulated)
                modes.append("valid")
            except BudgetDenied as denial:
                modes.append(str(denial))
        return tuple(modes), sorted((item.kind, item.status) for item in operations if item.kind != "finish_hold")

    def finalized(run_id: str) -> None:
        with factory.begin() as session:
            run = session.get(Run, run_id)
            run.execution_fence = 5
            council.finalize(session, run, reason="active_deadline_exceeded")
        with factory() as session:
            run = session.get(Run, run_id)
            decided = session.get(CouncilDecision, (run_id, 1))
            settled = [Decimal(item.settled_usd) for item in session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id, BudgetOperation.kind == "model"))]
            found[run_id] = (run.status, run.stop_reason, run.execution_fence, run.report_version, decided.status if decided else None,
                             len(decided.computed_from_step_ids) if decided else None, all(value > 0 for value in settled), events(factory, run_id)[-1])

    # A live run, offline: two seats answer through each vendor's documented response shape (meeting_support.Vendors), and
    # the run is finalized at its deadline with the third unsent. (One run is admitted at a time, so each leg ends first.)
    live = seed(factory, live_configuration(), suffix="live")
    fund(factory)
    advanced(factory, live)
    vendors = Vendors(lambda provider, body: text)
    for letter in "AB":
        assert execute_step(steps(factory, live)[letter].id, session_factory=factory, adapter_registry=vendors.registry(live_configuration()))["status"] == "persisted"
    found["live before"] = ledger(live)
    finalized(live)
    # A simulated run that holds one settled, paid model operation and is otherwise valid.
    simulated = seed(factory, council_run_configuration(), suffix="simulated")
    advanced(factory, simulated)
    with factory.begin() as session:
        session.add(BudgetOperation(id="paid_simulated", run_id=simulated, owner_id="owner_council", kind="model", status="settled", reserved_usd="0.01",
                                    settled_usd="0.01", authorized_at=utcnow(), metadata_json={"model_call": True, "step_id": steps(factory, simulated)["A"].id}))
    found["simulated before"] = ledger(simulated)
    finalized(simulated)
    # The live run's report.published event names it live; its report ID and digest are its own.
    published = {**found[live][7][1], "report_id": "R", "content_sha256": "D"}
    found[live] = (*found[live][:7], ("report.published", published))
    assert published == {"report_id": "R", "version": 1, "kind": "council-decision-v1", "execution_status": "completed_with_limitations", "status": "consensus",
                         "readiness": published["readiness"], "simulated": False, "content_sha256": "D"} and published["readiness"] in ("ready_to_choose", "conditional")
    assert found == {"live before": (("valid", "ledger_integrity_failed"), [("model", "settled"), ("model", "settled")]),
                     "simulated before": (("valid", "ledger_integrity_failed"), [("model", "settled")]),
                     live: ("completed_with_limitations", "active_deadline_exceeded", 5, 1, "consensus", 2, True, ("report.published", published)),
                     simulated: ("failed", "ledger_integrity_failed", 6, 0, None, None, True, ("run.accounting_unavailable", {"status": "failed"}))}


@pins("finalize-unpinned")
def test_a_run_with_no_released_pin_or_no_frame_ends_failed_with_the_stop_reason_it_is_finalized_with(app):
    factory = app.state.session_factory
    found = {}
    for kind in ("unpinned", "unframed"):
        for reason in ("active_deadline_exceeded", "input_expired"):
            run_id = seed(factory, council_run_configuration(), suffix=f"{kind}_{reason}")
            if kind == "unpinned":
                advanced(factory, run_id)
            with factory.begin() as session:
                run = session.get(Run, run_id)
                if kind == "unpinned":
                    run.configuration = {**run.configuration, "spec_hash": "0" * 64}
                council.finalize(session, run, reason=reason)
            with factory() as session:
                run = session.get(Run, run_id)
                found[(kind, reason)] = (run.status, run.stop_reason, run.report_version, events(factory, run_id)[-1])
    assert found == {(kind, reason): ("failed", reason, 0, ("run.stopped", {"status": "failed", "stop_reason": reason}))
                     for kind in ("unpinned", "unframed") for reason in ("active_deadline_exceeded", "input_expired")}


# --- a meeting beside other meetings (rd-7 round 6) ----------------------------------------------------------------------

#: The tables a council run writes or reads by its ID, each with its run column.
RUN_TABLES = ("runs.id", "steps.run_id", "events.run_id", "outbox.run_id", "budget_operations.run_id", "report_versions.run_id", "frames.run_id",
              "frame_options.run_id", "frame_criteria.run_id", "seats.run_id", "cells.run_id", "positions.run_id", "quotes.run_id", "decisions.run_id")
#: The keys of a stored or shown value that differ between two databases for the same meeting, and so are left out: each
#: names a time or a value computed over an ID that new_id makes at random (an attempt's, a report's or an event's).
UNSTABLE = {"id", "created_at", "updated_at", "authorized_at", "completed_at", "published_at", "due_at", "lease_expires_at", "first_admitted_at",
            "initial_admission_expires_at", "active_started_at", "attempt_id", "report_id", "result_sha256", "result_seal", "record_sha256", "content_sha256",
            "content_seal", "record", "event_id", "provider_request_id"}
#: The keys that hold the active time a run has spent or has left, range-checked against its limit, never compared.
TIMES = {"active_seconds", "active_seconds_remaining"}


def normalized(value: object, roles: dict, times: list) -> object:
    """``value`` with each step ID replaced by its seat's role, each key of UNSTABLE left out and each key of TIMES taken
    out into ``times``."""
    if isinstance(value, dict):
        found = {}
        for key, item in value.items():
            if key in UNSTABLE:
                continue
            if key in TIMES and isinstance(item, (int, float)):
                times.append(item)
                continue
            found[key] = normalized(item, roles, times)
        return found
    if isinstance(value, (list, tuple)):
        return [normalized(item, roles, times) for item in value]
    return roles.get(value, value) if isinstance(value, str) else value


def row_values(row) -> dict:
    return {column.name: getattr(row, column.name) for column in type(row).__table__.columns}


def table_rows(factory, run_id: str) -> dict:
    """Every row of RUN_TABLES that belongs to ``run_id``, by table, as sorted text."""
    from sqlalchemy import text
    found = {}
    with factory() as session:
        for name in RUN_TABLES:
            table, column = name.split(".")
            found[table] = sorted(repr(tuple(row)) for row in session.execute(text(f"SELECT * FROM {table} WHERE {column} = :run"), {"run": run_id}))
    return found


def drive(factory, run_id: str, adapters: dict) -> None:
    """Advance ``run_id`` and execute its own pending steps until it ends: no other run of the database is advanced or sent."""
    from round_robin.worker.tasks import execute_step
    for _ in range(12):
        advanced(factory, run_id)
        with factory() as session:
            run = session.get(Run, run_id)
            if run.status in ("completed", "completed_with_limitations", "failed", "cancelled"):
                return
            pending = list(session.scalars(select(Step.id).where(Step.run_id == run_id, Step.status == "pending")))
        for step_id in pending:
            execute_step(step_id, session_factory=factory, adapter_registry=adapters)
    raise AssertionError("the run did not end")


def observed(factory, run_id: str) -> tuple[dict, list]:
    """Everything the meeting ``run_id`` shows and stores, normalized (``normalized``), and the active times it holds."""
    from round_robin.api import events as events_module
    from round_robin.database.council_models import CouncilCell, CouncilFrame, CouncilFrameCriterion, CouncilFrameOption, CouncilPosition, CouncilQuote, CouncilSeat
    from round_robin.orchestration.council_store import CouncilRunState
    times = []
    with factory() as session:
        run = session.get(Run, run_id)
        roles = {step.id: f"step {step.role_slot_id}" for step in session.scalars(select(Step).where(Step.run_id == run_id))}
        state = CouncilRunState.load(session, run)
        report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id).order_by(ReportVersion.version.desc()).limit(1))
        rows = {model.__tablename__: [row_values(row) for row in session.scalars(select(model).where(model.run_id == run_id))]
                for model in (CouncilFrame, CouncilFrameOption, CouncilFrameCriterion, CouncilSeat, CouncilCell, CouncilPosition, CouncilQuote, CouncilDecision)}
        shown = {"board": council.board_view(session, state), "decision": read_council_report(session, report), "run view": events_module.run_view(session, run),
                 "events": [(item.event_type, item.payload) for item in session.scalars(select(Event).where(Event.run_id == run_id).order_by(Event.sequence))],
                 "rows": rows,
                 "steps": sorted((step.role_slot_id, step.status, step.error_code, step.provider, step.packet_sha256, step.calls)
                                 for step in session.scalars(select(Step).where(Step.run_id == run_id)))}
    found = normalized(shown, roles, times)
    # Two lists are in the order of IDs that new_id makes at random (quotes by ID, which starts with its step's ID; the
    # report's step IDs, sorted): they are compared as sorted lists of what they hold.
    found["board"]["quotes"] = sorted(found["board"]["quotes"], key=repr)
    found["rows"] = {table: sorted(items, key=repr) for table, items in found["rows"].items()}
    for content in (found["decision"], found["rows"]["decisions"][0] if found["rows"]["decisions"] else {}):
        if "computed_from_step_ids" in content:
            content["computed_from_step_ids"] = sorted(content["computed_from_step_ids"])
    return found, times


@pins("board-view", "state-rest", "stored-rows", "finalize-skips", "wait-action")
def test_a_council_meeting_beside_other_meetings_gives_what_it_gives_alone_and_leaves_theirs_unchanged(tmp_path):
    from backend.tests.council.meeting_support import application, over_budget_brief
    from backend.tests.council.meeting_support import brief as sample
    from round_robin.database.models import Meeting
    clean_dir, crowded_dir = tmp_path / "clean", tmp_path / "crowded"
    clean_dir.mkdir(), crowded_dir.mkdir()
    clean, crowded = application(clean_dir), application(crowded_dir)
    try:
        # Alone: meeting X in a database of its own, and X2, ended through finalize at its deadline after two openings.
        factory = clean.state.session_factory
        x = seed(factory, council_run_configuration(), suffix="m_x")
        drive(factory, x, registry(scripts("BBA")))
        alone, alone_times = observed(factory, x)

        def deadline_leg(factory) -> tuple:
            from round_robin.worker.tasks import execute_step
            x2 = seed(factory, council_run_configuration(), suffix="m_x2")
            advanced(factory, x2)
            for letter in "AB":
                execute_step(steps(factory, x2)[letter].id, session_factory=factory, adapter_registry=registry(scripts("BBA")))
            with factory.begin() as session:
                council.finalize(session, session.get(Run, x2), reason="active_deadline_exceeded")
            return observed(factory, x2)

        alone_x2, _ = deadline_leg(factory)
        # Beside other meetings, whose IDs sort before and after X's and whose rows differ from X's (another brief and
        # other answers, another timezone, another horizon): Y,
        # decided first on another brief with other seats' answers, with a broken ledger operation after it ended; Z,
        # framed on a brief in Tokyo and then awaiting its owner's input, its meeting deleted; and, after X, W, framed on a
        # 24-month brief, and X2.
        factory = crowded.state.session_factory
        y = seed(factory, council_run_configuration(), payload=over_budget_brief(), suffix="a_y")
        drive(factory, y, registry(scripts("ABD")))
        with factory.begin() as session:
            broken_ledger(session, session.get(Run, y))
        z = seed(factory, council_run_configuration(), payload=sample(timezone="Asia/Tokyo"), suffix="b_z")
        advanced(factory, z)
        with factory.begin() as session:
            session.get(Run, z).status = "awaiting_input"
            session.get(Meeting, session.get(Run, z).meeting_id).deleted_at = utcnow()
        decoys = {run_id: table_rows(factory, run_id) for run_id in (y, z)}
        x = seed(factory, council_run_configuration(), suffix="m_x")
        drive(factory, x, registry(scripts("BBA")))
        beside, beside_times = observed(factory, x)
        w = seed(factory, council_run_configuration(), payload=sample(horizon_months=24), suffix="z_w")
        advanced(factory, w)
        with factory.begin() as session:
            session.get(Run, w).status = "awaiting_input"
        beside_x2, _ = deadline_leg(factory)
        others, _ = observed(factory, y)
        after = {run_id: table_rows(factory, run_id) for run_id in (y, z)}
        with factory() as session:
            framed = {run_id: session.get(Run, run_id).status for run_id in (y, z, w)}
    finally:
        for made in (clean, crowded):
            made.state.session_factory.kw["bind"].dispose()
    assert beside == alone and beside_x2 == alone_x2
    assert after == decoys and framed == {y: "completed", z: "awaiting_input", w: "awaiting_input"}
    # Each active time is a time spent or left, within the run's limit (limits.active_seconds, 600 seconds; a council run's
    # remaining limits come from the legacy limits, ADR 0029 Consequences).
    assert all(0 <= value <= 600 for value in (*alone_times, *beside_times)) and len(alone_times) == len(beside_times) > 0
    # The comparison sees a meeting's own outputs: Y's differ from X's.
    assert others["board"] != beside["board"] and others["decision"] != beside["decision"] and others["rows"] != beside["rows"]


# --- the shared eligibility checks, for a council run as for a legacy run (rd-7 round 6) ----------------------------------


@pins("advance-admits")
def test_each_shared_eligibility_check_refuses_a_council_run_as_it_refuses_a_legacy_one(app, monkeypatch):
    # orchestration/admission.py check_eligible is the check that admission and the worker's claim and receipt share. For
    # each check it makes, a council run and a legacy run, each admitted, are put in the state that check refuses: each is
    # refused with the same code (or passes the same way), so no check is a legacy run's only. Three are not here: the spec
    # pin is a council run's only (admission.py:66-67) and the saved discussion a legacy run's only (:73-75), each by
    # design; and the durability gate's spending lock pauses only a live run (operations/durability.py gate_spending_pause).
    from datetime import timedelta
    from round_robin.database.models import Meeting
    from round_robin.database.services import lock_policies
    from round_robin.operations import durability
    from round_robin.orchestration import admission, configuration as frozen_configuration
    factory = app.state.session_factory
    runs = {"council": seed(factory, council_run_configuration(), suffix="eligible_council"),
            "legacy": seed(factory, legacy_run_configuration(), suffix="eligible_legacy")}
    for run_id in runs.values():
        # One run is admitted at a time: each is framed or started, then set aside, so the other can be admitted.
        advanced(factory, run_id)
        with factory.begin() as session:
            session.get(Run, run_id).status = "awaiting_input"
    for run_id in runs.values():
        with factory.begin() as session:
            session.get(Run, run_id).status = "running"

    def deployment(session, run):
        return lock_policies(session, run.owner_id)[0]

    def set_meta(key, value):
        def change(session, run):
            policy = deployment(session, run)
            policy.metadata_json = {**policy.metadata_json, key: value(run) if callable(value) else value}
        return change

    def configure(key, value):
        def change(session, run):
            run.configuration = {**run.configuration, key: value}
        return change

    def deleted(session, run):
        session.get(Meeting, run.meeting_id).deleted_at = utcnow()

    def spent(session, run):
        run.active_seconds = run.configuration["limits"]["active_seconds"] - 10

    def brief_changed(session, run):
        run.input_snapshot = {**run.input_snapshot, "currency": "usd"}

    def broken(session, run):
        broken_ledger(session, run)
        session.flush()

    def hold_broken(session, run):
        hold = session.get(BudgetOperation, f"finish_{run.id}")
        hold.metadata_json = {**hold.metadata_json, "unexpected": True}
        session.flush()

    def policy_changed(session, run):
        run.configuration = {**run.configuration, "discussion_policy": {**run.configuration["discussion_policy"], "version": "bounded-independent-review-v99"}}

    states = {"as it is": None, "the dispatch lock": set_meta("dispatch_locked", True), "a restore quarantine": set_meta("restore_quarantine", True),
              "another deployment epoch": set_meta("deployment_epoch", lambda run: run.deployment_epoch + 1), "another schema": configure("schema_version", "2.0"),
              "a stop requested": lambda session, run: setattr(run, "status", "cancel_requested"), "the meeting deleted": deleted,
              "its active time spent": spent, "its brief changed": brief_changed, "its ledger broken": broken, "its finish hold broken": hold_broken,
              "another discussion policy": policy_changed}
    found = {}
    def refused(*arguments, **keywords):
        raise BudgetDenied("operator_funding_disabled")

    # Two checks read what the test cannot set offline (a durability marker on disk, a live operator file): stand-ins answer
    # as each check does for that state.
    for label, change in [*states.items(), ("a durability marker pending", "marker"), ("the frozen configuration refused", "frozen")]:
        for kind, run_id in runs.items():
            with factory() as session, monkeypatch.context() as patch:
                run = session.get(Run, run_id)
                if change == "marker":
                    patch.setattr(durability, "marker_pending", lambda *arguments, **keywords: True)
                elif change == "frozen":
                    patch.setattr(frozen_configuration, "verify_frozen_configuration", refused)
                elif change is not None:
                    change(session, run)
                try:
                    admission.check_eligible(session, run)
                    found[(label, kind)] = "eligible"
                except BudgetDenied as denial:
                    found[(label, kind)] = str(denial)
                session.rollback()
    expected = {"as it is": "eligible", "the dispatch lock": "dispatch_paused", "a restore quarantine": "dispatch_paused",
                "another deployment epoch": "execution_epoch_changed", "another schema": "schema_incompatible", "a stop requested": "run_terminal",
                "the meeting deleted": "meeting_deleted", "its active time spent": "active_deadline_exceeded", "its brief changed": "invalid_frozen_inputs",
                "its ledger broken": "ledger_integrity_failed", "its finish hold broken": "ledger_integrity_failed",
                "another discussion policy": "discussion_policy_incompatible", "a durability marker pending": "durability_compromised",
                "the frozen configuration refused": "operator_funding_disabled"}
    assert found == {(label, kind): code for label, code in expected.items() for kind in runs}


@pins("advance-admits")
def test_each_shared_claim_admission_and_receipt_check_answers_a_council_run_as_a_legacy_one(app, monkeypatch):
    # The worker's claim (worker/tasks.py execute_step), admission (orchestration/admission.py admit_run) and the receipt's
    # own fence (worker/tasks.py _receipt_fence) are shared with legacy runs. For each of their checks, a council run and a
    # legacy run in the state that check answers give the same answer, so no check is a legacy run's only. The claim's
    # research wait and the audit's independence check are a legacy proposal's and auditor's only (a council run has
    # neither stage), and so not here.
    from datetime import timedelta
    from round_robin.database.models import Meeting
    from round_robin.database.services import lock_policies
    from round_robin.orchestration import admission
    from round_robin.worker import tasks
    from round_robin.worker.tasks import execute_step
    factory = app.state.session_factory
    configurations = {"council": council_run_configuration, "legacy": legacy_run_configuration}
    found, counter = {}, itertools.count()

    def started(kind: str) -> str:
        run_id = seed(factory, configurations[kind](), suffix=f"{kind}_{next(counter)}")
        advanced(factory, run_id)
        return run_id

    def ended(run_id: str) -> None:
        with factory.begin() as session:
            run = session.get(Run, run_id)
            if run.status not in ("completed", "completed_with_limitations", "failed", "cancelled"):
                run.status = "failed"

    future = (utcnow() + timedelta(hours=1)).isoformat()
    claims = {"as it is": lambda session, run, step: None,
              "a retry wait": lambda session, run, step: setattr(run, "configuration", {**run.configuration, "step_dispatch": {step.id: {"not_before": future}}}),
              "a queued run": lambda session, run, step: setattr(run, "status", "queued"),
              "a stale generation": lambda session, run, step: setattr(step, "generation", run.recovery_generation + 1),
              "a stale iteration": lambda session, run, step: setattr(step, "stage_iteration", 1),
              "another stage": lambda session, run, step: setattr(run, "stage", "synthesis"),
              "the claim limit": lambda session, run, step: setattr(step, "infrastructure_claims", 3),
              "the meeting deleted": lambda session, run, step: setattr(session.get(Meeting, run.meeting_id), "deleted_at", utcnow()),
              "no provider capacity": "capacity", "a stale dispatch": "dispatch"}
    for label, change in claims.items():
        for kind in configurations:
            run_id = started(kind)
            with factory.begin() as session:
                run = session.get(Run, run_id)
                step = session.scalar(select(Step).where(Step.run_id == run_id, Step.status == "pending").order_by(Step.role_slot_id).limit(1))
                step_id = step.id
                if callable(change):
                    change(session, run, step)
            with monkeypatch.context() as patch:
                if change == "capacity":
                    patch.setattr(tasks, "provider_capacity_available", lambda *arguments, **keywords: False)
                answer = execute_step(step_id, session_factory=factory, adapter_registry=registry(scripts("BBA")),
                                      dispatch_generation=1 if change == "dispatch" else None)
            found[("claim", label, kind)] = (answer["status"], answer.get("code"))
            ended(run_id)
    # The receipt's eligibility check (check_eligible with receipt=True): the run's configuration names another schema while
    # its call is in flight, which only that check refuses; the late result is fenced.
    for kind in configurations:
        run_id = started(kind)
        with factory() as session:
            step_id = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.status == "pending").order_by(Step.role_slot_id).limit(1))
        answer = execute_step(step_id, session_factory=factory, adapter_registry=Midway(registry(scripts("BBA")), factory, run_id).registry())
        found[("receipt check", "another schema while the call runs", kind)] = (answer["status"], answer.get("code"))
        ended(run_id)
    # Admission of a queued run.
    admissions = {"as it is": None, "draining": "draining", "its admission expired": "expired", "another run running": "running",
                  "an older queued run": "older", "awaiting its owner": "awaiting", "its resumption expired": "resumption"}
    for label, change in admissions.items():
        for kind in configurations:
            run_id = seed(factory, configurations[kind](), suffix=f"{kind}_{next(counter)}")
            other = None
            if change in ("running", "older"):
                other = seed(factory, configurations[kind](), suffix=f"{kind}_{next(counter)}")
            with factory() as session, session.begin():
                run = session.get(Run, run_id)
                if change == "draining":
                    policy = lock_policies(session, run.owner_id)[0]
                    policy.metadata_json = {**policy.metadata_json, "draining": True}
                elif change == "expired":
                    run.initial_admission_expires_at = utcnow() - timedelta(seconds=1)
                elif change == "running":
                    session.get(Run, other).status = "running"
                elif change == "older":
                    session.get(Run, other).created_at = run.created_at - timedelta(minutes=1)
                elif change == "awaiting":
                    run.status = "awaiting_input"
                elif change == "resumption":
                    run.first_admitted_at, run.resumption_expires_at = utcnow() - timedelta(minutes=5), utcnow() - timedelta(seconds=1)
                try:
                    admitted = admission.admit_run(session, run)
                    found[("admission", label, kind)] = (admitted, session.get(BudgetOperation, f"finish_{run_id}") is not None)
                except BudgetDenied as denial:
                    found[("admission", label, kind)] = (str(denial), None)
                session.rollback()
            for item in (run_id, other):
                if item is not None:
                    ended(item)
    # The receipt's own fence, on each run's first opening as its claim left it (worker/tasks.py _receipt_fence).
    fences = {"as it is": None, "the meeting deleted": "meeting", "the run ended": "status", "another lease": "lease", "a stale iteration": "iteration",
              "a stale generation": "generation", "another epoch": "epoch", "another fence": "fence", "its active time spent": "spent"}
    for label, change in fences.items():
        for kind in configurations:
            run_id = started(kind)
            with factory() as session:
                run = session.get(Run, run_id)
                step = session.scalar(select(Step).where(Step.run_id == run_id).order_by(Step.role_slot_id).limit(1))
                meeting = session.get(Meeting, run.meeting_id)
                step.lease_owner, step.lease_expires_at = "token", utcnow() + timedelta(minutes=1)
                attempt = SimpleAttempt(run.recovery_generation, run.deployment_epoch, run.execution_fence)
                if change == "meeting":
                    meeting.deleted_at = utcnow()
                elif change == "status":
                    run.status = "failed"
                elif change == "lease":
                    step.lease_owner = "another token"
                elif change == "iteration":
                    step.stage_iteration = 1
                elif change == "generation":
                    attempt.recovery_generation += 1
                elif change == "epoch":
                    attempt.authorization_epoch += 1
                elif change == "fence":
                    attempt.configuration["execution_fence"] += 1
                elif change == "spent":
                    run.active_seconds = run.configuration["limits"]["active_seconds"] + 1
                found[("receipt", label, kind)] = tasks._receipt_fence(run, meeting, step, attempt, "token")
                session.rollback()
            ended(run_id)
    expected = {("claim", "as it is"): ("persisted", None), ("claim", "a retry wait"): ("retry_wait", None), ("claim", "a queued run"): ("admission_wait", None),
                ("claim", "a stale generation"): ("stale_generation", None), ("claim", "a stale iteration"): ("stale_iteration", None),
                ("claim", "another stage"): ("wrong_stage", None), ("claim", "the claim limit"): ("policy_blocked", "infrastructure_claim_limit"),
                ("claim", "the meeting deleted"): ("policy_blocked", "meeting_deleted"), ("claim", "no provider capacity"): ("capacity_wait", None),
                ("claim", "a stale dispatch"): ("stale_dispatch_generation", None),
                ("admission", "as it is"): (True, True), ("admission", "draining"): (False, False), ("admission", "its admission expired"): ("admission_expired", None),
                ("admission", "another run running"): (False, False), ("admission", "an older queued run"): (False, False),
                ("admission", "awaiting its owner"): (False, False), ("admission", "its resumption expired"): ("resumption_expired", None),
                ("receipt check", "another schema while the call runs"): ("late_result_fenced", None), ("receipt", "as it is"): None, ("receipt", "the meeting deleted"): "meeting_deleted", ("receipt", "the run ended"): "run_terminal",
                ("receipt", "another lease"): "lease_expired", ("receipt", "a stale iteration"): "stale_iteration", ("receipt", "a stale generation"): "stale_generation",
                ("receipt", "another epoch"): "execution_epoch_changed", ("receipt", "another fence"): "run_fenced",
                ("receipt", "its active time spent"): "active_deadline_exceeded"}
    assert found == {(where, label, kind): value for (where, label), value in expected.items() for kind in configurations}


class Midway:
    """An adapter registry whose adapters change the run's configuration to name another schema while a call runs."""

    def __init__(self, adapters: dict, factory, run_id: str):
        self.adapters, self.factory, self.run_id = adapters, factory, run_id

    def registry(self) -> dict:
        return {provider: _MidwayAdapter(adapter, self) for provider, adapter in self.adapters.items()}


class _MidwayAdapter:
    def __init__(self, adapter, owner: Midway):
        self.adapter, self.owner, self.provider, self.model = adapter, owner, adapter.provider, adapter.model

    def conservative_bound(self, request):
        return self.adapter.conservative_bound(request)

    def generate(self, request):
        with self.owner.factory.begin() as session:
            run = session.get(Run, self.owner.run_id)
            run.configuration = {**run.configuration, "schema_version": "2.0"}
        return self.adapter.generate(request)


class SimpleAttempt:
    """The fields of an attempt that worker/tasks.py _receipt_fence reads."""

    def __init__(self, generation: int, epoch: int, fence: int):
        self.recovery_generation, self.authorization_epoch, self.configuration = generation, epoch, {"execution_fence": fence}
