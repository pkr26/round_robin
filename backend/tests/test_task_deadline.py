"""The model-call deadline counts the task's own time, and an interrupted call keeps its request ID (docs-eng-failure-ops-7).

FAILURE_HANDLING.md "Ordinary model-call deadline": the least of the stage's timeout, the run's remaining active time
less its tail, and the task's remaining soft time less 20 seconds of persistence and 5 of cleanup; with too little left,
yield without sending. The registered check is
backend/tests/register/test_register_runtime.py::test_a_late_task_shortens_or_yields_its_call_and_an_interrupted_call_keeps_its_request_id;
these tests cover acceptance (3) and (5) of the audit's fix #7 in more cases. A fake monotonic clock stands in for the
time a claim takes, so nothing here sleeps.

A call may now outlast the 150-second lease it holds (stage timeouts reach 240 seconds), so the last part holds the
lease's rules (FAILURE_HANDLING.md "Ordinary worker execution"; docs/adr/0007): the lease runs from the authorization,
and the heartbeat renews it while the call is in flight, through a deployment pause, a database error or a refused
beat, until the step is no longer the worker's. There a simulated wall clock stands in for the time a call takes, and
the worker's own heartbeat loop beats in it.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import time
from types import SimpleNamespace

from celery.exceptions import SoftTimeLimitExceeded
import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError, SQLAlchemyError

import round_robin.database.models as models
from round_robin.database.models import Attempt, BudgetOperation, Meeting, Outbox, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.dispatcher import service
from round_robin.operations.durability import mark_failure
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import BudgetDenied, aware
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import MAX_STAGE_TIMEOUT_SECONDS, STAGE_REQUESTS
from round_robin.providers.http import HTTPProvider
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker import tasks
from round_robin.worker.app import (CLEANUP_SECONDS, MINIMUM_CALL_SECONDS, MODEL_CALL_SOFT_TIME_LIMIT, MODEL_CALL_TIME_LIMIT, ORDINARY_SOFT_TIME_LIMIT,
                                    ORDINARY_TIME_LIMIT, PERSISTENCE_SECONDS, PRE_CALL_ALLOWANCE_SECONDS, VISIBILITY_TIMEOUT, WORKER_LOCK_TIMEOUT_SECONDS,
                                    celery_app)

from backend.tests.test_orchestration import drain, seed

pytest_plugins = ("backend.tests.test_orchestration",)

PROVIDERS = ("openai", "anthropic", "google")
MARGIN = PERSISTENCE_SECONDS + CLEANUP_SECONDS


class Recorder(SimulatedProvider):
    def __init__(self, provider):
        super().__init__(provider)
        self.timeouts = []

    def generate(self, request):
        self.timeouts.append(request.timeout_seconds)
        return super().generate(request)


@pytest.fixture
def clock(monkeypatch):
    """A monotonic clock the test moves; claim_delay adds time when the claim checks eligibility, as a lock wait would."""
    state = SimpleNamespace(now=1_000.0, claim_delay=[], commit_delay=[])
    monkeypatch.setattr(tasks, "time", SimpleNamespace(monotonic=lambda: state.now, sleep=time.sleep))
    real_check, real_authorize = tasks.check_eligible, tasks.authorize_operation

    def check(session, run, **options):
        if not options.get("receipt") and state.claim_delay:
            state.now += state.claim_delay.pop(0)
        return real_check(session, run, **options)

    def authorize(*arguments, **options):
        operation = real_authorize(*arguments, **options)
        if state.commit_delay:
            state.now += state.commit_delay.pop(0)
        return operation

    monkeypatch.setattr(tasks, "check_eligible", check)
    monkeypatch.setattr(tasks, "authorize_operation", authorize)
    return state


def intake_step(factory, suffix, config=None):
    run_id = seed(factory, suffix=suffix, config=config)
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
    with factory() as session:
        return run_id, session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))


# --- (3) the task envelope ----------------------------------------------------------------------------------------------

def test_worker_limits_hold_the_longest_stage_call_and_its_receipt():
    # stage timeout < soft limit < hard limit < visibility timeout, derived from the largest stage timeout.
    assert max(item.timeout_seconds for item in STAGE_REQUESTS.values()) == MAX_STAGE_TIMEOUT_SECONDS
    assert MAX_STAGE_TIMEOUT_SECONDS < MODEL_CALL_SOFT_TIME_LIMIT < MODEL_CALL_TIME_LIMIT < VISIBILITY_TIMEOUT
    assert MODEL_CALL_SOFT_TIME_LIMIT == MAX_STAGE_TIMEOUT_SECONDS + PRE_CALL_ALLOWANCE_SECONDS + MARGIN
    # The plan's Phase-0 envelope (IMPROVEMENT_PLAN 4.5): 420 s soft, 450 s hard, 1,800 s visibility.
    assert (MODEL_CALL_SOFT_TIME_LIMIT, MODEL_CALL_TIME_LIMIT, VISIBILITY_TIMEOUT) == (420, 450, 1800)
    # After a soft-limit interrupt the hard limit still leaves the receipt its persistence and cleanup.
    assert MODEL_CALL_TIME_LIMIT - MODEL_CALL_SOFT_TIME_LIMIT >= MARGIN
    # The app's limits are the model-call envelope, which the model-call task also states; advance and finalize keep the
    # short envelope; Redis redelivers no task before every task's hard limit.
    assert (celery_app.conf.task_soft_time_limit, celery_app.conf.task_time_limit) == (MODEL_CALL_SOFT_TIME_LIMIT, MODEL_CALL_TIME_LIMIT)
    assert (tasks.execute_task.soft_time_limit, tasks.execute_task.time_limit) == (MODEL_CALL_SOFT_TIME_LIMIT, MODEL_CALL_TIME_LIMIT)
    for task in (tasks.advance_task, tasks.finalize_task):
        assert (task.soft_time_limit, task.time_limit) == (ORDINARY_SOFT_TIME_LIMIT, ORDINARY_TIME_LIMIT)
    assert celery_app.conf.broker_transport_options["visibility_timeout"] == VISIBILITY_TIMEOUT > max(MODEL_CALL_TIME_LIMIT, ORDINARY_TIME_LIMIT)
    assert 1 <= WORKER_LOCK_TIMEOUT_SECONDS * 3 < PERSISTENCE_SECONDS


# --- (5) the deadline counts the task's own time ------------------------------------------------------------------------

@pytest.mark.parametrize("spent", [0, 30, 200, MODEL_CALL_SOFT_TIME_LIMIT - MARGIN - 60, MODEL_CALL_SOFT_TIME_LIMIT - MARGIN - MINIMUM_CALL_SECONDS])
def test_deadline_subtracts_elapsed_task_time(factory, clock, spent):
    _, step_id = intake_step(factory, f"spent_{spent}")
    clock.claim_delay.append(spent)
    registry = {provider: Recorder(provider) for provider in PROVIDERS}
    assert tasks.execute_step(step_id, session_factory=factory, adapter_registry=registry)["status"] == "persisted"
    (handed,) = registry["openai"].timeouts
    assert handed <= MODEL_CALL_SOFT_TIME_LIMIT - spent - MARGIN
    assert handed == min(STAGE_REQUESTS["intake"].timeout_seconds, MODEL_CALL_SOFT_TIME_LIMIT - spent - MARGIN)


@pytest.mark.parametrize("left", [MINIMUM_CALL_SECONDS - 0.5, 10, 0, -5])
def test_with_no_usable_time_left_nothing_is_authorized_or_sent_and_a_fresh_task_sends_it(factory, clock, left):
    run_id, step_id = intake_step(factory, f"left_{int(left * 10)}")
    clock.claim_delay.append(MODEL_CALL_SOFT_TIME_LIMIT - MARGIN - left)
    registry = {provider: Recorder(provider) for provider in PROVIDERS}
    assert tasks.execute_step(step_id, session_factory=factory, adapter_registry=registry) == {"status": "task_time_wait"}
    with factory() as session:
        step = session.get(Step, step_id)
        assert session.scalar(select(func.count()).select_from(Attempt).where(Attempt.run_id == run_id)) == 0
        assert session.scalar(select(func.count()).select_from(BudgetOperation).where(BudgetOperation.run_id == run_id, BudgetOperation.kind == "model")) == 0
        queued = session.scalar(select(func.count()).select_from(Outbox).where(Outbox.step_id == step_id, Outbox.kind == "execute", Outbox.status == "pending"))
    assert not registry["openai"].timeouts and (step.status, step.calls, step.lease_owner) == ("pending", 0, None) and queued >= 1
    # The claim stays counted, so a step that can never be claimed in time still ends at its claim limit.
    assert step.infrastructure_claims == 1
    # A fresh task, with its own full time, sends it.
    assert tasks.execute_step(step_id, session_factory=factory, adapter_registry=registry)["status"] == "persisted"
    assert registry["openai"].timeouts == [STAGE_REQUESTS["intake"].timeout_seconds]


def test_a_slow_commit_after_the_claim_still_comes_off_the_call(factory, clock):
    _, step_id = intake_step(factory, "slow_commit")
    clock.claim_delay.append(MODEL_CALL_SOFT_TIME_LIMIT - MARGIN - 100)
    clock.commit_delay.append(40)
    registry = {provider: Recorder(provider) for provider in PROVIDERS}
    tasks.execute_step(step_id, session_factory=factory, adapter_registry=registry)
    assert registry["openai"].timeouts == [60]


def test_a_commit_that_used_the_rest_of_the_task_sends_nothing_and_settles_as_not_sent(factory, clock):
    run_id, step_id = intake_step(factory, "commit_used_all")
    clock.claim_delay.append(MODEL_CALL_SOFT_TIME_LIMIT - MARGIN - 100)
    clock.commit_delay.append(100)
    registry = {provider: Recorder(provider) for provider in PROVIDERS}
    assert tasks.execute_step(step_id, session_factory=factory, adapter_registry=registry)["status"] == "persisted"
    with factory() as session:
        attempt = session.scalar(select(Attempt).where(Attempt.run_id == run_id))
        step = session.get(Step, step_id)
    assert not registry["openai"].timeouts
    assert (attempt.status, attempt.usage_certainty, attempt.response_json["error_code"]) == ("failed", "proven_not_sent", "task_time_exhausted")
    assert step.status == "pending" and step.error_code == "task_time_exhausted"


@pytest.mark.parametrize("left, sent", [(20, False), (MINIMUM_CALL_SECONDS - 0.5, False), (MINIMUM_CALL_SECONDS, True)])
def test_a_commit_that_leaves_less_than_the_minimum_call_time_sends_nothing(factory, clock, left, sent):
    # The time check just before sending applies the same 30-second minimum as the claim's (FAILURE_HANDLING.md "Ordinary
    # model-call deadline"): a call that could use only the last seconds of the task is not sent.
    run_id, step_id = intake_step(factory, f"pre_send_{int(left * 10)}")
    clock.claim_delay.append(MODEL_CALL_SOFT_TIME_LIMIT - MARGIN - 100)
    clock.commit_delay.append(100 - left)
    registry = {provider: Recorder(provider) for provider in PROVIDERS}
    assert tasks.execute_step(step_id, session_factory=factory, adapter_registry=registry)["status"] == "persisted"
    with factory() as session:
        attempt = session.scalar(select(Attempt).where(Attempt.run_id == run_id))
    if sent:
        assert registry["openai"].timeouts == [left] and attempt.status == "succeeded"
    else:
        assert registry["openai"].timeouts == [], f"a call with {left} s of the task left was sent"
        assert (attempt.status, attempt.usage_certainty, attempt.response_json["error_code"]) == ("failed", "proven_not_sent", "task_time_exhausted")


# --- (5) a soft-limit interrupt inside generate keeps the request ID ------------------------------------------------------

class InterruptedBody(httpx.SyncByteStream):
    """Headers arrived; then the body is interrupted (the verifier's verify_f7_deadline_identity.py)."""

    def __init__(self, error):
        self.error = error

    def __iter__(self):
        yield b'{"id": "resp_partial", "output": ['
        raise self.error


def adapter_configuration(provider):
    return {"mode": "live", "funded": True, "models": {provider: "operator-pinned"}, "anthropic_api_version": "2026-10-21",
            "capabilities": {provider: {"structured_text": True, "context_window_tokens": 400000}},
            "pricing": {provider: {"version": "synthetic-prices", "input_usd_per_million": "2", "output_usd_per_million": "10",
                                   "billable_output_bound_tokens": 8192, "reasoning_exposure_bounded": True}}}


def live_run(factory, monkeypatch, suffix):
    """A funded live run, with only the operator provider-file check skipped, as the suite's live tests do."""
    from round_robin.api.preflight import run_configuration
    from round_robin.configuration import Settings
    from round_robin.database.services import lock_policies
    from round_robin.orchestration import configuration
    real = configuration.verify_frozen_configuration
    monkeypatch.setattr(configuration, "verify_frozen_configuration", lambda run, **options: None if run.configuration.get("mode") == "live" else real(run, **options))
    live = {**run_configuration(Settings(), "simulated"), "mode": "live", "funded": True}
    run_id = seed(factory, suffix=suffix, config=live)
    with factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked, policy.limit_usd = False, "10"
            policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
    with factory() as session:
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))
    assert step_id is not None
    return step_id


