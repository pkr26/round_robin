"""No paid call is authorized with a deadline it cannot meet: the minimum viable deadline (worker-dispatch-5).

The audit's fix #14 (IMPROVEMENT_PLAN 4.5 and 7.4; docs/adr/0010), with its merged duplicates tests-slice-6-2,
tests-slice-5-2 and orchestration-control-9. The worker gave each call the least of its stage's timeout, the run's
remaining active time less the stage's tail and a 25 s margin, and its task's own time, and refused only a deadline of
0 s or less. So a proposal claimed with 216 to 230 s of the default 600 s left was reserved, counted and sent with a 1 to
15 s deadline, timed out and stayed unknown at its full bound; a manual Retry was offered with 26 s left and sent with
1 s; and research could run until the proposals had no time at all. Each rule kept its own arithmetic.

Now one rule decides them all (orchestration/protocol.py): a call is sent only when the active time before its stage's
tail and margin (deadline_budget_seconds) is at least its stage's minimum viable deadline, the stage's median latency
times 1.2 (minimum_viable_seconds). The worker refuses before authorizing (deadline_infeasible), so nothing is reserved
or counted: a proposal is skipped and its stage goes on, a final call fails and its run is finalized. A task with less
than that minimum of its own time left yields the step to a fresh task. authorize_operation refuses the same calls.
recovery_fits uses the minimum for an automatic retry after its wait and capacity delay, and retryable_steps offers a
manual Retry only when the worker would send it now. Research ends while the proposals can still get their minimum.
"""
from __future__ import annotations

import math
from types import SimpleNamespace
from uuid import uuid4

from hypothesis import example, given, settings, strategies as st
import pytest
from sqlalchemy import func, select

from backend.tests.register.register_support import (PROVIDERS, DeadlineAdviser, allow_live_configuration, api_client, drain,  # noqa: F401
                                                     drive_until, factory, freeze_active_time, fund, live_configuration, make_factory,
                                                     seed)
from backend.tests.test_provider_configuration import synthetic_configuration
from round_robin.database.models import Attempt, BudgetOperation, Event, Run, Step
from round_robin.orchestration import policies
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import BudgetDenied, authorize_operation
from round_robin.orchestration.controller import advance_run
from round_robin.orchestration.policies import plan_recovery, retryable_steps
from round_robin.orchestration.protocol import (STAGE_LATENCY_P50_SECONDS, VIABLE_DEADLINE_FACTOR, current_policy, deadline_budget_seconds,
                                                mandatory_tail_seconds, minimum_active_seconds, minimum_viable_seconds, recovery_fits)
from round_robin.providers.base import LEGACY_TIMEOUT_SECONDS, STAGE_REQUESTS, ProviderFailure
from round_robin.research import service as research
from round_robin.schemas.provider_configuration import ProviderConfiguration
from round_robin.worker import tasks
from round_robin.worker.app import CLEANUP_SECONDS, MINIMUM_CALL_SECONDS, MODEL_CALL_SOFT_TIME_LIMIT, PERSISTENCE_SECONDS

MARGIN = current_policy().persistence_margin_seconds
#: Seconds a stage handover may take between a call's deadline and the next stage's claim: the receipt's persistence and
#: cleanup (25 s), with 10 s for the advance and the dispatch.
HANDOVER = 35


# --- the rule ------------------------------------------------------------------------------------------------------------

def test_each_stage_minimum_is_its_median_latency_times_one_point_two():
    assert VIABLE_DEADLINE_FACTOR == 1.2 and set(STAGE_LATENCY_P50_SECONDS) == set(STAGE_REQUESTS)
    assert {stage: minimum_viable_seconds(stage) for stage in STAGE_REQUESTS} == {
        "intake": 30, "proposal": 60, "critique": 60, "evidence_review": 30, "revision": 60, "synthesis": 60, "audit": 60}
    # A stage without a median of its own takes the largest.
    assert minimum_viable_seconds("unknown") == 60
    # At the claim and just before sending, a task sends a call only with at least the larger of its own minimum call time
    # and the stage's minimum.
    assert tasks.sending_floor("intake") == MINIMUM_CALL_SECONDS == 30
    assert tasks.sending_floor("proposal") == tasks.sending_floor("synthesis") == tasks.sending_floor("audit") == 60


