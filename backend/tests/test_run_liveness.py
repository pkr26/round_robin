"""Every running run settles, so one meeting never holds the deployment's only admission slot (concurrency-durability-1).

A paid call's receipt (T2) settles the step it holds in every branch. A deployment pause stops new authorizations only,
so a call that was already sent keeps its identity-verified result; any other denial fails the step with that denial,
and the run moves on. A step that an older receipt left authorized is settled when its lease lapses, because its call
has finished. The reconciler checks a running run's deadline before anything of it that can raise, so a run past its
active limit always ends and another owner's queued meeting is admitted (IMPROVEMENT_PLAN 3.4; docs/adr/0004).

Offline: a private SQLite database, in-process advisers, and the real worker, dispatcher, controller and operator
storage check. The registered check (backend/tests/register/test_register_runtime.py) drives the finding's own
arrangement. These tests cover the operator's recovery after a pause, every denial a receipt can meet (a property over
every denial code in the product's source), and every lapsed step that a deadline must outlast.
"""
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
import re

import pytest
from sqlalchemy import func, select

from backend.tests.register.register_support import (OWNER, PROVIDERS, ScriptedAdviser, allow_live_configuration, dispatcher_pass,
                                                     factory, fund, live_configuration, seed)  # noqa: F401 - factory is a fixture
from round_robin.database.models import Attempt, BudgetOperation, Event, Outbox, Run, Step, utcnow
from round_robin.dispatcher import service
from round_robin.operations.durability import mark_failure, storage_check
from round_robin.orchestration.admission import TERMINAL, lock_work_run
from round_robin.orchestration.budget import BudgetDenied
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import ProviderFailure
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker import tasks
from round_robin.worker.tasks import execute_step

SOURCE = Path(__file__).resolve().parents[1] / "src" / "round_robin"
#: Every denial code in the product: each literal BudgetDenied("...") in its source, and the budget codes it builds from
#: a pattern (orchestration/budget.py, _policy_checks).
DENIALS = sorted({code for path in SOURCE.rglob("*.py") for code in re.findall(r'BudgetDenied\(\s*"([a-z_]+)"', path.read_text(encoding="utf-8"))}
                 | {f"{prefix}_{period}_budget_exhausted" for prefix in ("deployment", "owner") for period in ("daily", "monthly")})
#: The denials after which a receipt finalizes its run at once, because its saved state cannot be trusted (worker/tasks.py).
INVALID_SAVED_STATE = {"invalid_frozen_inputs", "discussion_integrity_failed", "ledger_integrity_failed", "finish_money_reserve"}


def cite(provider, request, n):
    """A live answer that is substantive: a proposal or synthesis cites the first supplied passage."""
    return {"reference_ids": [request.evidence[0]["id"]]} if request.stage in {"proposal", "synthesis"} else None


def state(factory, run_id: str) -> tuple:
    with factory() as session:
        run = session.get(Run, run_id)
        return run.status, run.stop_reason


def attempts(factory, run_id: str) -> int:
    with factory() as session:
        return session.scalar(select(func.count()).select_from(Attempt).where(Attempt.run_id == run_id))


def elapse_republication(factory) -> None:
    """Let the dispatcher's 15-second republication delay pass for work that was delivered but not executed."""
    with factory.begin() as session:
        for item in session.scalars(select(Outbox).where(Outbox.status == "published")):
            item.published_at = utcnow() - timedelta(seconds=16)