@pytest.mark.parametrize("interrupt", ["soft_time_limit", "read_timeout"])
def test_soft_limit_inside_generate_keeps_request_id(factory, monkeypatch, tmp_path, interrupt):
    step_id = live_run(factory, monkeypatch, interrupt)
    error = SoftTimeLimitExceeded() if interrupt == "soft_time_limit" else httpx.ReadTimeout("read timed out")

    def handler(request):
        return httpx.Response(200, headers={"x-request-id": "req_seen_in_headers"}, stream=InterruptedBody(error))

    registry = {provider: HTTPProvider(provider, adapter_configuration(provider), transport=httpx.MockTransport(handler), api_key="synthetic-key") for provider in PROVIDERS}
    assert tasks.execute_step(step_id, session_factory=factory, adapter_registry=registry)["status"] == "persisted"
    with factory() as session:
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
        operation = session.get(BudgetOperation, attempt.id)
    code = "unclassified_provider_failure" if interrupt == "soft_time_limit" else "timeout"
    assert (attempt.status, attempt.usage_certainty, attempt.response_json["error_code"], operation.status) == ("unknown", "unknown", code, "unknown")
    assert attempt.provider_request_id == "req_seen_in_headers"
    # With the identity kept, the operator can settle the attempt from the provider's own receipt (OPERATIONS.md).
    from round_robin.operations.recovery import reconcile
    receipt = tmp_path / f"{interrupt}-receipt.json"
    receipt.write_text(json.dumps({"operation_id": attempt.id, "final": True, "provider": "openai", "provider_request_id": "req_seen_in_headers",
                                   "usage_evidence": {"input_tokens": 10, "output_tokens": 10}, "reported_usd": "0.0002"}))
    assert reconcile(factory, attempt.id, provider_receipt=receipt)["status"] == "settled"