@settings(max_examples=300, deadline=None)
@given(reserved=st.integers(min_value=1, max_value=600), handover=st.floats(min_value=0, max_value=HANDOVER))
def test_every_minimum_fits_its_stage_timeout_and_the_final_calls_fit_the_tail(reserved, handover):
    for stage, request in STAGE_REQUESTS.items():
        # A call with its whole stage timeout, or the 90 s a run frozen before per-stage limits keeps, is always viable.
        assert minimum_viable_seconds(stage) <= min(request.timeout_seconds, LEGACY_TIMEOUT_SECONDS)
    tail = mandatory_tail_seconds("proposal", reserved)
    # Proposals' deadlines end with the tail and the margin left; the synthesis is claimed a handover later, and the audit a
    # handover after the synthesis's deadline: each still gets its minimum, so a slow meeting still sends both final calls.
    synthesis = deadline_budget_seconds("synthesis", tail + MARGIN - handover, reserved)
    assert synthesis >= minimum_viable_seconds("synthesis")
    audit = deadline_budget_seconds("audit", mandatory_tail_seconds("synthesis", reserved) + MARGIN - handover, reserved)
    assert audit >= minimum_viable_seconds("audit")


def worker_deadline(session, run, stage, remaining, monkeypatch):
    """The deadline build_request gives a call of ``stage`` with ``remaining`` active seconds left, or its denial's code."""
    monkeypatch.setattr(tasks, "remaining_active", lambda candidate: remaining)
    step = SimpleNamespace(id=f"step_{stage}", stage=stage, stage_iteration=0, role_slot_id=stage, calls=0, error_code=None, provider="openai")
    try:
        return tasks.build_request(session, run, step).timeout_seconds
    except BudgetDenied as denial:
        return str(denial)


def failed_final_call(factory, stage):
    """A meeting that ended with limitations after its ``stage`` call timed out, the call's first of two, whose finish hold
    still protects the roles after it, as a manual Retry finds it."""
    run_id = seed(factory, suffix=f"failed_{stage}")
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        advance_run(session, run)
        step = session.scalar(select(Step).where(Step.run_id == run_id))
        step.stage = step.role_slot_id = stage
        step.status, step.error_code, step.calls, step.infrastructure_claims = "failed", "timeout", 1, 1
        run.status, run.active_started_at = "completed_with_limitations", None
        hold = session.get(BudgetOperation, f"finish_{run_id}")
        hold.metadata_json = {**hold.metadata_json, "roles_remaining": ["audit"] if stage == "synthesis" else []}
    return run_id


def test_the_worker_the_automatic_retry_and_the_manual_retry_follow_one_rule(factory, monkeypatch, tmp_path):
    """A property over the remaining time, the finish reserve, the retry's wait and the capacity delay: an automatic retry
    is admitted exactly when the worker would send it after its wait and delay, a manual Retry is offered exactly when the
    worker would send it now, and whatever the worker sends gets at least its stage's minimum viable deadline."""
    running = seed(factory, suffix="rule_running")
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, running))
    terminal = {}
    for stage in ("synthesis", "audit"):
        sub = make_factory(tmp_path / f"failed_{stage}")
        terminal[stage] = (sub, failed_final_call(sub, stage))

    @settings(max_examples=250, deadline=None)
    @given(stage=st.sampled_from(["intake", "proposal", "synthesis", "audit"]), remaining=st.floats(min_value=0, max_value=700),
           reserved=st.integers(min_value=1, max_value=600), wait=st.floats(min_value=0, max_value=60),
           delay=st.floats(min_value=0, max_value=300))
    @example(stage="proposal", remaining=216.0, reserved=190, wait=0.0, delay=0.0)
    @example(stage="audit", remaining=26.0, reserved=190, wait=0.0, delay=0.0)
    @example(stage="synthesis", remaining=121.0, reserved=190, wait=0.0, delay=0.0)
    @example(stage="synthesis", remaining=150.0, reserved=100, wait=0.0, delay=0.0)
    def check(stage, remaining, reserved, wait, delay):
        minimum = minimum_viable_seconds(stage)
        with factory() as session:
            run = session.get(Run, running)
            run.configuration = {**run.configuration, "finish_policy": {**run.configuration["finish_policy"], "reserved_active_seconds": reserved}}
            later = worker_deadline(session, run, stage, remaining - wait - delay, monkeypatch)
            session.rollback()
        admitted = recovery_fits(stage=stage, remaining_seconds=remaining, wait_seconds=wait, reserved_finish_seconds=reserved,
                                 capacity_delay_seconds=delay)
        assert admitted is (not isinstance(later, str)), (stage, remaining, reserved, wait, delay, later)
        if not isinstance(later, str):
            assert later >= minimum
        if stage in terminal:
            sub, run_id = terminal[stage]
            with sub() as session:
                run = session.get(Run, run_id)
                run.configuration = {**run.configuration, "finish_policy": {**run.configuration["finish_policy"], "reserved_active_seconds": reserved}}
                now = worker_deadline(session, run, stage, remaining, monkeypatch)
                monkeypatch.setattr(policies, "remaining_active", lambda candidate: remaining)
                offered = [item.stage for item in retryable_steps(session, run)]
                session.rollback()
            assert (offered == [stage]) is (not isinstance(now, str)), (stage, remaining, reserved, now, offered)
            if offered:
                assert now >= minimum

    check()


