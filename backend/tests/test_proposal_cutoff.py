"""The proposal cutoff never skips a sent proposal, and a run's own calls in flight are never its capacity delay.

Fix #13 (orchestration-control-2, with its merged duplicates cost-latency-economics-4 and worker-dispatch-4;
docs/adr/0009). advance_run applies the mandatory-finish cutoff on every dispatcher pass and after every saved proposal.
Its capacity delay was the longest lease of any authorized text call in the deployment, the run's own sibling proposals
included, whose leases the heartbeat renews to 150 seconds ahead. So whenever proposals were in flight the cutoff fired
at about 365 s left instead of 215 s, and it skipped pending, claimed and already sent proposals alike, with no quorum
check: the meeting failed after paying for its proposals, and their late results were thrown away. These tests hold the
corrected rules through the real worker, heartbeat beat and dispatcher (acceptance 1 and 2, and the audit's probes R1 and
W1); as properties over the cutoff's decision, over the states a proposal stage can hold and over randomized simulated
meetings whose calls overlap (acceptance 3: IMPROVEMENT_PLAN A2.1, no authorized step is ever skipped); and for the
operator's configuration, whose active time must hold the stage timeouts and the mandatory tail (acceptance 4).
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
import json
import math
from pathlib import Path
import shutil
import tempfile
import threading
import time

from fastapi import HTTPException
from hypothesis import HealthCheck, example, given, settings, strategies as st
from pydantic import ValidationError
import pytest
from sqlalchemy import event, func, inspect, select, text

from backend.tests.hang_guard import HANG_GUARD_SECONDS
from backend.tests.register.register_support import PROVIDERS, drain, elapse_retry_wait, factory, make_factory, seed  # noqa: F401 - factory is a fixture
from backend.tests.test_provider_configuration import synthetic_configuration
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, Run, Step, utcnow
from round_robin.database.services import new_id
from round_robin.dispatcher.service import reconcile_once
from round_robin.orchestration import admission, controller
from round_robin.orchestration.admission import TERMINAL, capacity_delay_seconds, lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.orchestration.protocol import UNSENT_STATUSES, current_policy, mandatory_tail_seconds, minimum_active_seconds, unsent_proposals_cut
from round_robin.providers.base import STAGE_REQUESTS, ProviderFailure
from round_robin.providers.simulated import SimulatedProvider
from round_robin.schemas.preflight import FinishPolicy, Limits
from round_robin.schemas.provider_configuration import ProviderConfiguration
from round_robin.worker import tasks
from round_robin.worker.tasks import execute_step

LIMIT, TAIL = 600, 190
#: The persistence margin and the proposal quorum of the protocol version a new run pins.
MARGIN = current_policy().persistence_margin_seconds
QUORUM = current_policy().profiles["independent_review"].minimum_proposals
#: The cutoff with no capacity delay: the mandatory tail and the persistence margin.
UNDELAYED = TAIL + MARGIN
#: The lease the worker sets at authorization and the heartbeat renews (worker/tasks.py LEASE_SECONDS).
LEASE = tasks.LEASE_SECONDS


# --- arrangement -------------------------------------------------------------------------------------------------------

def configuration(*, limit=LIMIT, tail=TAIL) -> dict:
    frozen = run_configuration(Settings(), "simulated")
    frozen["limits"] = {**frozen["limits"], "active_seconds": limit}
    frozen["finish_policy"] = {**frozen["finish_policy"], "reserved_active_seconds": tail}
    return frozen


def to_proposals(factory, *, suffix="one", limit=LIMIT, tail=TAIL) -> str:
    """A simulated meeting, admitted, with its intake saved and its three proposals pending; returns its run ID."""
    run_id = seed(factory, suffix=suffix, config=configuration(limit=limit, tail=tail))
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
    with factory() as session:
        (intake,) = session.scalars(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))
    execute_step(intake, session_factory=factory, adapter_registry={provider: SimulatedProvider(provider) for provider in PROVIDERS})
    assert proposals(factory, run_id) == {provider: ("pending", None) for provider in PROVIDERS}
    return run_id


def proposals(factory, run_id) -> dict:
    with factory() as session:
        return {step.provider: (step.status, step.error_code) for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal"))}


def freeze_remaining(factory, run_id, remaining) -> None:
    """Leave exactly ``remaining`` seconds of the run's active time, its clock stopped so that every check sees the same."""
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        run.active_seconds, run.active_started_at = float(run.configuration["limits"]["active_seconds"] - remaining), None


def dispatcher_pass(factory, run_id) -> None:
    """One pass of the real reconciler: for a running run it ends with advance_run, which applies the cutoff."""
    reconcile_once(session_factory=factory)


def advance(factory, run_id) -> None:
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))