def test_an_interrupt_before_any_response_carries_no_request_id(factory, monkeypatch):
    step_id = live_run(factory, monkeypatch, "before_headers")

    def handler(request):
        raise SoftTimeLimitExceeded()

    registry = {provider: HTTPProvider(provider, adapter_configuration(provider), transport=httpx.MockTransport(handler), api_key="synthetic-key") for provider in PROVIDERS}
    tasks.execute_step(step_id, session_factory=factory, adapter_registry=registry)
    with factory() as session:
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
    assert (attempt.status, attempt.provider_request_id, attempt.response_json["error_code"]) == ("unknown", None, "unclassified_provider_failure")


def test_a_worker_session_bounds_its_lock_waits_only_on_postgresql(factory):
    from round_robin.database.session import bound_lock_waits
    statements = []
    with factory() as session, session.begin():
        from sqlalchemy import event
        engine = session.get_bind()

        def record(connection, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(engine, "before_cursor_execute", record)
        try:
            bound_lock_waits(session, WORKER_LOCK_TIMEOUT_SECONDS)
        finally:
            event.remove(engine, "before_cursor_execute", record)
    assert not any("lock_timeout" in statement for statement in statements)
    for invalid in (0, 3601, 1.5, True):
        with pytest.raises(ValueError):
            with factory() as session, session.begin():
                bound_lock_waits(session, invalid)
    postgres = SimpleNamespace(get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="postgresql")), execute=lambda statement: statements.append(str(statement)))
    bound_lock_waits(postgres, WORKER_LOCK_TIMEOUT_SECONDS)
    assert statements[-1] == f"SET LOCAL lock_timeout = '{WORKER_LOCK_TIMEOUT_SECONDS}s'"