@settings(max_examples=400, deadline=None)
@given(stage=st.sampled_from(sorted(STAGE_REQUESTS)), remaining=st.floats(min_value=-10, max_value=1_000),
       reserved=st.integers(min_value=1, max_value=600), wait=st.floats(min_value=0, max_value=200),
       delay=st.one_of(st.floats(min_value=0, max_value=500), st.just(math.inf)))
def test_a_plan_recovery_retry_is_scheduled_only_with_its_minimum_left_after_its_wait_and_delay(stage, remaining, reserved, wait, delay):
    run = SimpleNamespace(configuration={"limits": {}, "finish_policy": {"reserved_active_seconds": reserved}}, active_seconds=600 - remaining,
                          active_started_at=None)
    step = SimpleNamespace(calls=0, infrastructure_claims=0, stage=stage)
    recovery = plan_recovery(run, step, ProviderFailure("timeout", retryable=True, retry_after=wait), capacity_delay_seconds=delay)
    left = deadline_budget_seconds(stage, (600 - run.active_seconds) - wait - delay, reserved)
    assert recovery.retry is (left >= minimum_viable_seconds(stage))
    if recovery.retry:
        assert recovery.delay_seconds == wait


# --- the worker: never sent, never reserved, never counted --------------------------------------------------------------

def proposals_with(factory, monkeypatch, remaining, *, suffix):
    """A live, funded meeting whose earlier stages ran long: its three proposals are claimed with ``remaining`` seconds
    left (the audit's probe p06). Returns the run, its proposal steps and the advisers that saw every deadline."""
    allow_live_configuration(monkeypatch)
    run_id = seed(factory, suffix=suffix, config=live_configuration())
    fund(factory)
    advisers = {provider: DeadlineAdviser(provider, bound="0.30") for provider in PROVIDERS}
    drive_until(factory, advisers, run_id, "proposal")
    with factory() as session:
        proposals = list(session.scalars(select(Step.id).where(Step.run_id == run_id, Step.stage == "proposal")))
    outcomes = []
    for step_id in proposals:
        freeze_active_time(factory, run_id, remaining)
        outcomes.append(tasks.execute_step(step_id, session_factory=factory, adapter_registry=advisers))
    return run_id, proposals, advisers, outcomes