def outcome(factory, run_id) -> tuple:
    with factory() as session:
        run = session.get(Run, run_id)
        discarded = sorted(attempt.provider for attempt in session.scalars(select(Attempt).where(Attempt.run_id == run_id))
                           if isinstance(attempt.response_json, dict) and attempt.response_json.get("content_discarded"))
        return run.status, run.stop_reason, discarded


def other_runs_call(factory, *, provider="google", lease_seconds=float(LEASE), now=None) -> str:
    """A cancelled meeting of another owner whose call is still in flight: its step holds the call's lease, renewed to
    ``lease_seconds`` ahead, so the call may still hold a provider slot until then. Returns that run's ID."""
    run_id = seed(factory, suffix="other", owner="owner_other")
    now = now or utcnow()
    with factory.begin() as session:
        run = session.get(Run, run_id)
        run.status, run.stage, run.stop_reason = "cancelled", "finished", "user_cancellation"
        token = new_id("lease")
        step = Step(id=new_id("step"), run_id=run_id, stage="proposal", role_slot_id=provider, provider=provider, status="authorized", calls=1,
                    infrastructure_claims=1, lease_owner=token, lease_expires_at=now + timedelta(seconds=lease_seconds))
        session.add(step)
        session.flush()
        session.add(Attempt(id=new_id("attempt"), run_id=run_id, step_id=step.id, provider=provider, status="authorized", authorized_at=now,
                            lease_owner=token, reserved_usd="0", configuration={}))
    return run_id


class Held(SimulatedProvider):
    """A simulated adviser whose proposal stays in flight, sent and authorized, until the test releases it."""

    def __init__(self, provider, gates, failing):
        super().__init__(provider)
        self.gates, self.failing = gates, failing

    def generate(self, request):
        if request.stage == "proposal":
            if self.provider in self.failing:
                # The answer the audit's probe R1 rejects: a repairable schema error, at no cost in simulation.
                self.failing.discard(self.provider)
                raise ProviderFailure("schema_invalid", retryable=True, may_have_sent=True, cost_usd=Decimal("0"))
            self.gates[self.provider].wait(HANG_GUARD_SECONDS)
        return super().generate(request)


class Flight:
    """A run's proposals held in flight by the real worker.

    Each proposal runs execute_step in a thread of its own: the worker claims and authorizes the call, starts its
    heartbeat and sends it, and the adapter holds it, so its step stays authorized with its lease while the test runs a
    dispatcher pass, a sibling's receipt or a heartbeat beat, until the test releases it.
    """

    def __init__(self, factory, run_id, *, failing=()):
        self.factory, self.run_id = factory, run_id
        self.gates = {provider: threading.Event() for provider in PROVIDERS}
        self.registry = {provider: Held(provider, self.gates, set(failing)) for provider in PROVIDERS}
        self.threads, self.outcomes = {}, {}

    def step_id(self, provider) -> str:
        with self.factory() as session:
            return session.scalar(select(Step.id).where(Step.run_id == self.run_id, Step.stage == "proposal", Step.provider == provider))

    def send(self, *providers) -> None:
        for provider in providers:
            step_id = self.step_id(provider)
            thread = threading.Thread(target=self._execute, args=(provider, step_id), daemon=True)
            self.threads[provider] = thread
            thread.start()
            deadline = time.monotonic() + HANG_GUARD_SECONDS
            while not self.in_flight(step_id):
                assert time.monotonic() < deadline and thread.is_alive(), f"arrangement: {provider}'s proposal was not sent ({self.outcomes.get(provider)})"
                time.sleep(0.005)

    def in_flight(self, step_id) -> bool:
        with self.factory() as session:
            return session.scalar(select(func.count()).select_from(Attempt).where(Attempt.step_id == step_id, Attempt.status == "authorized")) == 1

    def _execute(self, provider, step_id):
        self.outcomes[provider] = execute_step(step_id, session_factory=self.factory, adapter_registry=self.registry)

    def release(self, *providers) -> None:
        for provider in providers:
            self.gates[provider].set()
            self.threads[provider].join(HANG_GUARD_SECONDS)
            assert not self.threads[provider].is_alive()

    def close(self) -> None:
        for gate in self.gates.values():
            gate.set()
        for thread in self.threads.values():
            thread.join(HANG_GUARD_SECONDS)


@contextmanager
def flight(factory, run_id, **options):
    held = Flight(factory, run_id, **options)
    try:
        yield held
    finally:
        held.close()


def beat(factory, run_id) -> datetime:
    """One heartbeat beat for each of the run's calls in flight, as the worker's heartbeat makes every 10 seconds: each
    lease is renewed to 150 seconds from now (worker/tasks.py _extend_lease). Returns a moment at or before every renewal."""
    renewed = utcnow()
    with factory() as session:
        held = list(session.execute(select(Step.id, Step.lease_owner).where(Step.run_id == run_id, Step.status == "authorized")))
    assert held
    for step_id, token in held:
        assert tasks._extend_lease(step_id, token, factory) is True
    return renewed