def test_clearing_the_gate_resumes_a_run_whose_call_was_in_flight(factory, monkeypatch, tmp_path):
    """Acceptance (3): a pause lands while run A's paid proposal is in flight; A keeps that result, makes no new call while
    paused, and resumes when the operator clears the gate, completing with no second call for the same step."""
    artifacts, control = tmp_path / "artifacts", factory.kw["info"]["durability_control_directory"]
    artifacts.mkdir()
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("a regular file, so the marker directory beneath it cannot be created")
    fenced = {}

    def script(provider, request, n):
        if request.run_id == run_a and request.stage == "proposal" and not fenced:
            # Storage fails and the durability marker cannot be written: only the database pause is recorded.
            fenced["step"] = request.step_id
            mark_failure(factory, "artifact_storage_failed", artifact_directory=artifacts, control_directory=blocked / "control")
        return cite(provider, request, n)

    allow_live_configuration(monkeypatch)
    run_a = seed(factory, suffix="a", config=live_configuration())
    run_b = seed(factory, suffix="b", owner="owner_other", config=live_configuration())
    for owner in (OWNER, "owner_other"):
        fund(factory, owner)
    registry = {provider: ScriptedAdviser(provider, script, cost=Decimal("0.07")) for provider in PROVIDERS}
    dispatcher_pass(factory, registry, passes=3)
    assert fenced, "the pause must land while one of run A's paid proposals is in flight"
    paused = attempts(factory, run_a)
    dispatcher_pass(factory, registry, passes=3)
    elapse_republication(factory)
    dispatcher_pass(factory, registry, passes=3)
    assert attempts(factory, run_a) == paused, "a paused deployment authorized a new call"
    assert state(factory, run_a)[0] == "running" and state(factory, run_b)[0] == "queued"
    with factory() as session:
        step = session.get(Step, fenced["step"])
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step.id))
        ledger = session.get(BudgetOperation, attempt.id)
        assert (step.status, step.lease_owner) == ("succeeded", None), "the pause discarded the paid result instead of keeping it"
        assert attempt.response_json == step.result_json and (ledger.status, Decimal(ledger.settled_usd)) == ("settled", Decimal("0.07"))
    # The operator recovers storage and unlocks spending: ops storage-check --clear, then ops spend-lock --unlock.
    storage_check(factory, artifacts, clear=True, control_directory=control)
    fund(factory)
    elapse_republication(factory)
    dispatcher_pass(factory, registry, passes=12)
    sent = sum(request.step_id == fenced["step"] for adviser in registry.values() for request in adviser.requests)
    calls = sum(request.run_id == run_a for adviser in registry.values() for request in adviser.requests)
    assert state(factory, run_a) == ("completed", "protocol_complete"), f"run A did not resume: {state(factory, run_a)}"
    assert sent == 1 and calls == 6, f"the fenced step was sent {sent} times; run A made {calls} calls"
    assert state(factory, run_b) == ("completed", "protocol_complete")


@pytest.mark.parametrize("outcome", ["result", "failure"])
@pytest.mark.parametrize("denial", [*DENIALS, "AttributeError"])
def test_no_denial_at_a_receipt_leaves_its_step_authorized(factory, monkeypatch, denial, outcome):
    """A property over every denial code in the product: whatever the receipt's eligibility check raises after the call was
    sent, for a result or a failed call, the receipt settles its step (failed with the denial), clears the lease and moves
    its run on, so nothing is left for a lapsed lease to trip over."""
    run_id = seed(factory)
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))
    seen = {"sent": False, "denied": 0}
    real = tasks.check_eligible

    def check(session, run, **options):
        if seen["sent"] and not seen["denied"]:
            seen["denied"] += 1
            raise AttributeError("synthetic: an unexpected saved shape") if denial == "AttributeError" else BudgetDenied(denial)
        return real(session, run, **options)

    class Provider(SimulatedProvider):
        def generate(self, request):
            result = super().generate(request)
            seen["sent"] = True
            if outcome == "failure":
                raise ProviderFailure("timeout", may_have_sent=True)
            return result

    monkeypatch.setattr(tasks, "check_eligible", check)
    provider = Provider("openai")
    execute_step(step_id, session_factory=factory, adapter_registry={"openai": provider})
    expected = ("timeout" if outcome == "failure" else "clock_regression") if denial == "clock_regression" else (
        "eligibility_unavailable" if denial == "AttributeError" else denial)
    with factory() as session:
        run, step = session.get(Run, run_id), session.get(Step, step_id)
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
        failed = session.scalar(select(func.count()).select_from(Event).where(Event.run_id == run_id, Event.event_type == "step.failed"))
        assert provider.calls == 1 and seen["denied"] == 1
        assert attempt.completed_at is not None and session.get(BudgetOperation, attempt.id).status in {"settled", "unknown"}
        assert (step.status, step.error_code, step.lease_owner, step.lease_expires_at) == ("failed", expected, None, None)
        assert failed == 1 and step.result_json is None
        # The run moved on: its intake ended with no result, so it finalized at once, never waiting on a lease.
        assert run.status in TERMINAL, (run.status, run.stop_reason)
        assert run.stop_reason == (denial if denial in INVALID_SAVED_STATE or denial == "clock_regression" else "intake_unavailable")