@pytest.mark.parametrize("remaining", [216.0, 223.0, 230.0, 274.9])
def test_proposals_without_a_viable_deadline_are_skipped_unsent_and_unpaid(factory, monkeypatch, remaining):
    run_id, proposals, advisers, outcomes = proposals_with(factory, monkeypatch, remaining, suffix=f"skip_{int(remaining * 10)}")
    assert outcomes == [{"status": "policy_skipped", "code": "deadline_infeasible"}] * 3
    assert not [deadline for adviser in advisers.values() for stage, deadline in adviser.deadlines if stage == "proposal"]
    with factory() as session:
        steps = list(session.scalars(select(Step).where(Step.id.in_(proposals))))
        assert {(step.status, step.error_code, step.calls, step.lease_owner) for step in steps} == {("skipped", "deadline_infeasible", 0, None)}
        operations = list(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id, BudgetOperation.kind == "model")))
        assert [operation.metadata_json["step_id"] for operation in operations if operation.metadata_json.get("step_id") in proposals] == []
        assert session.scalar(select(func.count()).select_from(Attempt).where(Attempt.step_id.in_(proposals))) == 0
        skipped = [event.payload for event in session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "step.skipped"))]
        assert sorted(item["provider"] for item in skipped if item["error_code"] == "deadline_infeasible") == sorted(PROVIDERS)
        # The stage went on and the meeting ended honestly, with no unknown exposure: only the intake was paid for.
        run = session.get(Run, run_id)
        assert (run.status, run.stop_reason) == ("failed", "insufficient_independent_proposals")
        assert not [operation.id for operation in operations if operation.status in {"reserved", "unknown"}]


@pytest.mark.parametrize("remaining, deadline", [(275.0, 60.0), (300.0, 85.0), (600.0, 240.0)])
def test_a_proposal_with_its_minimum_left_is_sent_with_what_is_left(factory, monkeypatch, remaining, deadline):
    _, proposals, advisers, outcomes = proposals_with(factory, monkeypatch, remaining, suffix=f"send_{int(remaining)}")
    assert [outcome["status"] for outcome in outcomes] == ["persisted"] * 3
    assert sorted(seconds for adviser in advisers.values() for stage, seconds in adviser.deadlines if stage == "proposal") == [deadline] * 3
    with factory() as session:
        assert {step.status for step in session.scalars(select(Step).where(Step.id.in_(proposals)))} == {"succeeded"}


@pytest.mark.parametrize("stage, remaining", [("synthesis", 121.0), ("synthesis", 179.9), ("audit", 26.0), ("audit", 84.9)])
def test_a_final_call_without_a_viable_deadline_fails_unsent_and_its_meeting_ends(factory, stage, remaining):
    run_id = seed(factory, suffix=f"final_{stage}_{int(remaining * 10)}")
    advisers = {provider: DeadlineAdviser(provider) for provider in PROVIDERS}
    step_id = drive_until(factory, advisers, run_id, stage)
    freeze_active_time(factory, run_id, remaining)
    assert tasks.execute_step(step_id, session_factory=factory, adapter_registry=advisers) == {"status": "policy_blocked", "code": "deadline_infeasible"}
    assert not [seconds for adviser in advisers.values() for seen, seconds in adviser.deadlines if seen == stage]
    with factory() as session:
        step = session.get(Step, step_id)
        run = session.get(Run, run_id)
        assert (step.status, step.error_code, step.calls) == ("failed", "deadline_infeasible", 0)
        assert session.scalar(select(func.count()).select_from(Attempt).where(Attempt.step_id == step_id)) == 0
        assert (run.status, run.stop_reason) == ("completed_with_limitations", "deadline_infeasible")
        # No Retry is offered for time that is gone, and the finish money it would have kept is released.
        assert retryable_steps(session, run) == []
        assert session.get(BudgetOperation, f"finish_{run_id}").status == "released"


def test_authorization_refuses_a_model_call_without_its_minimum_but_not_a_search(factory, monkeypatch):
    run_id = seed(factory, suffix="authorize")
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        advance_run(session, run)
        intake = session.scalar(select(Step).where(Step.run_id == run_id))
        # 240 s left: 25 s before the 190 s tail and the margin, under the intake's 30 s minimum.
        monkeypatch.setattr("round_robin.orchestration.budget.remaining_active", lambda candidate: 240)
        with pytest.raises(BudgetDenied, match="^deadline_infeasible$"):
            authorize_operation(session, run, "intake_call", "model", "0", step=intake)
        # A search is no model call and has no stage: only the finish reserve bounds it (research ends earlier on its own).
        authorize_operation(session, run, "search_call", "public_search", "0", model_call=False)
        assert session.get(BudgetOperation, "intake_call") is None and session.get(BudgetOperation, "search_call") is not None
        assert intake.calls == 0