def assert_within_lease(delay, lease, since) -> None:
    """Assert that ``delay``, read after ``since``, is what is left of a lease of ``lease`` seconds set at or after ``since``:
    at most ``lease``, and short of it by no more than the time that has passed since ``since`` (and a microsecond for
    rounding). That time is measured here, after the read, so a slow machine widens the bound instead of failing the check."""
    passed = (utcnow() - since).total_seconds()
    assert lease - passed - 1e-6 <= delay <= lease, f"a delay of {delay} s is not what is left of a {lease} s lease set at most {passed} s ago"


# --- the capacity delay --------------------------------------------------------------------------------------------------

def test_a_runs_own_calls_in_flight_are_never_its_capacity_delay(factory):
    """The run's own sent proposals hold their leases, renewed to 150 s ahead, and still add nothing to its delay; another
    run's call in flight still counts in full, and so does the run's own orphan, a call that none of its steps holds any
    more (a lost worker's), which its barrier no longer waits for."""
    run_id = to_proposals(factory)
    with flight(factory, run_id) as held:
        held.send(*PROVIDERS)
        renewed = beat(factory, run_id)
        with factory() as session:
            assert_within_lease(capacity_delay_seconds(session), LEASE, renewed)  # the deployment-wide view still sees them
            assert capacity_delay_seconds(session, run_id) == 0
        placed = utcnow()
        other = other_runs_call(factory, lease_seconds=100.0, now=placed)
        with factory() as session:
            assert_within_lease(capacity_delay_seconds(session, run_id), 100, placed)
            # For the other run, this run's three calls are another run's calls, so they count.
            assert_within_lease(capacity_delay_seconds(session, other), LEASE, renewed)
        lost = utcnow()
        with factory.begin() as session:
            step = session.get(Step, held.step_id("openai"))
            session.add(Attempt(id=new_id("attempt"), run_id=run_id, step_id=step.id, provider="openai", status="authorized",
                                authorized_at=lost - timedelta(seconds=10), lease_owner="lease_of_a_lost_worker", reserved_usd="0", configuration={}))
        with factory() as session:
            assert_within_lease(capacity_delay_seconds(session, run_id), LEASE - 10, lost)


def test_an_own_call_whose_step_cannot_be_read_still_fails_capacity_closed(factory):
    """An own call whose step cannot be read is not known to be awaited, so it is not left out: like any call whose lease
    cannot be inspected, it makes the estimate infinite (capacity_state_invalid; docs/adr/0005), so retries refuse on it
    and the cutoff counts it as no delay."""
    run_id = to_proposals(factory)
    with flight(factory, run_id) as held:
        held.send("openai")
        step_id = held.step_id("openai")
        with factory.begin() as session:
            session.execute(text("UPDATE steps SET result_json = :raw WHERE id = :id"), {"raw": "{not json", "id": step_id})
        with factory() as session:
            assert capacity_delay_seconds(session, run_id) == math.inf
        with factory.begin() as session:
            session.execute(text("UPDATE steps SET result_json = NULL WHERE id = :id"), {"id": step_id})
        with factory() as session:
            assert capacity_delay_seconds(session, run_id) == 0


# --- acceptance (1) and (2), through the real worker -----------------------------------------------------------------------

@pytest.mark.parametrize("path", ["dispatcher_pass", "advance"])
def test_sibling_leases_renewed_to_150_seconds_never_move_the_cutoff(factory, path):
    """Acceptance (2): before every check the heartbeat renews the three sent proposals' leases to 150 s ahead, and the
    cutoff stays where the finish needs it. From 364 s left, where the run's own leases put the cutoff before the fix,
    down to 216 s and then 215 s, no check skips any of them: all three are sent, so none can be. The barrier waits, and
    the meeting completes with all three proposals."""
    run_id = to_proposals(factory)
    with flight(factory, run_id) as held:
        held.send(*PROVIDERS)
        for remaining in (364.0, 330.0, 300.0, 250.0, 216.0, float(UNDELAYED)):
            freeze_remaining(factory, run_id, remaining)
            beat(factory, run_id)
            (dispatcher_pass if path == "dispatcher_pass" else advance)(factory, run_id)
            assert proposals(factory, run_id) == {provider: ("authorized", None) for provider in PROVIDERS}, remaining
        held.release(*PROVIDERS)
    drain(factory, held.registry)
    assert outcome(factory, run_id) == ("completed", "protocol_complete", [])
    assert proposals(factory, run_id) == {provider: ("succeeded", None) for provider in PROVIDERS}