# --- the lease of a call longer than it: renewed while the call is in flight, from its authorization --------------------

#: The lease and the heartbeat interval, as literals: worker/tasks.py LEASE_SECONDS and HEARTBEAT_SECONDS.
LEASE, BEAT = 150, 10
#: A proposal call that outlasts the lease (a proposal's stage timeout is 240 seconds).
LONG_CALL = 200


@pytest.fixture
def wall_clock(monkeypatch):
    """Simulated wall time for the runtime: round_robin.database.models.utcnow, which every lease, deadline and active
    clock reads, follows ``now`` (as tier0/harness.py _ClockDateTime does). Only this test sees it."""
    state = SimpleNamespace(now=datetime.now(timezone.utc))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return state.now.astimezone(tz) if tz is not None else state.now.astimezone(timezone.utc).replace(tzinfo=None)

    monkeypatch.setattr(models, "datetime", Clock)
    return state


class SimulatedCall:
    """The heartbeat's stop event while a call takes ``seconds`` of simulated time: each wait moves the wall clock by the
    interval asked for, runs the test's events for that moment, then lets the beat that follows run."""

    def __init__(self, clock, seconds, events):
        self.clock, self.left, self.events, self.elapsed = clock, seconds, events, 0

    def wait(self, seconds):
        if self.left <= 0:
            return True
        self.clock.now += timedelta(seconds=seconds)
        self.left -= seconds
        self.elapsed += seconds
        self.events(self.elapsed)
        return False