# --- a short task yields; it never sends under the minimum -------------------------------------------------------------

@pytest.fixture
def task_clock(monkeypatch):
    """A monotonic clock the test moves: ``claim`` adds time when the claim checks eligibility, as a lock wait would, and
    ``commit`` when the authorization commits."""
    state = SimpleNamespace(now=1_000.0, claim=[], commit=[])
    monkeypatch.setattr(tasks, "time", SimpleNamespace(monotonic=lambda: state.now, sleep=lambda seconds: None))
    real_check, real_authorize = tasks.check_eligible, tasks.authorize_operation

    def check(session, run, **options):
        if not options.get("receipt") and state.claim:
            state.now += state.claim.pop(0)
        return real_check(session, run, **options)

    def authorize(*arguments, **options):
        operation = real_authorize(*arguments, **options)
        if state.commit:
            state.now += state.commit.pop(0)
        return operation

    monkeypatch.setattr(tasks, "check_eligible", check)
    monkeypatch.setattr(tasks, "authorize_operation", authorize)
    return state


TASK = MODEL_CALL_SOFT_TIME_LIMIT - PERSISTENCE_SECONDS - CLEANUP_SECONDS


def first_proposal(factory, suffix):
    run_id = seed(factory, suffix=suffix)
    advisers = {provider: DeadlineAdviser(provider) for provider in PROVIDERS}
    return run_id, drive_until(factory, advisers, run_id, "proposal"), advisers


@pytest.mark.parametrize("left, sent", [(45.0, False), (59.9, False), (60.0, True)])
def test_a_proposal_claimed_with_less_than_its_minimum_of_task_time_yields_to_a_fresh_task(factory, task_clock, left, sent):
    run_id, step_id, advisers = first_proposal(factory, f"claim_{int(left * 10)}")
    task_clock.claim.append(TASK - left)
    outcome = tasks.execute_step(step_id, session_factory=factory, adapter_registry=advisers)
    proposals = [seconds for adviser in advisers.values() for stage, seconds in adviser.deadlines if stage == "proposal"]
    with factory() as session:
        step = session.get(Step, step_id)
        attempts = session.scalar(select(func.count()).select_from(Attempt).where(Attempt.step_id == step_id))
    if sent:
        assert outcome["status"] == "persisted" and proposals == [left] and step.status == "succeeded"
    else:
        # Nothing authorized or sent; the step waits for a fresh task with its full time, which sends it.
        assert outcome == {"status": "task_time_wait"} and not proposals and attempts == 0 and (step.status, step.calls) == ("pending", 0)
        assert tasks.execute_step(step_id, session_factory=factory, adapter_registry=advisers)["status"] == "persisted"
        assert [seconds for adviser in advisers.values() for stage, seconds in adviser.deadlines if stage == "proposal"] == [240.0]


@pytest.mark.parametrize("left, sent", [(50.0, False), (60.0, True)])
def test_a_proposal_whose_commit_left_less_than_its_minimum_is_not_sent(factory, task_clock, left, sent):
    run_id, step_id, advisers = first_proposal(factory, f"commit_{int(left)}")
    task_clock.claim.append(TASK - 100)
    task_clock.commit.append(100 - left)
    assert tasks.execute_step(step_id, session_factory=factory, adapter_registry=advisers)["status"] == "persisted"
    proposals = [seconds for adviser in advisers.values() for stage, seconds in adviser.deadlines if stage == "proposal"]
    with factory() as session:
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
    if sent:
        assert proposals == [left] and attempt.status == "succeeded"
    else:
        assert not proposals
        assert (attempt.status, attempt.usage_certainty, attempt.response_json["error_code"]) == ("failed", "proven_not_sent", "task_time_exhausted")


# --- a manual Retry is offered only when it fits, and then sent with a viable deadline -----------------------------------