@pytest.mark.parametrize("path", ["dispatcher_pass", "sibling_receipt"])
def test_a_runs_own_calls_in_flight_never_cut_its_unsent_proposal(factory, path):
    """Two proposals in flight and the third not yet sent, at 300 s left. Before the fix the two sent ones' own leases
    added 150 s of delay, so the cutoff skipped the third although the run had time to send it, by a dispatcher pass or
    by the advance that the first proposal's own receipt runs. Now nothing is skipped, the third is sent with what is
    left, and the meeting completes with all three."""
    run_id = to_proposals(factory)
    with flight(factory, run_id) as held:
        held.send("openai", "anthropic")
        freeze_remaining(factory, run_id, 300.0)
        beat(factory, run_id)
        if path == "dispatcher_pass":
            dispatcher_pass(factory, run_id)
            assert proposals(factory, run_id) == {"openai": ("authorized", None), "anthropic": ("authorized", None), "google": ("pending", None)}
        else:
            held.release("openai")
            assert proposals(factory, run_id) == {"openai": ("succeeded", None), "anthropic": ("authorized", None), "google": ("pending", None)}
        held.send("google")
        held.release(*PROVIDERS)
    drain(factory, held.registry)
    assert outcome(factory, run_id) == ("completed", "protocol_complete", [])
    assert proposals(factory, run_id) == {provider: ("succeeded", None) for provider in PROVIDERS}


def test_at_the_cutoff_only_the_unsent_proposal_is_skipped_and_the_barrier_waits_for_the_sent_ones(factory):
    """At 214 s left, with no capacity delay, the cutoff is reached: the proposal not yet sent is skipped, and the two
    in flight keep their status and leases until their own receipts settle them. The meeting goes on with both."""
    run_id = to_proposals(factory)
    with flight(factory, run_id) as held:
        held.send("openai", "anthropic")
        with factory() as session:
            leases = dict(session.execute(select(Step.provider, Step.lease_owner).where(Step.run_id == run_id, Step.status == "authorized")).all())
        freeze_remaining(factory, run_id, UNDELAYED - 1)
        dispatcher_pass(factory, run_id)
        assert proposals(factory, run_id) == {"openai": ("authorized", None), "anthropic": ("authorized", None), "google": ("skipped", "mandatory_finish_cutoff")}
        with factory() as session:
            run = session.get(Run, run_id)
            assert (run.status, run.stage) == ("running", "proposals")
            assert dict(session.execute(select(Step.provider, Step.lease_owner).where(Step.run_id == run_id, Step.status == "authorized")).all()) == leases
        held.release("openai", "anthropic")
    drain(factory, held.registry)
    assert outcome(factory, run_id) == ("completed_with_limitations", "protocol_complete", [])
    assert proposals(factory, run_id) == {"openai": ("succeeded", None), "anthropic": ("succeeded", None), "google": ("skipped", "mandatory_finish_cutoff")}


@pytest.mark.parametrize("sent", [0, 1, 2])
def test_another_runs_call_moves_the_cutoff_but_never_below_quorum(factory, sent):
    """Another run's call that may hold a slot for 150 s more is a real delay: at 300 s left it reaches the cutoff. It
    skips the unsent proposals only while the sent ones can still make the quorum of two; with fewer, a cut would end the
    meeting without its finish, so nothing is skipped, and the unsent proposals are sent with what is left until two are.
    Only then is the last one skipped, and the meeting completes with two."""
    run_id = to_proposals(factory)
    providers = PROVIDERS[:sent]
    with flight(factory, run_id) as held:
        held.send(*providers)
        freeze_remaining(factory, run_id, 300.0)
        placed = utcnow()
        other_runs_call(factory, now=placed)
        with factory() as session:
            assert_within_lease(capacity_delay_seconds(session, run_id), LEASE, placed)
        dispatcher_pass(factory, run_id)
        expected = {provider: ("authorized", None) for provider in providers}
        expected.update({provider: ("skipped", "mandatory_finish_cutoff") if sent >= 2 else ("pending", None) for provider in PROVIDERS[sent:]})
        assert proposals(factory, run_id) == expected
        held.release(*providers)
    drain(factory, held.registry)
    assert outcome(factory, run_id) == ("completed_with_limitations", "protocol_complete", [])
    final = proposals(factory, run_id)
    assert all(final[provider] == ("succeeded", None) for provider in providers)
    assert sorted(final.values(), key=str) == sorted([("skipped", "mandatory_finish_cutoff"), ("succeeded", None), ("succeeded", None)], key=str)