def receipt_objects(**changes):
    """A run, meeting, step and attempt for which every receipt condition holds, with ``changes`` applied (``part__field``)."""
    from types import SimpleNamespace
    now = utcnow()
    parts = {"run": SimpleNamespace(status="running", configuration={"stage_iteration": 0, "limits": {"active_seconds": 600}}, recovery_generation=0,
                                    deployment_epoch=1, execution_fence=2, active_seconds=0, active_started_at=now),
             "meeting": SimpleNamespace(deleted_at=None),
             "step": SimpleNamespace(lease_owner="token", lease_expires_at=now + timedelta(seconds=150), stage_iteration=0, generation=0),
             "attempt": SimpleNamespace(recovery_generation=0, authorization_epoch=1, configuration={"execution_fence": 2})}
    for key, value in changes.items():
        part, name = key.split("__")
        if name == "self":
            parts[part] = value
        else:
            setattr(parts[part], name, value)
    return parts["run"], parts["meeting"], parts["step"], parts["attempt"], "token"


#: Each condition the receipt checks beyond check_eligible, and the reason its step settles with when it fails.
RECEIPT_FENCES = {
    "meeting_gone": ({"meeting__self": None}, "meeting_deleted"),
    "meeting_deleted": ({"meeting__deleted_at": "2026-12-14T00:00:00+00:00"}, "meeting_deleted"),
    "run_not_running": ({"run__status": "queued"}, "run_terminal"),
    "another_lease_owner": ({"step__lease_owner": "another_token"}, "lease_expired"),
    "no_lease": ({"step__lease_expires_at": None}, "lease_expired"),
    "lease_lapsed": ({"step__lease_expires_at": utcnow() - timedelta(seconds=1)}, "lease_expired"),
    "new_iteration": ({"run__configuration": {"stage_iteration": 1}}, "stale_iteration"),
    "step_generation": ({"step__generation": 1}, "stale_generation"),
    "attempt_generation": ({"attempt__recovery_generation": 1}, "stale_generation"),
    "epoch": ({"attempt__authorization_epoch": 2}, "execution_epoch_changed"),
    "fence": ({"attempt__configuration": {"execution_fence": 1}}, "run_fenced"),
    "deadline": ({"run__active_seconds": 600}, "active_deadline_exceeded"),
    "none": ({}, None),
}


@pytest.mark.parametrize("case", RECEIPT_FENCES)
def test_each_receipt_fence_names_the_reason_its_step_settles_with(case):
    changes, reason = RECEIPT_FENCES[case]
    assert tasks._receipt_fence(*receipt_objects(**changes)) == reason


def test_a_regressed_clock_is_the_receipts_last_fence():
    """remaining_active is checked last, so a regressed clock raises only once every other condition has held."""
    with pytest.raises(BudgetDenied, match="clock_regression"):
        tasks._receipt_fence(*receipt_objects(run__configuration={"active_clock_invalid": True}))
    assert tasks._receipt_fence(*receipt_objects(run__configuration={"active_clock_invalid": True}, step__generation=1)) == "stale_generation"


#: A step whose lease has lapsed, as the reconciler can find it: a call in flight when its worker was lost (an open
#: attempt); a call whose receipt kept its usage but left the step authorized (the attempt of its current claim has
#: finished, as before concurrency-durability-1 was fixed); an authorized step with no attempt at all; one with no lease
#: owner; one whose only finished attempt belongs to an earlier claim; a foreign run's open attempt; an open attempt
#: whose ledger row does not match it; and a claim lost before authorization.
LAPSED = ("open_attempt", "finished_claim", "no_attempt", "unowned", "earlier_claim", "foreign_attempt", "mismatched_ledger", "claimed")


def lapsed_step(factory, run_id: str, other_id: str, case: str) -> str:
    """Admit ``run_id`` and leave its intake step in the lapsed state ``case``; return the step's ID."""
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
        step = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "intake"))
        for work in session.scalars(select(Outbox).where(Outbox.step_id == step.id)):
            work.status = "done"
        step.status = "claimed" if case == "claimed" else "authorized"
        step.lease_owner, step.lease_expires_at = None if case == "unowned" else "lost_worker", utcnow() - timedelta(seconds=1)
        step.infrastructure_claims, step.calls = 1, 0 if case == "claimed" else 1
        if case in {"open_attempt", "finished_claim", "earlier_claim", "foreign_attempt", "mismatched_ledger"}:
            finished = case in {"finished_claim", "earlier_claim"}
            owner = session.get(Run, other_id if case == "foreign_attempt" else run_id)
            session.add(Attempt(id="attempt_lapsed", run_id=owner.id, step_id=step.id, provider=step.provider,
                                status="succeeded" if finished else "authorized", lease_owner="earlier_worker" if case == "earlier_claim" else "lost_worker",
                                authorized_at=utcnow() - timedelta(seconds=200), completed_at=utcnow() - timedelta(seconds=190) if finished else None,
                                reserved_usd="0", settled_usd="0" if finished else None, usage_certainty="reported" if finished else "reserved",
                                response_json={"content_discarded": True, "usage": {}} if finished else None, configuration={}))
            session.add(BudgetOperation(id="attempt_lapsed", run_id=owner.id, owner_id=owner.owner_id, kind="model",
                                        status="settled" if finished else "reserved", reserved_usd="0.50" if case == "mismatched_ledger" else "0",
                                        settled_usd="0" if finished else None, metadata_json={"model_call": True}))
        return step.id