def test_a_manual_retry_offered_with_its_minimum_left_is_sent_with_it_and_completes(factory, tmp_path, monkeypatch):
    """The audit runs out its 240 s with 326.5 s left, leaving 86.5 s: too little for the automatic retry after its 2.5 s
    wait, enough for the owner's Retry, which is sent at once with 61.5 s and completes the meeting."""
    from round_robin.orchestration import admission, budget
    run_id = seed(factory, suffix="manual_positive")
    advisers = {provider: DeadlineAdviser(provider, factory=factory, run_id=run_id, runs_out="audit") for provider in PROVIDERS}
    step_id = drive_until(factory, advisers, run_id, "audit")
    freeze_active_time(factory, run_id, 326.5)
    tasks.execute_step(step_id, session_factory=factory, adapter_registry=advisers)
    drain(factory, advisers)
    with factory() as session:
        run = session.get(Run, run_id)
        assert run.status == "completed_with_limitations" and session.get(Step, step_id).error_code == "timeout"
        assert [item.stage for item in retryable_steps(session, run)] == ["audit"]
        version = run.version
    with api_client(factory, tmp_path) as client:
        response = client.post(f"/api/runs/{run_id}/retries", json={"command_id": str(uuid4()), "expected_run_version": version, "stage": "audit"})
    assert response.status_code == 200, response.text
    # One instant for the active clock from the retry's admission to its send, so the deadline the retry is sent with does
    # not depend on how long the machine takes between the two.
    instant, real = [], budget.utcnow
    def held():
        if not instant:
            instant.append(real())
        return instant[0]
    monkeypatch.setattr(admission, "utcnow", held)
    monkeypatch.setattr(budget, "utcnow", held)
    drain(factory, advisers)
    audits = [seconds for adviser in advisers.values() for stage, seconds in adviser.deadlines if stage == "audit"]
    with factory() as session:
        run = session.get(Run, run_id)
    assert len(audits) == 2 and audits[0] == 240.0 and audits[1] == 61.5 >= minimum_viable_seconds("audit")
    assert (run.status, run.stop_reason) == ("completed", "protocol_complete")


# --- research and configuration ------------------------------------------------------------------------------------------

@settings(max_examples=400, deadline=None)
@given(remaining=st.floats(min_value=0, max_value=700), reserved=st.integers(min_value=1, max_value=600), current=st.booleans())
def test_research_ends_while_the_proposals_can_still_get_their_minimum(monkeypatch_session, remaining, reserved, current):
    configuration = {"finish_policy": {"reserved_active_seconds": reserved}, **({"discussion_policy": {"version": "current"}} if current else {})}
    run = SimpleNamespace(configuration=configuration)
    monkeypatch_session.setattr(research, "remaining_active", lambda candidate: remaining)
    available = research.research_seconds_available(run)
    assert 0 <= available <= 70
    if available > 0 and current:
        assert deadline_budget_seconds("proposal", remaining - available, reserved) >= minimum_viable_seconds("proposal")


@pytest.fixture(scope="module")
def monkeypatch_session():
    patch = pytest.MonkeyPatch()
    yield patch
    patch.undo()


@settings(max_examples=300, deadline=None)
@given(reserved=st.integers(min_value=1, max_value=600), active=st.integers(min_value=1, max_value=600))
def test_every_accepted_operator_file_leaves_intake_and_the_proposals_their_minimums(reserved, active):
    configuration = synthetic_configuration()
    configuration["limits"]["active_seconds"] = active
    configuration["finish_policy"]["reserved_active_seconds"] = reserved
    try:
        ProviderConfiguration.model_validate(configuration)
    except ValueError:
        assert active < minimum_active_seconds(reserved) or reserved > active
        return
    # Accepted: even after an intake that used its whole timeout, the proposals get more than their minimum.
    assert deadline_budget_seconds("intake", active, reserved) >= minimum_viable_seconds("intake")
    after_intake = active - STAGE_REQUESTS["intake"].timeout_seconds
    assert deadline_budget_seconds("proposal", after_intake, reserved) >= minimum_viable_seconds("proposal")


def test_a_short_operator_budget_is_refused_with_the_active_time_rule():
    configuration = synthetic_configuration()
    configuration["limits"]["active_seconds"] = 250
    with pytest.raises(ValueError, match="Active time must hold intake and the proposals"):
        ProviderConfiguration.model_validate(configuration)