@pytest.mark.parametrize("case", ["siblings_in_flight", "another_runs_call"])
def test_a_rejected_proposal_is_retried_while_its_siblings_are_in_flight(factory, case):
    """The audit's probe R1: at 400 s left, with both its siblings in flight, a proposal whose answer was rejected gets its
    one retry, which needs more than 307.5 s; before the fix the siblings' own leases made it need 457.5 s, so it failed.
    The control: another run's call that may hold a slot for 150 s more still refuses the retry."""
    if case == "another_runs_call":
        other_runs_call(factory)
    run_id = to_proposals(factory)
    siblings = ("anthropic", "google") if case == "siblings_in_flight" else ("anthropic",)
    with flight(factory, run_id, failing=("openai",)) as held:
        held.send(*siblings)
        freeze_remaining(factory, run_id, 400.0)
        assert execute_step(held.step_id("openai"), session_factory=factory, adapter_registry=held.registry)["status"] == "persisted"
        retried = case == "siblings_in_flight"
        assert proposals(factory, run_id)["openai"] == (("pending" if retried else "failed"), "schema_invalid")
        held.release(*siblings)
    if retried:
        elapse_retry_wait(factory, held.step_id("openai"))
    drain(factory, held.registry)
    assert outcome(factory, run_id)[:2] == (("completed", "protocol_complete") if retried else ("completed_with_limitations", "protocol_complete"))


# --- acceptance (3): the cutoff's decision, every state of a proposal stage, and randomized meetings -------------------------

@settings(max_examples=400, deadline=None)
@given(remaining=st.floats(min_value=-10, max_value=1_000, allow_nan=False), reserved=st.integers(min_value=1, max_value=600),
       delay=st.one_of(st.floats(allow_nan=True), st.floats(min_value=0, max_value=1_000)),
       sent=st.sets(st.sampled_from(PROVIDERS)))
def test_the_cutoff_decision_never_cuts_below_quorum_before_the_tail_needs_it(remaining, reserved, delay, sent):
    """As a property: once the remaining time leaves no room for another proposal call before the tail, the unsent
    proposals are cut whatever was sent; before that, only a real capacity delay cuts them, and never below the quorum of
    two sent proposals. More time never cuts what less time would keep."""
    cut = unsent_proposals_cut(remaining_seconds=remaining, reserved_finish_seconds=reserved, capacity_delay_seconds=delay, sent_providers=sent)
    tail = mandatory_tail_seconds("proposal", reserved) + MARGIN
    if remaining <= tail:
        assert cut
    elif len(sent) < QUORUM:
        assert not cut
    else:
        real = delay if delay == delay and 0 < delay < float("inf") else 0.0
        assert cut is (remaining <= tail + real)
    if cut:
        assert unsent_proposals_cut(remaining_seconds=remaining - 1, reserved_finish_seconds=reserved, capacity_delay_seconds=delay, sent_providers=sent)


STATUSES = ("pending", "claimed", "authorized", "succeeded", "failed", "skipped")


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow])
# The states the audit names, always tried: two of the run's own proposals in flight (their leases just renewed) and one
# not yet sent, within 150 s of the tail; and the same with one already answered and the unsent one claimed.
@example(statuses=("authorized", "authorized", "pending"), remaining=300.0, tail=TAIL, leases=(float(LEASE),) * 3, other=None, orphan=None)
@example(statuses=("succeeded", "claimed", "authorized"), remaining=250.0, tail=TAIL, leases=(100.0,) * 3, other=None, orphan=None)
@example(statuses=("authorized", "authorized", "pending"), remaining=300.0, tail=TAIL, leases=(float(LEASE),) * 3, other=None, orphan=10.0)
@given(statuses=st.tuples(*[st.sampled_from(STATUSES)] * 3), remaining=st.floats(min_value=0, max_value=LIMIT),
       tail=st.sampled_from([TAIL, 250]), leases=st.tuples(*[st.floats(min_value=1, max_value=LEASE)] * 3),
       other=st.one_of(st.none(), st.floats(min_value=1, max_value=400)), orphan=st.one_of(st.none(), st.floats(min_value=0, max_value=200)))