def traced_reconciliation(monkeypatch) -> list:
    """Record every exception a run's reconciliation raises (reconcile_once still swallows a budget denial)."""
    raised, real = [], service._reconcile_run

    def traced(session, run):
        try:
            return real(session, run)
        except Exception as error:
            raised.append((run.id, type(error).__name__, str(error)))
            raise

    monkeypatch.setattr(service, "_reconcile_run", traced)
    return raised


@pytest.mark.parametrize("case", LAPSED)
def test_a_run_past_its_deadline_ends_whatever_its_lapsed_steps_hold(factory, monkeypatch, case):
    """A property over every lapsed step the reconciler can find: a running run past its active limit is finalized at its
    deadline by the next pass, its reconciliation raises nothing, and another owner's queued meeting is admitted."""
    run_a = seed(factory, suffix="a")
    run_b = seed(factory, suffix="b", owner="owner_other")
    step_id = lapsed_step(factory, run_a, run_b, case)
    with factory.begin() as session:
        session.get(Run, run_a).active_started_at = utcnow() - timedelta(seconds=700)
    raised = traced_reconciliation(monkeypatch)
    service.reconcile_once(session_factory=factory)
    after_one = state(factory, run_a)
    service.reconcile_once(session_factory=factory)
    with factory() as session:
        step = session.get(Step, step_id)
        attempt = session.get(Attempt, "attempt_lapsed")
        ledger = session.get(BudgetOperation, "attempt_lapsed")
    assert not raised, f"the reconciler raised before run A's deadline: {raised[:2]}"
    assert after_one[1] == "active_deadline_exceeded" and after_one[0] in TERMINAL, f"run A was not finalized at its deadline: {after_one}"
    assert step.status not in {"claimed", "authorized"} and step.lease_owner is None
    assert state(factory, run_b)[0] == "running", "another owner's queued meeting was not admitted"
    if case == "open_attempt":
        # The lost call's outcome stays visibly unknown, with its exposure held: the orphan-attempt loop records it.
        assert (attempt.status, attempt.usage_certainty, ledger.status) == ("unknown", "unknown", "unknown")


@pytest.mark.parametrize("case", ["finished_claim", "earlier_claim"])
def test_a_lapsed_lease_settles_a_step_whose_call_has_finished(factory, monkeypatch, case):
    """An authorized step whose current claim's call has finished (its receipt kept the usage but left the step authorized)
    is settled when its lease lapses: failed with lease_expired, never sent again, and its run moves on. A finished attempt
    of an earlier claim proves nothing about the current one, so that step is left as it is for the deadline."""
    run_a = seed(factory, suffix="a")
    run_b = seed(factory, suffix="b", owner="owner_other")
    step_id = lapsed_step(factory, run_a, run_b, case)
    raised = traced_reconciliation(monkeypatch)
    service.reconcile_once(session_factory=factory)
    service.reconcile_once(session_factory=factory)
    with factory() as session:
        step = session.get(Step, step_id)
        events = [(event.event_type, event.payload.get("error_code")) for event in session.scalars(select(Event).where(Event.run_id == run_a))]
        sent = session.scalar(select(func.count()).select_from(Attempt).where(Attempt.step_id == step_id))
        requeued = session.scalar(select(func.count()).select_from(Outbox).where(Outbox.step_id == step_id, Outbox.status == "pending"))
    assert sent == 1 and requeued == 0, "a lapsed step whose call was sent must never be sent again"
    if case == "finished_claim":
        assert not raised
        assert (step.status, step.error_code, step.lease_owner, step.lease_expires_at) == ("failed", "lease_expired", None, None)
        assert ("step.failed", "lease_expired") in events
        # Its intake had no result, so the run ended at once and the other owner's meeting was admitted.
        assert state(factory, run_a) == ("failed", "intake_unavailable") and state(factory, run_b)[0] == "running"
    else:
        assert [kind for _, kind, _ in raised] == ["BudgetDenied", "BudgetDenied"]
        assert (step.status, step.lease_owner) == ("authorized", "lost_worker") and state(factory, run_a)[0] == "running"