def set_deployment(factory, **flags):
    with factory.begin() as session:
        deployment, _ = lock_policies(session, "owner_test")
        deployment.metadata_json = {**deployment.metadata_json, **flags}


def kept_result(factory, step_id):
    """The step, its attempt and its ledger row after the meeting, and whether the paid answer was kept."""
    with factory() as session:
        step = session.get(Step, step_id)
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id).order_by(Attempt.authorized_at).limit(1))
        ledger = session.get(BudgetOperation, attempt.id)
    kept = (step.status, step.error_code) == ("succeeded", None) and attempt.status == "succeeded" and attempt.response_json == step.result_json
    return kept and ledger.status == "settled", (step.status, step.error_code), (attempt.status, ledger.status)


@pytest.mark.parametrize("fault", ["pause", "database_error", "refused_beat"])
def test_a_call_longer_than_the_lease_keeps_its_result_through_a_pause_or_a_missed_beat(factory, wall_clock, monkeypatch, fault):
    """A 200-second proposal call with the worker's own heartbeat loop beating every 10 simulated seconds. At 10 s a
    deployment pause lands (lifted at 190 s), or one beat fails on the database, or one beat is refused by a denial that
    has cleared by the next; the reconciler runs at 160 s, past the lease the call was authorized with. The paid answer is
    kept, as a pause and a missed beat never cost a call already sent its result (docs/adr/0004, 0006, 0007)."""
    armed, beats, state = {"database": False, "refusal": False}, [], {}
    real_lock, real_check, real_extend = tasks.lock_work_run, tasks.check_eligible, tasks._extend_lease

    def lock(session, run_id):
        if armed["database"]:
            armed["database"] = False
            raise OperationalError("SELECT 1", {}, Exception("the database was briefly unavailable"))
        return real_lock(session, run_id)

    def check(session, run, **options):
        if armed["refusal"]:
            # A denial that clears by the next beat: the operator file read mid-replacement (configuration.py).
            armed["refusal"] = False
            raise BudgetDenied("frozen_configuration_unavailable")
        return real_check(session, run, **options)

    def extend(step_id, token, session_factory):
        beats.append(real_extend(step_id, token, session_factory))
        return beats[-1]

    monkeypatch.setattr(tasks, "lock_work_run", lock)
    monkeypatch.setattr(tasks, "check_eligible", check)
    monkeypatch.setattr(tasks, "_extend_lease", extend)

    def events(elapsed):
        if elapsed == BEAT:
            if fault == "pause":
                set_deployment(factory, dispatch_locked=True)
            else:
                armed["database" if fault == "database_error" else "refusal"] = True
        if elapsed == 160:
            service.reconcile_once(session_factory=factory)
            with factory() as session:
                step = session.get(Step, state["step"])
                state["after_reconcile"] = (step.status, step.error_code)
        if elapsed == 190 and fault == "pause":
            set_deployment(factory, dispatch_locked=False)

    class LongCall(SimulatedProvider):
        def generate(self, request):
            if request.stage == "proposal" and "step" not in state:
                state["step"] = request.step_id
                with factory() as session:
                    token = session.get(Step, request.step_id).lease_owner
                call = SimulatedCall(wall_clock, LONG_CALL, events)
                tasks._heartbeat(request.step_id, token, factory, call)
                state["heartbeat_ran_to_the_end"] = call.left <= 0
                while not call.wait(BEAT):
                    pass
            return super().generate(request)

    seed(factory, suffix=f"long_{fault}")
    drain(factory, {provider: LongCall(provider) for provider in PROVIDERS}, ceiling=60)
    kept, step, attempt = kept_result(factory, state["step"])
    assert kept, f"the paid answer of a call longer than the lease was discarded after a {fault}: step {step}, attempt {attempt}, beats {beats}"
    assert state["after_reconcile"] == ("authorized", None) and state["heartbeat_ran_to_the_end"] is True
    # Every beat but the faulted one renewed the lease, those during the pause included; the faulted one renewed nothing.
    assert beats == ([True] * (LONG_CALL // BEAT) if fault == "pause" else [None] + [True] * (LONG_CALL // BEAT - 1))


#: Each case of one beat: a pause the receipt ignores (renewed); a denial the receipt would meet too, or a database error
#: (not renewed, the heartbeat goes on); the step no longer this worker's (not renewed, the heartbeat ends).
PAUSED = ("dispatch_locked", "restore_quarantine", "durability_marker")
REFUSED = ("epoch_changed", "meeting_deleted")
LOST = ("step_gone", "other_token", "not_authorized", "run_not_running")


@pytest.mark.parametrize("case", [*PAUSED, "database_error", *REFUSED, *LOST])
def test_a_beat_renews_the_lease_only_while_it_proves_what_the_receipt_will_need(factory, tmp_path, monkeypatch, case):
    factory.configure(info={"artifact_directory": tmp_path / "artifacts", "durability_control_directory": tmp_path / "control"})
    run_id, step_id = intake_step(factory, case)
    lease = utcnow() + timedelta(seconds=30)
    with factory.begin() as session:
        step = session.get(Step, step_id)
        step.status, step.lease_owner, step.lease_expires_at = "authorized", "lease_beat", lease
        run = session.get(Run, run_id)
        if case == "other_token":
            step.lease_owner = "lease_other"
        elif case == "not_authorized":
            step.status = "pending"
        elif case == "run_not_running":
            run.status = "cancel_requested"
        elif case == "meeting_deleted":
            session.get(Meeting, run.meeting_id).deleted_at = utcnow()
    if case in {"dispatch_locked", "restore_quarantine"}:
        set_deployment(factory, **{case: True})
    elif case == "durability_marker":
        class DatabaseDown:
            def begin(self):
                raise SQLAlchemyError("the gate's database flags could not be recorded")

        assert mark_failure(DatabaseDown(), "artifact_storage_failed", artifact_directory=tmp_path / "artifacts", control_directory=tmp_path / "control")
    elif case == "epoch_changed":
        set_deployment(factory, deployment_epoch="epoch_after_restore")
    failing = {"left": 1 if case == "database_error" else 0}
    real_lock = tasks.lock_work_run

    def lock(session, run_id):
        if failing["left"]:
            failing["left"] -= 1
            raise OperationalError("SELECT 1", {}, Exception("the database was briefly unavailable"))
        return real_lock(session, run_id)

    monkeypatch.setattr(tasks, "lock_work_run", lock)
    beats, real_extend = [], tasks._extend_lease

    def extend(*arguments):
        beats.append(real_extend(*arguments))
        return beats[-1]

    monkeypatch.setattr(tasks, "_extend_lease", extend)

    class ThreeBeats:
        waits = 0

        def wait(self, seconds):
            assert seconds == BEAT
            self.waits += 1
            return self.waits > 3

    stop = ThreeBeats()
    tasks._heartbeat("step_gone" if case == "step_gone" else step_id, "lease_beat", factory, stop)
    with factory() as session:
        expires = aware(session.get(Step, step_id).lease_expires_at)
    if case in PAUSED:
        assert beats == [True, True, True] and expires > lease, f"a beat during a deployment pause ({case}) did not renew the lease: {beats}"
    elif case == "database_error":
        assert beats == [None, True, True] and expires > lease, f"one failed beat ended the heartbeat: {beats}"
    elif case in REFUSED:
        assert beats == [None, None, None] and expires == lease, f"a beat the receipt would refuse ({case}): {beats}"
    else:
        assert beats == [False] and stop.waits == 1 and expires == lease, f"the heartbeat went on for a step that is not its worker's ({case}): {beats}"


def test_the_lease_runs_from_the_authorization_not_the_claim(factory, wall_clock, monkeypatch):
    """A claim whose packet, checks and database waits take 140 seconds still authorizes its call with the whole lease, so
    the reconciler 20 seconds into the call (160 seconds after the claim) does not take the step from its worker."""
    _, step_id = intake_step(factory, "slow_claim")
    real_authorize = tasks.authorize_operation

    def slow(*arguments, **options):
        operation = real_authorize(*arguments, **options)
        wall_clock.now += timedelta(seconds=140)
        return operation

    monkeypatch.setattr(tasks, "authorize_operation", slow)
    seen = {}

    class Reconciled(SimulatedProvider):
        def generate(self, request):
            with factory() as session:
                seen["lease_left"] = (aware(session.get(Step, request.step_id).lease_expires_at) - utcnow()).total_seconds()
            wall_clock.now += timedelta(seconds=20)
            service.reconcile_once(session_factory=factory)
            with factory() as session:
                step = session.get(Step, request.step_id)
                seen["after_reconcile"] = (step.status, step.error_code)
            return super().generate(request)

    registry = {provider: Reconciled(provider) for provider in PROVIDERS}
    outcome = tasks.execute_step(step_id, session_factory=factory, adapter_registry=registry)
    assert seen["lease_left"] >= LEASE, f"the call was authorized with {seen['lease_left']:.0f} s of its lease left after a 140-second claim"
    assert seen["after_reconcile"] == ("authorized", None)
    kept, step, attempt = kept_result(factory, step_id)
    assert outcome["status"] == "persisted" and kept, (outcome, step, attempt)