def test_no_state_of_a_proposal_stage_lets_the_cutoff_skip_a_sent_proposal(statuses, remaining, tail, leases, other, orphan):
    """As a property over the states a proposal stage can hold: each proposal pending, claimed, sent (with its lease
    renewed anywhere up to 150 s ahead), succeeded, failed or skipped; any remaining time and finishing tail; another
    run's call in flight, or none; and the run's own orphan (a lost worker's call that no step holds), or none. The cutoff
    never changes a sent, succeeded, failed or skipped proposal; its delay is that of the other run's call and the orphan
    only, never of the run's own calls in flight; and it skips the unsent proposals exactly when the rule says, never below
    quorum before the tail needs it."""
    directory = Path(tempfile.mkdtemp(prefix="cutoff-state-"))
    factory = make_factory(directory)
    try:
        now = utcnow()
        run_id = seed(factory, suffix="state", config=configuration(tail=tail))
        with factory.begin() as session:
            run = lock_work_run(session, run_id)
            run.stage = "proposals"
            advance_run(session, run)
        with factory.begin() as session:
            steps = {step.provider: step for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal"))}
            for (provider, step), status, lease in zip(sorted(steps.items()), statuses, leases):
                step.status = status
                if status in {"claimed", "authorized"}:
                    step.lease_owner, step.lease_expires_at = new_id("lease"), now + timedelta(seconds=lease)
                if status == "authorized":
                    session.add(Attempt(id=new_id("attempt"), run_id=run_id, step_id=step.id, provider=provider, status="authorized",
                                        authorized_at=now - timedelta(seconds=1), lease_owner=step.lease_owner, reserved_usd="0", configuration={}))
                if status in {"succeeded", "failed", "skipped"}:
                    step.calls = 1 if status != "skipped" else 0
                    step.error_code = {"succeeded": None, "failed": "schema_invalid", "skipped": "finish_time_reserve"}[status]
            if orphan is not None:
                session.add(Attempt(id=new_id("attempt"), run_id=run_id, step_id=steps["openai"].id, provider="openai", status="authorized",
                                    authorized_at=now - timedelta(seconds=orphan), lease_owner="lease_of_a_lost_worker", reserved_usd="0", configuration={}))
        if other is not None:
            other_runs_call(factory, lease_seconds=other, now=now)
        freeze_remaining(factory, run_id, remaining)
        expected_delay = max([0.0] + ([other] if other is not None else []) + ([max(0.0, LEASE - orphan)] if orphan is not None else []))
        with pytest.MonkeyPatch.context() as patch, factory.begin() as session:
            patch.setattr(admission, "utcnow", lambda: now)
            assert capacity_delay_seconds(session, run_id) == pytest.approx(expected_delay, abs=1e-5)
            run = lock_work_run(session, run_id)
            before = {step.provider: (step.status, step.error_code, step.lease_owner, step.lease_expires_at)
                      for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal"))}
            sent = [provider for provider, state in before.items() if state[0] in {"succeeded", "authorized"}]
            cut = unsent_proposals_cut(remaining_seconds=remaining, reserved_finish_seconds=tail, capacity_delay_seconds=expected_delay, sent_providers=sent)
            controller._cut_unsent_proposals(session, run, list(session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal"))))
            session.flush()
            after = {step.provider: (step.status, step.error_code, step.lease_owner, step.lease_expires_at)
                     for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal"))}
        for provider, state in before.items():
            if state[0] in UNSENT_STATUSES and cut:
                assert after[provider] == ("skipped", "mandatory_finish_cutoff", None, None)
            else:
                assert after[provider] == state
        if cut and remaining > mandatory_tail_seconds("proposal", tail) + MARGIN:
            assert len(sent) >= 2
    finally:
        factory.kw["bind"].dispose()
        shutil.rmtree(directory, ignore_errors=True)


@dataclass
class Call:
    """One call held in flight by the simulation: it ends at its planned latency, or at its deadline if that is sooner."""
    step_id: str
    ends: float
    timed_out: bool
    released: threading.Event = field(default_factory=threading.Event)


class Clocked(SimulatedProvider):
    def __init__(self, provider, simulation):
        super().__init__(provider)
        self.simulation = simulation

    def generate(self, request):
        call = self.simulation.sent(request)
        call.released.wait(HANG_GUARD_SECONDS)
        if call.timed_out:
            raise ProviderFailure("timeout", retryable=True, may_have_sent=True, cost_usd=Decimal("0"))
        return super().generate(request)


class Simulation:
    """A simulated meeting whose calls overlap in simulated time.

    Every call goes through the real worker (execute_step) in a thread of its own and is held inside the adapter, sent and
    authorized with its lease, until the scheduler reaches its end; so the receipts of some proposals, the advances they
    run, dispatcher passes and heartbeat beats all happen while other calls are in flight. The run's active clock is
    stopped and moved by the scheduler: a call takes its planned latency, or its deadline if that is shorter, and then
    times out. Leases are wall-clock and never lapse, so every worker is healthy.
    """

    def __init__(self, factory, run_id, latencies, passes, head_start, limit):
        self.factory, self.run_id, self.limit = factory, run_id, limit
        self.latencies, self.passes, self.head_start = list(latencies), sorted(passes), head_start
        self.now, self.calls, self.done, self.errors = 0.0, {}, {}, []
        self.lock = threading.Lock()
        self.registry = {provider: Clocked(provider, self) for provider in PROVIDERS}

    def sent(self, request):
        """The adapter's notice, from the worker's thread, that this call was authorized and sent."""
        with self.lock:
            latency = self.latencies.pop(0) if self.latencies else 1.0
            call = Call(request.step_id, self.now + min(latency, request.timeout_seconds), latency > request.timeout_seconds)
            self.calls[request.step_id] = call
        return call

    def set_clock(self, moment):
        self.now = moment
        with self.factory.begin() as session:
            run = lock_work_run(session, self.run_id)
            run.active_seconds, run.active_started_at = float(moment), None

    def start(self, step_id):
        finished = threading.Event()

        def work():
            try:
                execute_step(step_id, session_factory=self.factory, adapter_registry=self.registry)
            except BaseException as error:  # noqa: BLE001 - recorded, and the property fails on it
                self.errors.append(error)
            finally:
                finished.set()

        thread = threading.Thread(target=work, daemon=True)
        self.done[step_id] = (thread, finished)
        thread.start()
        while not finished.is_set() and step_id not in self.calls:
            finished.wait(0.002)

    def release(self, step_id):
        call = self.calls[step_id]
        self.set_clock(call.ends)
        call.released.set()
        thread, finished = self.done[step_id]
        assert finished.wait(HANG_GUARD_SECONDS), "a released call's worker did not finish"
        thread.join(HANG_GUARD_SECONDS)
        del self.calls[step_id]

    def beat(self):
        with self.factory() as session:
            held = list(session.execute(select(Step.id, Step.lease_owner).where(Step.run_id == self.run_id, Step.status == "authorized")))
        for step_id, token in held:
            tasks._extend_lease(step_id, token, self.factory)

    def pending(self):
        with self.factory() as session:
            return [identity for identity in session.scalars(select(Step.id).where(Step.run_id == self.run_id, Step.status == "pending").order_by(Step.created_at, Step.id))
                    if identity not in self.calls]

    def stage(self):
        with self.factory() as session:
            run = session.get(Run, self.run_id)
            return run.status, run.stage

    def run(self):
        advance(self.factory, self.run_id)  # admission
        self.set_clock(0.0)
        head_started = False
        for _ in range(300):
            status, stage = self.stage()
            if status in TERMINAL:
                return
            advance(self.factory, self.run_id)
            status, stage = self.stage()
            if status in TERMINAL:
                return
            if stage == "proposals" and not head_started:
                # Time spent before the proposals are sent, such as research, never past the run's own limit.
                head_started = True
                self.set_clock(min(self.now + self.head_start, self.limit))
            for step_id in self.pending():
                elapse_retry_wait(self.factory, step_id)
                self.start(step_id)
            if not self.calls:
                continue
            ending = min(self.calls.values(), key=lambda call: (call.ends, call.step_id))
            due = [moment for moment in self.passes if self.now < moment < ending.ends]
            if due:
                self.passes.remove(due[0])
                self.set_clock(due[0])
                self.beat()
                reconcile_once(session_factory=self.factory)
            else:
                self.release(ending.step_id)
        raise AssertionError("the simulated meeting did not end")


def watch_skips(factory) -> list:
    """Every change of a step from authorized (sent) to skipped, in any session of this database (A2.1's invariant)."""
    seen = []

    def before_flush(session, context, instances):
        for item in session.dirty:
            if isinstance(item, Step):
                history = inspect(item).attrs.status.history
                if "authorized" in (history.deleted or ()) and "skipped" in (history.added or ()):
                    seen.append((item.stage, item.provider, item.error_code))

    event.listen(factory, "before_flush", before_flush)
    return seen


@settings(max_examples=30, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(limit=st.integers(min_value=300, max_value=LIMIT), tail=st.sampled_from([TAIL, 220]),
       latencies=st.lists(st.floats(min_value=0, max_value=300), min_size=12, max_size=12),
       passes=st.lists(st.floats(min_value=0, max_value=LIMIT), max_size=6), head_start=st.floats(min_value=0, max_value=150))
def test_randomized_simulated_meetings_never_skip_an_authorized_step(limit, tail, latencies, passes, head_start):
    """Acceptance (3), IMPROVEMENT_PLAN A2.1, as a property over randomized simulated meetings: any active budget from 300
    to 600 s and finishing tail, any call latencies up to 300 s (a call past its deadline times out and may be retried),
    time spent before the proposals, and dispatcher passes at any moment, each after a heartbeat beat. Proposals overlap,
    so receipts and passes run while siblings are in flight. No authorized step is ever skipped, the meeting always ends
    within its active time with every call settled, and a meeting whose proposals made the quorum never ends for lack of
    them."""
    directory = Path(tempfile.mkdtemp(prefix="cutoff-meeting-"))
    factory = make_factory(directory)
    try:
        skipped_while_sent = watch_skips(factory)
        run_id = seed(factory, suffix="simulated", config=configuration(limit=limit, tail=tail))
        simulation = Simulation(factory, run_id, latencies, passes, head_start, limit)
        try:
            simulation.run()
        finally:
            # A call still held when the meeting ended (only when a sent step was skipped) is released, and its worker
            # finishes its receipt before the database goes away.
            for call in list(simulation.calls.values()):
                call.released.set()
            for thread, finished in simulation.done.values():
                finished.wait(HANG_GUARD_SECONDS)
                thread.join(HANG_GUARD_SECONDS)
        assert not simulation.errors, simulation.errors
        assert skipped_while_sent == [], f"sent steps were skipped: {skipped_while_sent}"
        with factory() as session:
            run = session.get(Run, run_id)
            assert run.status in TERMINAL and run.active_seconds <= limit
            assert session.scalar(select(func.count()).select_from(Attempt).where(Attempt.run_id == run_id, Attempt.status == "authorized")) == 0
            succeeded = {step.provider for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal", Step.status == "succeeded"))}
            if len(succeeded) >= 2:
                assert run.stop_reason != "insufficient_independent_proposals"
    finally:
        factory.kw["bind"].dispose()
        shutil.rmtree(directory, ignore_errors=True)


# --- acceptance (4): the operator's active time must hold the stage timeouts and the tail ------------------------------------

def test_the_least_active_time_holds_intake_and_proposals_at_their_timeouts_then_the_tail():
    """At the least active time, a meeting whose intake used its whole timeout still gives its proposals their whole
    timeout, and their deadline still ends before the mandatory tail and its margin; one second less, and it cannot."""
    for tail in (1, TAIL, 215, 250, 400):
        least = minimum_active_seconds(tail)
        finish = mandatory_tail_seconds("proposal", tail) + MARGIN
        intake, proposal = STAGE_REQUESTS["intake"].timeout_seconds, STAGE_REQUESTS["proposal"].timeout_seconds
        # worker/tasks.py build_request: the deadline is the stage timeout, clipped by the remaining time less the finish.
        assert min(intake, least - finish) == intake
        assert min(proposal, least - intake - finish) == proposal
        assert min(proposal, least - 1 - intake - finish) < proposal
    assert minimum_active_seconds(TAIL) == 575


def test_the_default_limits_and_the_simulated_configuration_fit_the_stage_timeouts():
    """The defaults every run starts from hold the stage timeouts and the tail, so a later change to either is caught."""
    assert Limits().active_seconds >= minimum_active_seconds(FinishPolicy().reserved_active_seconds)
    frozen = run_configuration(Settings(), "simulated")
    assert frozen["limits"]["active_seconds"] >= minimum_active_seconds(frozen["finish_policy"]["reserved_active_seconds"])
    ProviderConfiguration.model_validate(synthetic_configuration())


@pytest.mark.parametrize("active,tail,accepted", [
    (600, TAIL, True), (575, TAIL, True), (574, TAIL, False), (600, 215, True), (600, 216, False),
    (400, TAIL, False), (360, TAIL, False), (TAIL, TAIL, False),
])
def test_an_operator_configuration_too_short_for_the_stage_timeouts_is_refused(active, tail, accepted):
    """Acceptance (4): the audit's operator-valid 360 and 400 s budgets, and anything below 575 s with the default 190 s
    tail, are refused with the least active time they need; the only check before was that the tail fits."""
    config = synthetic_configuration()
    config["limits"]["active_seconds"] = active
    config["finish_policy"]["reserved_active_seconds"] = tail
    if accepted:
        assert ProviderConfiguration.model_validate(config).limits.active_seconds == active
    else:
        with pytest.raises(ValidationError, match=f"at least {minimum_active_seconds(tail):g} seconds"):
            ProviderConfiguration.model_validate(config)


@settings(max_examples=300, deadline=None)
@given(active=st.integers(min_value=1, max_value=600), tail=st.integers(min_value=1, max_value=600))
def test_an_operator_configuration_is_accepted_exactly_when_its_active_time_fits(active, tail):
    config = synthetic_configuration()
    config["limits"]["active_seconds"] = active
    config["finish_policy"]["reserved_active_seconds"] = tail
    fits = tail <= active and active >= minimum_active_seconds(tail)
    try:
        ProviderConfiguration.model_validate(config)
        accepted = True
    except ValidationError:
        accepted = False
    assert accepted is fits


def test_a_live_preflight_refuses_an_operator_file_too_short_for_the_stage_timeouts(tmp_path):
    config = synthetic_configuration()
    config["limits"]["active_seconds"] = 400
    path = tmp_path / "synthetic-provider-config.json"
    path.write_text(json.dumps(config))
    with pytest.raises(HTTPException) as error:
        run_configuration(replace(Settings(), provider_config_file=path, paid_access_enabled=True), "live")
    assert (error.value.status_code, error.value.detail["code"]) == (422, "provider_configuration_invalid")
