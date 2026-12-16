"""The half-open circuit (orchestration-control-11; docs/adr/0020-a-half-open-circuit-is-decided-by-its-one-probe.md).

A fast transient outage opens a provider's circuit, and its one half-open probe decides it: a success closes it, and any
failure, or a probe abandoned because no live worker can still answer for it, reopens it for twice its last open period, up
to 10 minutes (IMPROVEMENT_PLAN 4.6). The worker's receipt reports each call's outcome at most once, before any fence, so a
probe whose result is fenced (by a cancellation, a deletion, a finished run, a lapsed lease or unreadable saved state) still
settles it, even when the receipt arrives after the reconciler settled its attempt; such a late receipt counts only for the
probe its attempt still is, and only the probe's own outcome changes an open circuit. The reconciler abandons a probe only
under JOB-12's heartbeat rule, for a running run; a finished run's probe is held until its receipt, even a late one, or
until its lease ends. A denied authorization admits no probe. A proposal, which has no fallback provider, waits out a short open circuit, at most its first
open period, when the call it then sends still gets its stage's minimum viable deadline; a moderator role moves to its
fallback provider at once.

Every case takes the circuit implementation as a parameter (IMPLEMENTATIONS): its pure state machine (``transition``, with
``admit`` and ``settle`` building its events, and ``policy`` its timings), how it counts a settled call (``outcome_of``),
and what it would decide now for a new attempt (``verdict``) and which probe it holds (``probe_of``), read without changing
anything. The worker, the reconciler and the recovery planner (PLANNERS) are the ones in use. rd-45 adds gateway/health.py
to IMPLEMENTATIONS and gateway/recovery.py's planner to PLANNERS, and the same cases run against them unchanged; the few
cases that read this implementation's stored format say so. The audit's acceptance (a), (b) and (c) are
test_a_half_open_probe_that_fails_70_seconds_after_the_streak_leaves_the_circuit_open,
test_a_fenced_probe_still_settles_its_circuit (with
test_a_fenced_probe_whose_call_outlasts_its_capacity_fallback_is_settled_by_its_late_receipt) and
test_a_proposal_with_enough_time_waits_out_an_open_circuit. The registered check is
backend/tests/register/test_register_providers.py::test_a_half_open_circuit_is_decided_by_its_one_probe. Everything runs
offline, with simulated advisers on a simulated wall clock.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import math
from pathlib import Path
import re
from types import SimpleNamespace
from uuid import uuid4

from hypothesis import HealthCheck, given, settings, strategies as st
import pytest
from sqlalchemy import select, text

from backend.tests.register.register_support import OWNER, OutageAdviser, api_client, run_on_clock, seed, wall_clock
from backend.tests.register.register_support import factory as factory  # noqa: F401,PLC0414 - the private database fixture
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Event, PolicyBucket, Run, Step
from round_robin.orchestration import circuits
from round_robin.orchestration.admission import TERMINAL, lock_work_run
from round_robin.orchestration.controller import advance_run, finalize_cancelled_safely, finalize_run
from round_robin.orchestration.policies import MANUAL_RETRY_CODES, Recovery, plan_recovery
from round_robin.orchestration.protocol import pinned_policy, recovery_fits
from round_robin.providers.base import ProviderFailure
from round_robin.worker import tasks
from round_robin.worker.tasks import execute_step

OUTCOMES = ("success", "transient", "failure", "not_sent", "abandoned")
FAILED_PROBES = ("transient", "failure", "abandoned")
FAST_OUTAGE = {("proposal", 1): "transient", ("proposal", 2): "transient", ("synthesis", 1): "transient"}
#: The registered slow_probe outage: after FAST_OUTAGE, openai's synthesis retry is the half-open probe and times out after a
#: 90 s request, which reopens the circuit for 60 s.
SLOW_PROBE = {**FAST_OUTAGE, ("synthesis", 1): ("transient", 31), ("synthesis", 2): ("timeout", 90)}
#: The circuit's first open period (IMPROVEMENT_PLAN 4.6), the longest wait a proposal waits out (docs/adr/0020).
FIRST_OPEN_SECONDS = 30.0
T0 = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)


# --- the implementations ---------------------------------------------------------------------------------------------------

class LegacyCircuit:
    """orchestration/circuits.py, which the legacy worker and reconciler use. Attributes are read when used."""

    name = "orchestration.circuits"

    def transition(self, state, event, *, now):
        return circuits.transition(state, event, now=now)

    def admit(self, attempt_id):
        return circuits.Admit(attempt_id)

    def settle(self, attempt_id, outcome):
        return circuits.Settle(attempt_id, outcome)

    @property
    def policy(self):
        return circuits.POLICY

    def outcome_of(self, failure=None, *, abandoned=False):
        return circuits.outcome_of(failure, abandoned=abandoned)

    def verdict(self, session, run, provider):
        """What the circuit decides now for a new, anonymous attempt of ``run`` on ``provider``: allowed, whether it would be
        the probe, and when refused the wait it names. Taken in a savepoint that is rolled back, so nothing changes."""
        savepoint = session.begin_nested()
        try:
            admitted = circuits.before_attempt(session, run, provider)
            return SimpleNamespace(allowed=True, probe=getattr(admitted, "probe", None), wait_seconds=0.0)
        except ProviderFailure as refusal:
            assert refusal.code == "circuit_open" and refusal.may_have_sent is False
            return SimpleNamespace(allowed=False, probe=False, wait_seconds=refusal.retry_after)
        finally:
            savepoint.rollback()

    def probe_of(self, session, run, provider):
        """The identity of the probe the circuit holds for ``run`` on ``provider``, or None."""
        bucket = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        state = ((bucket.metadata_json or {}) if bucket else {}).get("circuits", {}).get(circuits._scope(run, provider)) or {}
        return state.get("probe_attempt_id") if state.get("probe_in_flight") is True else None


IMPLEMENTATIONS = (LegacyCircuit(),)
PLANNERS = (("orchestration.policies.plan_recovery", plan_recovery),)


@pytest.fixture(params=IMPLEMENTATIONS, ids=lambda implementation: implementation.name)
def circuit(request):
    return request.param


@pytest.fixture(params=PLANNERS, ids=lambda planner: planner[0])
def planner(request):
    return request.param[1]


def at(seconds):
    return T0 + timedelta(seconds=seconds)


class Machine:
    """One circuit driven through its pure state machine; the state is passed back as it was returned, never read."""

    def __init__(self, circuit):
        self.circuit, self.state = circuit, None

    def admit(self, attempt_id, seconds):
        self.state, verdict = self.circuit.transition(self.state, self.circuit.admit(attempt_id), now=at(seconds))
        return verdict

    def settle(self, attempt_id, outcome, seconds):
        self.state, verdict = self.circuit.transition(self.state, self.circuit.settle(attempt_id, outcome), now=at(seconds))
        assert verdict.allowed and not verdict.probe

    def peek(self, seconds):
        """What a new attempt would meet at ``seconds``, without admitting it."""
        return self.circuit.transition(self.state, self.circuit.admit("attempt_peek"), now=at(seconds))[1]

    def streak(self, times=(0, 3, 6), outcome="transient"):
        """Calls admitted while the circuit is closed that fail at ``times``."""
        for index, seconds in enumerate(times):
            assert self.admit(f"attempt_streak_{index}", seconds).allowed
            self.settle(f"attempt_streak_{index}", outcome, seconds)


def refused(verdict, wait):
    return not verdict.allowed and not verdict.probe and verdict.wait_seconds == pytest.approx(wait, abs=1e-6)


# --- (a) a failed probe reopens the circuit, for twice its last open period ---------------------------------------------------

@pytest.mark.parametrize("outcome", FAILED_PROBES)
def test_a_half_open_probe_that_fails_70_seconds_after_the_streak_leaves_the_circuit_open(circuit, outcome):
    machine = Machine(circuit)
    machine.streak((0, 3, 6))
    assert refused(machine.admit("attempt_early", 20), 16)
    probe = machine.admit("attempt_probe", 40)
    assert probe.allowed and probe.probe
    # 70 s after the streak ended, 73 s after its second failure: before the fix this closed the circuit.
    machine.settle("attempt_probe", outcome, 76)
    assert refused(machine.peek(77), 59)
    assert refused(machine.peek(135.999), 0.001)
    assert machine.peek(136).probe


@pytest.mark.parametrize(("streak", "probe_at", "duration"), [((0, 3, 6), 37, 0), ((0, 25, 31), 62, 0), ((0, 15, 55), 86, 0),
                                                              ((0, 15, 55), 86, 2), ((0, 3, 6), 37, 25), ((0, 3, 6), 37, 30)])
def test_every_failed_probe_reopens_however_the_streak_was_spread(circuit, streak, probe_at, duration):
    # The audit's probe_f11_fast_probe_spread.py: before the fix, three of these six closed the circuit.
    machine = Machine(circuit)
    machine.streak(streak)
    assert machine.admit("attempt_probe", probe_at).probe
    machine.settle("attempt_probe", "transient", probe_at + duration)
    assert refused(machine.peek(probe_at + duration + 1), 59)


def test_each_failed_probe_doubles_the_open_period_up_to_ten_minutes_and_a_success_resets_it(circuit):
    machine = Machine(circuit)
    machine.streak((0, 1, 2))
    assert refused(machine.peek(2), 30)
    now = 32
    for index, backoff in enumerate((60, 120, 240, 480, 600, 600, 600)):
        assert machine.admit(f"attempt_probe_{index}", now).probe
        machine.settle(f"attempt_probe_{index}", "transient" if index % 2 else "abandoned", now + 1)
        assert refused(machine.peek(now + 1), backoff)
        assert not machine.peek(now + 1 + backoff - 0.001).allowed
        now += 1 + backoff
    assert machine.admit("attempt_healer", now).probe
    machine.settle("attempt_healer", "success", now + 5)
    closed = machine.peek(now + 5)
    assert closed.allowed and not closed.probe
    # The next opening starts again from the first open period.
    machine.streak((now + 10, now + 11, now + 12))
    assert refused(machine.peek(now + 12), 30)


# --- one probe, and only its own outcome decides ----------------------------------------------------------------------------

def test_only_one_probe_is_in_flight_and_only_its_own_outcome_decides(circuit):
    lease = circuit.policy.probe_lease_seconds
    machine = Machine(circuit)
    machine.streak((0, 3, 6))
    assert machine.admit("attempt_probe", 40).probe
    assert refused(machine.admit("attempt_second", 41), lease - 1)
    # The outcomes of other attempts change nothing: the streak's, an attempt the circuit never admitted, an anonymous one.
    for attempt_id in ("attempt_streak_0", "attempt_second", "attempt_stranger", None):
        for outcome in OUTCOMES:
            machine.settle(attempt_id, outcome, 42)
            assert refused(machine.peek(43), lease - 3)
    machine.settle("attempt_probe", "success", 50)
    closed = machine.admit("attempt_after", 50)
    assert closed.allowed and not closed.probe


@pytest.mark.parametrize("outcome", OUTCOMES)
def test_a_late_outcome_of_a_call_admitted_before_the_circuit_opened_changes_nothing(circuit, outcome):
    machine = Machine(circuit)
    assert machine.admit("attempt_slow", 0).allowed
    machine.streak((1, 2, 3))
    # While open, and then half-open before any probe, the slow call's outcome is ignored.
    machine.settle("attempt_slow", outcome, 20)
    assert refused(machine.peek(20), 13)
    machine.settle("attempt_slow", outcome, 40)
    assert machine.peek(40).probe


def test_a_probe_the_worker_never_sent_only_frees_the_slot(circuit):
    machine = Machine(circuit)
    machine.streak((0, 3, 6))
    assert machine.admit("attempt_unsent", 40).probe
    machine.settle("attempt_unsent", "not_sent", 41)
    # The circuit stays half-open, with its open period unchanged: the next attempt is the probe.
    assert machine.admit("attempt_probe", 41).probe
    machine.settle("attempt_probe", "transient", 42)
    assert refused(machine.peek(42), 60)


def test_a_probe_without_an_outcome_is_abandoned_when_its_lease_ends(circuit):
    lease = circuit.policy.probe_lease_seconds
    machine = Machine(circuit)
    machine.streak((0, 3, 6))
    assert machine.admit("attempt_probe", 40).probe
    assert refused(machine.peek(40 + lease - 0.001), 0.001)
    # Abandoned when its lease ended, it reopened the circuit then, for twice the open period.
    assert refused(machine.peek(40 + lease), 60)
    assert refused(machine.peek(40 + lease + 30), 30)
    # The abandoned probe's own late outcome no longer decides anything.
    machine.settle("attempt_probe", "success", 40 + lease + 1)
    assert refused(machine.peek(40 + lease + 1), 59)
    assert machine.peek(40 + lease + 60).probe


def test_the_probe_lease_outlasts_every_live_model_call(circuit):
    # No live worker can hold a call past the model-call task's hard time limit, so no second probe is admitted while the
    # first may still be in flight. Only a running run's lost worker is settled sooner, by the reconciler under JOB-12's
    # heartbeat rule; a finished run's probe waits for its receipt or for this lease (docs/adr/0020).
    from round_robin.worker.app import MODEL_CALL_TIME_LIMIT
    assert circuit.policy.probe_lease_seconds >= MODEL_CALL_TIME_LIMIT


# --- the closed circuit -----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("elapsed", "opens"), [(60, True), (60.001, False)])
def test_three_transient_failures_within_sixty_seconds_open_the_circuit_for_thirty(circuit, elapsed, opens):
    machine = Machine(circuit)
    machine.streak((0, 1, elapsed))
    if opens:
        assert refused(machine.peek(elapsed), 30)
    else:
        assert machine.peek(elapsed).allowed and not machine.peek(elapsed).probe


@pytest.mark.parametrize("outcome", ["success", "failure", "not_sent", "abandoned"])
def test_another_outcome_breaks_a_closed_streak_and_an_unknown_or_unsent_one_does_not(circuit, outcome):
    machine = Machine(circuit)
    machine.streak((0, 1))
    machine.settle("attempt_other", outcome, 2)
    machine.streak((3,))
    opened = not machine.peek(3).allowed
    assert opened is (outcome in {"not_sent", "abandoned"})


@pytest.mark.parametrize(("failure", "abandoned", "counted"), [
    (None, False, "success"), (None, True, "abandoned"), (ProviderFailure("timeout", retryable=True), True, "abandoned"),
    *[(ProviderFailure(code, retryable=True), False, "transient") for code in sorted(circuits.TRANSIENT)],
    (ProviderFailure("transport_failure", may_have_sent=False), False, "transient"),
    (ProviderFailure("connection_failure", retryable=True, may_have_sent=False), False, "transient"),
    *[(ProviderFailure(code, may_have_sent=False), False, "not_sent") for code in ("task_time_exhausted", "worker_heartbeat_unavailable", "context_limit",
                                                                              "provider_configuration_invalid", "funding_locked", "invalid_packet")],
    (ProviderFailure("task_time_exhausted", may_have_sent=True), False, "failure"),
    *[(ProviderFailure(code), False, "failure") for code in ("authentication", "credit_exhausted", "refusal", "schema_invalid", "truncated",
                                                            "claim_integrity_failed", "unclassified_provider_failure", "context_limit")],
])
def test_a_settled_call_is_counted_by_how_it_ended(circuit, failure, abandoned, counted):
    assert circuit.outcome_of(failure, abandoned=abandoned) == counted


# --- an independent model of the rules --------------------------------------------------------------------------------------

class Model:
    """The rules of the module docstring, restated in whole milliseconds; independent of the implementation's code."""

    def __init__(self, policy):
        def ms(seconds):
            return round(seconds * 1000)
        self.window, self.threshold, self.first, self.longest, self.lease = (ms(policy.window_seconds), policy.threshold, ms(policy.open_seconds),
                                                                           ms(policy.max_open_seconds), ms(policy.probe_lease_seconds))
        self.transients, self.open_until, self.backoff = [], None, 0
        self.probing, self.probe, self.probe_until = False, None, None

    def _reopen(self, moment):
        self.backoff = min(self.longest, 2 * self.backoff)
        self.open_until, self.probing, self.probe, self.probe_until = moment + self.backoff, False, None, None

    def _lease(self, now):
        if self.probing and now >= self.probe_until:
            self._reopen(self.probe_until)

    def admit(self, attempt_id, now):
        """(allowed, probe, wait in milliseconds)"""
        self._lease(now)
        if self.open_until is None:
            return True, False, 0
        if self.probing:
            return False, False, self.probe_until - now
        if now < self.open_until:
            return False, False, self.open_until - now
        self.probing, self.probe, self.probe_until = True, attempt_id, now + self.lease
        return True, True, 0

    def settle(self, attempt_id, outcome, now):
        self._lease(now)
        if self.probing and attempt_id == self.probe:
            if outcome == "success":
                self.transients, self.open_until, self.backoff, self.probing, self.probe = [], None, 0, False, None
            elif outcome == "not_sent":
                self.probing, self.probe, self.probe_until = False, None, None
            else:
                self._reopen(now)
        elif self.open_until is not None:
            return
        elif outcome in ("success", "failure"):
            self.transients = []
        elif outcome == "transient":
            self.transients = [moment for moment in self.transients if now - moment <= self.window] + [now]
            if len(self.transients) >= self.threshold:
                self.open_until, self.backoff = now + self.first, self.first


ATTEMPTS = st.sampled_from(["attempt_a", "attempt_b", "attempt_c", "attempt_d", None])
STEPS = st.lists(st.tuples(st.one_of(st.integers(0, 3_000), st.integers(0, 90_000), st.integers(400_000, 700_000)),
                           st.one_of(st.tuples(st.just("admit"), ATTEMPTS),
                                     st.tuples(st.just("settle"), ATTEMPTS, st.sampled_from(OUTCOMES + ("transient", "transient"))))),
                 max_size=60)


@settings(max_examples=400, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(steps=STEPS)
def test_the_state_machine_matches_an_independent_model_of_its_rules(circuit, steps):
    model, state, elapsed = Model(circuit.policy), None, 0
    for delta, event in steps:
        elapsed += delta
        now = T0 + timedelta(milliseconds=elapsed)
        before = deepcopy(state)
        built = circuit.admit(event[1]) if event[0] == "admit" else circuit.settle(event[1], event[2])
        result, verdict = circuit.transition(state, built, now=now)
        # Pure: the stored state it was given is never changed, and the same input gives the same output.
        assert state == before and circuit.transition(before, built, now=now) == (result, verdict)
        if event[0] == "admit":
            allowed, probe, wait = model.admit(event[1], elapsed)
            assert (verdict.allowed, verdict.probe) == (allowed, probe)
            assert verdict.wait_seconds == pytest.approx(wait / 1000, abs=1e-9)
            assert verdict.allowed or verdict.wait_seconds > 0
        else:
            model.settle(event[1], event[2], elapsed)
            assert verdict.allowed and not verdict.probe
        if result is not state:
            assert result != state
        state = result
        assert model.backoff in (0, *(min(model.longest, model.first * 2 ** n) for n in range(8)))


# --- this implementation's stored state -----------------------------------------------------------------------------------

def test_a_circuit_stored_before_this_change_keeps_working():
    """Stored format of orchestration/circuits.py: states written before this change have no backoff and no probe identity."""
    opened = {"failures": [at(0).isoformat(), at(1).isoformat(), at(2).isoformat()], "probe_in_flight": False, "open_until": at(32).isoformat()}
    state, verdict = circuits.transition(opened, circuits.Admit("attempt_probe"), now=at(40))
    assert verdict.probe and state["probe_attempt_id"] == "attempt_probe" and state["backoff_seconds"] == 30
    state, _ = circuits.transition(state, circuits.Settle("attempt_probe", "transient"), now=at(41))
    assert circuits.transition(state, circuits.Admit("attempt_next"), now=at(41))[1].wait_seconds == 60
    # A probe in flight before this change has no identity: a named outcome never settles it, its lease does.
    legacy = {**opened, "probe_in_flight": True, "probe_expires_at": at(182).isoformat()}
    assert circuits.transition(legacy, circuits.Settle("attempt_probe", "success"), now=at(50))[0] is legacy
    assert circuits.transition(legacy, circuits.Admit("attempt_next"), now=at(181))[1].wait_seconds == 1
    assert circuits.transition(legacy, circuits.Admit("attempt_next"), now=at(182))[1].wait_seconds == 60
    assert circuits.transition(legacy, circuits.Settle(None, "success"), now=at(50))[0] is None
    # Unchanged state is returned as it was given, so nothing is written back.
    assert circuits.transition(opened, circuits.Admit("attempt_early"), now=at(10))[0] is opened
    assert circuits.transition(None, circuits.Settle("attempt_ok", "success"), now=at(10))[0] is None


JUNK = st.one_of(st.none(), st.booleans(), st.integers(-10**12, 10**12), st.floats(allow_nan=True, allow_infinity=True), st.text(max_size=40),
                 st.sampled_from([at(0).isoformat(), at(-10_000).isoformat(), at(10_000).isoformat(), "2026-13-40T99:99:99", "9999-12-31T23:59:59+00:00"]),
                 st.lists(st.one_of(st.text(max_size=30), st.integers(), st.sampled_from([at(1).isoformat(), "x"])), max_size=4))
STORED = st.dictionaries(st.sampled_from(["failures", "open_until", "probe_in_flight", "probe_expires_at", "probe_attempt_id", "backoff_seconds", "other"]),
                         JUNK, max_size=7)


@settings(max_examples=400, deadline=None, derandomize=True)
@given(stored=st.one_of(STORED, JUNK), event=st.one_of(st.builds(lambda attempt: circuits.Admit(attempt), ATTEMPTS),
                                                      st.builds(lambda attempt, outcome: circuits.Settle(attempt, outcome), ATTEMPTS, st.sampled_from(OUTCOMES))),
       seconds=st.integers(-5_000, 5_000))
def test_an_unreadable_stored_state_never_raises(stored, event, seconds):
    """Stored format of orchestration/circuits.py: whatever was stored, an attempt meets a decision, never an error."""
    state, verdict = circuits.transition(stored, event, now=at(seconds))
    assert math.isfinite(verdict.wait_seconds) and verdict.wait_seconds >= 0 and (verdict.allowed or verdict.wait_seconds > 0)
    assert state is stored or state is None or isinstance(state, dict)
    if isinstance(state, dict) and state is not stored:
        # What it writes back reads cleanly.
        circuits.transition(state, circuits.Admit("attempt_again"), now=at(seconds))


def test_a_call_whose_circuit_cannot_be_known_counts_only_if_it_was_the_probe(factory):
    """Storage of orchestration/circuits.py: a deletion redacts its run's configuration, so the circuit of a call that was not
    the probe cannot be known, and it is not counted on any circuit; a probe is found by its identity (the worker-level case
    is test_a_fenced_probe_still_settles_its_circuit[deleted])."""
    live = SimpleNamespace(owner_id=OWNER, configuration=run_configuration(Settings(), "simulated"))
    deleted = SimpleNamespace(owner_id=OWNER, configuration={"deleted": True, "mode": "simulated"})
    with factory() as session, session.begin():
        for index in range(2):
            circuits.record_outcome(session, live, "openai", ProviderFailure("timeout", retryable=True), attempt_id=f"attempt_live_{index}")
        circuits.record_outcome(session, deleted, "openai", ProviderFailure("timeout", retryable=True), attempt_id="attempt_deleted")
        stored = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment")).metadata_json["circuits"]
        assert [len(state["failures"]) for state in stored.values()] == [2]
        assert circuits.before_attempt(session, live, "openai", attempt_id="attempt_next") == circuits.Verdict(True, False, 0.0)
        # Nor is a call of a run whose saved configuration cannot name its circuit, and reporting it never raises.
        for configuration in ({"models": ["not", "a", "mapping"]}, {"credential_versions": "v1"}, ["not", "a", "mapping"]):
            circuits.record_outcome(session, SimpleNamespace(owner_id=OWNER, configuration=configuration), "openai",
                                    ProviderFailure("timeout", retryable=True), attempt_id="attempt_unnamed")
        stored = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment")).metadata_json["circuits"]
        assert [len(state["failures"]) for state in stored.values()] == [2]


def test_a_late_report_settles_only_the_probe_its_attempt_still_is(factory, monkeypatch):
    """Storage of orchestration/circuits.py: record_outcome(probe_only=True) is the report of a receipt that arrives after the
    reconciler settled its attempt. It settles the half-open probe that attempt still is, found by its identity even when its
    meeting was deleted, and for any other attempt it counts nothing, whether the circuit is closed or half-open, so no
    outcome is counted twice (the worker-level cases are
    test_a_fenced_probe_whose_call_outlasts_its_capacity_fallback_is_settled_by_its_late_receipt and
    test_a_late_receipt_counts_only_for_the_probe_it_still_is)."""
    clock = wall_clock(monkeypatch)
    live = SimpleNamespace(owner_id=OWNER, configuration=run_configuration(Settings(), "simulated"))
    deleted = SimpleNamespace(owner_id=OWNER, configuration={"deleted": True, "mode": "simulated"})
    timeout = ProviderFailure("timeout", retryable=True)
    lease = circuits.POLICY.probe_lease_seconds

    def report(run, failure, attempt_id, **options):
        with factory() as session, session.begin():
            circuits.record_outcome(session, run, "openai", failure, attempt_id=attempt_id, **options)

    def admit(attempt_id):
        with factory() as session, session.begin():
            try:
                return circuits.before_attempt(session, live, "openai", attempt_id=attempt_id)
            except ProviderFailure as refusal:
                return circuits.Verdict(False, False, refusal.retry_after)

    # Closed, two transient failures into a streak: a late outcome that is not the probe's neither adds to it nor breaks it.
    report(live, timeout, "attempt_streak_0")
    report(live, timeout, "attempt_streak_1")
    for failure in (timeout, None, ProviderFailure("refusal")):
        report(live, failure, "attempt_late", probe_only=True)
    assert admit("attempt_closed") == circuits.Verdict(True, False, 0.0)
    report(live, timeout, "attempt_streak_2")
    assert refused(admit("attempt_early"), 30)
    # Half-open with a probe in flight: another attempt's late outcome leaves it in flight.
    clock.now += timedelta(seconds=30)
    assert admit("attempt_probe") == circuits.Verdict(True, True, 0.0)
    for failure in (None, timeout):
        report(live, failure, "attempt_streak_2", probe_only=True)
    assert refused(admit("attempt_second"), lease)
    # The probe's own late outcome settles it: a failure reopens the circuit for twice its open period.
    report(live, timeout, "attempt_probe", probe_only=True)
    assert refused(admit("attempt_second"), 60)
    # A deleted meeting's probe is found by its identity, and its late answer closes the circuit; its other calls count nothing.
    clock.now += timedelta(seconds=60)
    assert admit("attempt_deleted_probe") == circuits.Verdict(True, True, 0.0)
    report(deleted, timeout, "attempt_deleted_other", probe_only=True)
    assert refused(admit("attempt_third"), lease)
    report(deleted, None, "attempt_deleted_probe", probe_only=True)
    assert admit("attempt_after") == circuits.Verdict(True, False, 0.0)


def test_an_unknown_event_or_outcome_is_refused():
    with pytest.raises(ValueError):
        circuits.transition(None, circuits.Settle("attempt_a", "sideways"), now=at(0))
    with pytest.raises(TypeError):
        circuits.transition(None, object(), now=at(0))


# --- through the worker and the reconciler ----------------------------------------------------------------------------------

HEALTHY = ("anthropic", "google")


def healthy_advisers(clock):
    return {provider: OutageAdviser(provider, clock) for provider in HEALTHY}


def half_open(factory, clock, advisers):
    """Open openai's circuit with a fast outage in a meeting of its own, then let its 30 s pass: openai's next attempt is the
    half-open probe. Returns the time the circuit opened."""
    opener = seed(factory, suffix=f"opener_{uuid4().hex[:8]}")
    openai = OutageAdviser("openai", clock, FAST_OUTAGE)
    assert run_on_clock(factory, {"openai": openai, **advisers}, opener, clock) in {"completed", "completed_with_limitations"}
    opened = openai.sent[-1][2]
    clock.now = opened + timedelta(seconds=31)
    return opened


def intake_of(factory, run_id):
    """Admit ``run_id`` and return its pending intake step."""
    with factory() as session, session.begin():
        advance_run(session, lock_work_run(session, run_id))
    with factory() as session:
        return session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake", Step.status == "pending"))


def decided(circuit, factory, provider="openai"):
    """What openai's circuit decides now for a new attempt of a meeting with the default configuration."""
    witness = SimpleNamespace(owner_id=OWNER, configuration=run_configuration(Settings(), "simulated"))
    with factory() as session, session.begin():
        return circuit.verdict(session, witness, provider)


FENCES = ("cancelled", "deleted", "finished", "lease_lapsed", "unreadable")


@pytest.mark.parametrize("answer", ["answers", "times_out"])
@pytest.mark.parametrize("fence", FENCES)
def test_a_fenced_probe_still_settles_its_circuit(circuit, factory, monkeypatch, tmp_path, fence, answer):
    """Acceptance (b): the probe's result is fenced while it is in flight, and its own outcome still decides the circuit."""
    clock = wall_clock(monkeypatch)
    advisers = healthy_advisers(clock)
    half_open(factory, clock, advisers)
    probe_run = seed(factory, suffix="probe")
    client = api_client(factory, tmp_path) if fence == "deleted" else None
    meeting_id = "meeting_probe"

    def land(provider, request):
        if fence == "cancelled":
            with factory() as session, session.begin():
                run = lock_work_run(session, probe_run)
                run.status, run.stop_reason = "cancel_requested", "user_cancellation"
        elif fence == "deleted":
            response = client.request("DELETE", f"/api/meetings/{meeting_id}", json={"command_id": str(uuid4())})
            assert response.status_code == 200, response.text
        elif fence == "finished":
            with factory() as session, session.begin():
                finalize_run(session, lock_work_run(session, probe_run), reason="active_deadline_exceeded")
        elif fence == "lease_lapsed":
            # A call longer than the step's 150 s lease, whose heartbeat never proved the worker's authority.
            clock.now += timedelta(seconds=160)
        else:
            # A saved step of the probe's own role becomes unreadable, which its receipt reads whether the call answered or failed.
            with factory() as session, session.begin():
                session.add(Step(id="step_unreadable", run_id=probe_run, stage="intake", role_slot_id="intake", stage_iteration=1, provider="google",
                                 status="failed", result_json={}))
                session.flush()
                session.execute(text("UPDATE steps SET result_json=:raw WHERE id=:id"), {"raw": '{"UNREADABLE":', "id": "step_unreadable"})

    prober = OutageAdviser("openai", clock, {("intake", 1): ("timeout", 30)} if answer == "times_out" else None, during=land)
    intake = intake_of(factory, probe_run)
    outcome = execute_step(intake, session_factory=factory, adapter_registry={"openai": prober, **advisers})
    assert prober.calls == 1
    assert outcome["status"] == ("receipt_persisted_state_unavailable" if fence == "unreadable" else "late_result_fenced")
    with factory() as session:
        attempt = session.scalar(select(Attempt).where(Attempt.run_id == probe_run))
        assert attempt.completed_at is not None and attempt.status == ("succeeded" if answer == "answers" else "unknown")
    now = decided(circuit, factory)
    if answer == "answers":
        assert now.allowed and now.probe is False
    else:
        assert refused(now, 60)


LATE_FENCES = ("cancelled", "finished", "deleted")


@pytest.mark.parametrize("answer", ["answers", "times_out"])
@pytest.mark.parametrize("fence", LATE_FENCES)
def test_a_fenced_probe_whose_call_outlasts_its_capacity_fallback_is_settled_by_its_late_receipt(circuit, factory, monkeypatch, tmp_path, fence, answer):
    """The probe's meeting ends while its call is in flight, and the call outlasts the 150 s capacity fallback, after which
    the reconciler settles its attempt as unknown. No heartbeat runs for a finished run's step, so that says nothing about
    its worker: the probe stays in flight, no second probe is admitted, and its own outcome, which its receipt reports late,
    decides the circuit."""
    from round_robin.dispatcher.service import reconcile_once
    clock = wall_clock(monkeypatch)
    advisers = healthy_advisers(clock)
    half_open(factory, clock, advisers)
    probe_run = seed(factory, suffix="probe")
    client = api_client(factory, tmp_path) if fence == "deleted" else None
    seen = {}

    def outlast_the_fallback(provider, request):
        admitted = clock.now
        if fence == "cancelled":
            with factory() as session, session.begin():
                run = lock_work_run(session, probe_run)
                run.status, run.stop_reason = "cancel_requested", "user_cancellation"
            reconcile_once(session_factory=factory)
        elif fence == "finished":
            with factory() as session, session.begin():
                finalize_run(session, lock_work_run(session, probe_run), reason="active_deadline_exceeded")
        else:
            response = client.request("DELETE", "/api/meetings/meeting_probe", json={"command_id": str(uuid4())})
            seen["deleted"] = response.status_code
            reconcile_once(session_factory=factory)
        clock.now = admitted + timedelta(seconds=160)
        reconcile_once(session_factory=factory)
        with factory() as session:
            attempt = session.scalar(select(Attempt).where(Attempt.run_id == probe_run))
            seen["attempt"] = (attempt.status, attempt.usage_certainty, attempt.id)
            seen["run"] = session.get(Run, probe_run).status
        seen["circuit"] = decided(circuit, factory)
        with factory() as session:
            seen["probe"] = circuit.probe_of(session, SimpleNamespace(owner_id=OWNER, configuration=run_configuration(Settings(), "simulated")), "openai")
        if answer == "answers":
            clock.now += timedelta(seconds=55)

    prober = OutageAdviser("openai", clock, {("intake", 1): ("timeout", 60)} if answer == "times_out" else None, during=outlast_the_fallback)
    outcome = execute_step(intake_of(factory, probe_run), session_factory=factory, adapter_registry={"openai": prober, **advisers})
    assert prober.calls == 1 and seen.get("deleted", 200) == 200 and seen["run"] in TERMINAL
    # 160 s after the admission the reconciler settled the attempt's usage as unknown, and the probe is still in flight, for
    # the rest of its lease: it was not abandoned.
    status, certainty, attempt_id = seen["attempt"]
    assert (status, certainty) == ("unknown", "unknown")
    assert refused(seen["circuit"], circuit.policy.probe_lease_seconds - 160) and seen["probe"] == attempt_id
    # The receipt arrives after that, 215 s after the admission with an answer or 220 s with a 60 s timeout, and settles it.
    assert outcome == {"status": "late_usage_reconciled" if answer == "answers" else "already_persisted"}
    now = decided(circuit, factory)
    if answer == "times_out":
        assert refused(now, 60)
        return
    assert now.allowed and now.probe is False
    # The circuit is closed, so the next meeting's openai calls are all sent: none is refused, moved or kept waiting.
    following = seed(factory, suffix="following")
    later = OutageAdviser("openai", clock)
    assert run_on_clock(factory, {"openai": later, **advisers}, following, clock) == "completed"
    with factory() as session:
        refusals = [event.payload for event in session.scalars(select(Event).where(Event.run_id == following))
                    if event.payload.get("error_code") == "circuit_open" or event.payload.get("reason") == "circuit_open"]
    assert refusals == [] and [stage for run_id, stage, _ in later.sent if run_id == following][:2] == ["intake", "proposal"]


@pytest.mark.parametrize("where", ["running_run", "finished_run"])
def test_a_lost_workers_probe_is_abandoned_by_the_heartbeat_rule_or_its_lease(circuit, factory, monkeypatch, where):
    """The worker dies with the probe in flight. A running run's step lease lapses with no beat proving the worker's
    authority, so the reconciler abandons the probe under JOB-12 and the circuit reopens at once. A finished run's step has
    no heartbeat, so nothing tells its dead worker from a live slow call: the reconciler settles the attempt's usage at the
    150 s capacity fallback, but the probe is held until its lease ends, and is abandoned then."""
    from round_robin.dispatcher.service import reconcile_once
    clock = wall_clock(monkeypatch)
    advisers = healthy_advisers(clock)
    half_open(factory, clock, advisers)
    probe_run = seed(factory, suffix="lost")
    admitted = []

    def lose_worker(provider, request):
        admitted.append(clock.now)
        raise SystemExit("the worker process died with the probe in flight")

    intake = intake_of(factory, probe_run)
    with pytest.raises(SystemExit):
        execute_step(intake, session_factory=factory, adapter_registry={"openai": OutageAdviser("openai", clock, during=lose_worker), **advisers})
    lease = circuit.policy.probe_lease_seconds
    assert refused(decided(circuit, factory), lease)
    if where == "finished_run":
        with factory() as session, session.begin():
            run = lock_work_run(session, probe_run)
            run.status, run.stop_reason = "cancel_requested", "user_cancellation"
            finalize_cancelled_safely(session, run)
    clock.now = admitted[0] + timedelta(seconds=151)
    reconcile_once(session_factory=factory)
    with factory() as session:
        attempt = session.scalar(select(Attempt).where(Attempt.run_id == probe_run))
        assert (attempt.status, attempt.usage_certainty) == ("unknown", "unknown")
        assert (where == "finished_run") is (session.get(Run, probe_run).stop_reason == "user_cancellation")
    if where == "running_run":
        assert refused(decided(circuit, factory), 60)
        return
    assert refused(decided(circuit, factory), lease - 151)
    clock.now = admitted[0] + timedelta(seconds=lease - 0.001)
    reconcile_once(session_factory=factory)
    assert refused(decided(circuit, factory), 0.001)
    clock.now = admitted[0] + timedelta(seconds=lease)
    assert refused(decided(circuit, factory), 60)


def test_a_probe_abandoned_under_the_heartbeat_rule_is_not_reclosed_by_its_late_answer(circuit, factory, monkeypatch):
    """JOB-12's exception: a running run's probe whose call outlasts its step's 150 s lease with no beat proving the worker's
    authority is abandoned by the reconciler, which reopens the circuit at once; the call's later answer no longer counts."""
    from round_robin.dispatcher.service import reconcile_once
    clock = wall_clock(monkeypatch)
    advisers = healthy_advisers(clock)
    half_open(factory, clock, advisers)
    probe_run = seed(factory, suffix="expired")
    seen = {}

    def outlast_the_lease(provider, request):
        clock.now += timedelta(seconds=160)
        with factory() as session:
            seen["run"] = session.get(Run, probe_run).status
        reconcile_once(session_factory=factory)
        seen["circuit"] = decided(circuit, factory)
        with factory() as session:
            seen["step"] = session.scalar(select(Step.error_code).where(Step.run_id == probe_run, Step.stage == "intake", Step.provider == "openai"))
        clock.now += timedelta(seconds=5)

    prober = OutageAdviser("openai", clock, during=outlast_the_lease)
    outcome = execute_step(intake_of(factory, probe_run), session_factory=factory, adapter_registry={"openai": prober, **advisers})
    # The run was running when the reconciler found the step's lease lapsed, and _expire_step settled it (JOB-12).
    assert prober.calls == 1 and (seen["run"], seen["step"]) == ("running", "worker_lost_after_authorization")
    assert refused(seen["circuit"], 60)
    assert outcome == {"status": "late_usage_reconciled"}
    assert refused(decided(circuit, factory), 55)


def test_a_late_receipt_counts_only_for_the_probe_it_still_is(circuit, factory, monkeypatch):
    """A cancelled meeting's openai call, not a probe, times out after the reconciler settled its attempt at the capacity
    fallback. Two other transient failures were recorded just before its late receipt, so a third would open the circuit:
    the late outcome is not counted, because it was not the probe, and the circuit stays closed."""
    from round_robin.dispatcher.service import reconcile_once
    clock = wall_clock(monkeypatch)
    advisers = healthy_advisers(clock)
    slow_run = seed(factory, suffix="slow")
    live = SimpleNamespace(owner_id=OWNER, configuration=run_configuration(Settings(), "simulated"))
    seen = {}

    def fail_twice_before_the_receipt(provider, request):
        with factory() as session, session.begin():
            run = lock_work_run(session, slow_run)
            run.status, run.stop_reason = "cancel_requested", "user_cancellation"
        reconcile_once(session_factory=factory)
        clock.now += timedelta(seconds=160)
        reconcile_once(session_factory=factory)
        with factory() as session:
            attempt = session.scalar(select(Attempt).where(Attempt.run_id == slow_run))
            seen["attempt"] = (attempt.status, attempt.usage_certainty)
        with factory() as session, session.begin():
            for index in range(2):
                circuits.record_outcome(session, live, "openai", ProviderFailure("timeout", retryable=True), attempt_id=f"attempt_other_{index}")

    prober = OutageAdviser("openai", clock, {("intake", 1): ("timeout", 30)}, during=fail_twice_before_the_receipt)
    assert decided(circuit, factory).probe is False
    outcome = execute_step(intake_of(factory, slow_run), session_factory=factory, adapter_registry={"openai": prober, **advisers})
    assert seen["attempt"] == ("unknown", "unknown") and outcome == {"status": "already_persisted"}
    now = decided(circuit, factory)
    assert now.allowed and now.probe is False


def test_the_worker_names_its_probe(circuit, factory, monkeypatch):
    clock = wall_clock(monkeypatch)
    advisers = healthy_advisers(clock)
    half_open(factory, clock, advisers)
    probe_run = seed(factory, suffix="named")
    seen = []

    def look(provider, request):
        with factory() as session:
            run = session.get(Run, probe_run)
            attempt = session.scalar(select(Attempt).where(Attempt.run_id == probe_run))
            seen.append((circuit.probe_of(session, run, "openai"), attempt.id))

    execute_step(intake_of(factory, probe_run), session_factory=factory, adapter_registry={"openai": OutageAdviser("openai", clock, during=look), **advisers})
    (named, attempt_id), = seen
    assert named == attempt_id and attempt_id.startswith("attempt_")
    with factory() as session:
        assert circuit.probe_of(session, session.get(Run, probe_run), "openai") is None


def test_a_probe_the_worker_never_sent_frees_the_slot_for_its_retry(circuit, factory, monkeypatch):
    """The authorization's commit used the rest of the task, so the probe was not sent (task_time_exhausted): its retry, in a
    fresh task, is the probe."""
    from round_robin.worker.app import CLEANUP_SECONDS, MODEL_CALL_SOFT_TIME_LIMIT, PERSISTENCE_SECONDS
    clock = wall_clock(monkeypatch)
    advisers = healthy_advisers(clock)
    half_open(factory, clock, advisers)
    probe_run = seed(factory, suffix="unsent")
    monotonic = SimpleNamespace(now=1_000.0, delay=[MODEL_CALL_SOFT_TIME_LIMIT - PERSISTENCE_SECONDS - CLEANUP_SECONDS - 20])
    monkeypatch.setattr(tasks, "time", SimpleNamespace(monotonic=lambda: monotonic.now, sleep=lambda seconds: None))
    authorize = tasks.authorize_operation

    def slow_commit(*arguments, **options):
        operation = authorize(*arguments, **options)
        if monotonic.delay:
            monotonic.now += monotonic.delay.pop(0)
        return operation

    monkeypatch.setattr(tasks, "authorize_operation", slow_commit)
    openai = OutageAdviser("openai", clock)
    intake = intake_of(factory, probe_run)
    assert execute_step(intake, session_factory=factory, adapter_registry={"openai": openai, **advisers})["status"] == "persisted"
    with factory() as session:
        step = session.get(Step, intake)
        assert (step.status, step.error_code, openai.calls) == ("pending", "task_time_exhausted", 0)
    # Still half-open: the retry, once its 2.5 s wait has passed, is admitted as the probe and its answer closes the circuit.
    assert decided(circuit, factory).probe is True
    clock.now += timedelta(seconds=3)
    assert execute_step(intake, session_factory=factory, adapter_registry={"openai": openai, **advisers})["status"] == "persisted"
    assert openai.calls == 1
    now = decided(circuit, factory)
    assert now.allowed and now.probe is False


@pytest.mark.parametrize("unsaveable", ["request", "configuration"])
def test_a_denied_authorization_never_commits_a_phantom_probe(circuit, factory, monkeypatch, unsaveable):
    """The half-open probe's request, or the configuration saved with its attempt, cannot be saved (invalid_saved_request).
    The authorization is denied before the circuit or the ledger sees it: nothing is sent, no probe is admitted for an
    attempt that never exists, and no reservation is left without an attempt, so the circuit stays half-open with its slot
    free."""
    clock = wall_clock(monkeypatch)
    advisers = healthy_advisers(clock)
    half_open(factory, clock, advisers)
    probe_run = seed(factory, suffix="unsaveable")
    digest = tasks._saved_packet_digest

    def saved_digest(value):
        configuration = isinstance(value, dict) and "execution_fence" in value
        return None if configuration is (unsaveable == "configuration") else digest(value)

    monkeypatch.setattr(tasks, "_saved_packet_digest", saved_digest)
    openai = OutageAdviser("openai", clock)
    intake = intake_of(factory, probe_run)
    assert execute_step(intake, session_factory=factory, adapter_registry={"openai": openai, **advisers}) == {"status": "policy_blocked", "code": "invalid_saved_request"}
    now = decided(circuit, factory)
    assert openai.calls == 0 and now.allowed and now.probe is True
    with factory() as session:
        assert (session.get(Step, intake).status, session.get(Step, intake).error_code) == ("failed", "invalid_saved_request")
        assert session.scalar(select(Attempt.id).where(Attempt.run_id == probe_run)) is None
        assert [operation.kind for operation in session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == probe_run))
                if operation.kind == "model"] == []


# --- (c) a proposal waits out an open circuit when it can -------------------------------------------------------------------

def test_a_proposal_with_enough_time_waits_out_an_open_circuit(circuit, factory, monkeypatch):
    """Acceptance (c): the meeting starts while openai's circuit is open for 30 s. Its intake, a moderator role, moves to its
    fallback provider at once; its openai proposal waits for the rest of the open period, is sent as the probe, and its
    answer closes the circuit, so the synthesis goes to openai."""
    clock = wall_clock(monkeypatch)
    advisers = healthy_advisers(clock)
    opener = seed(factory, suffix="opener")
    failing = OutageAdviser("openai", clock, FAST_OUTAGE)
    run_on_clock(factory, {"openai": failing, **advisers}, opener, clock)
    opened = failing.sent[-1][2]
    clock.now += timedelta(seconds=4)
    meeting = seed(factory, suffix="waits")
    openai = OutageAdviser("openai", clock)
    assert run_on_clock(factory, {"openai": openai, **advisers}, meeting, clock) == "completed"
    with factory() as session:
        steps = {step.stage if step.stage != "proposal" else f"proposal {step.role_slot_id}": step
                 for step in session.scalars(select(Step).where(Step.run_id == meeting))}
        events = [(event.event_type, event.payload) for event in session.scalars(select(Event).where(Event.run_id == meeting).order_by(Event.sequence))]
    waits = [payload for kind, payload in events if kind == "step.retry_scheduled" and payload["error_code"] == "circuit_open" and payload["retry_after_seconds"] > 0]
    moved = [payload for kind, payload in events if kind == "role.reassigned" and payload["reason"] == "circuit_open"]
    assert [(move["original_provider"], move["provider"]) for move in moved] == [("openai", "anthropic")]
    assert steps["intake"].provider == "anthropic"
    assert [wait["step_id"] for wait in waits] == [steps["proposal openai"].id] and 0 < waits[0]["retry_after_seconds"] < 30
    sent = {stage: [(moment - opened).total_seconds() for run_id, sent_stage, moment in openai.sent if run_id == meeting and sent_stage == stage]
            for stage in ("intake", "proposal", "synthesis")}
    assert sent["intake"] == [] and sent["proposal"] == [pytest.approx(30)] and len(sent["synthesis"]) == 1
    proposal = steps["proposal openai"]
    assert (proposal.status, proposal.calls, proposal.infrastructure_claims) == ("succeeded", 1, 2)
    assert steps["synthesis"].provider == "openai"
    now = decided(circuit, factory)
    assert now.allowed and now.probe is False


def test_a_proposal_does_not_idle_its_meeting_for_a_reopened_circuit(circuit, factory, monkeypatch):
    """The registered slow_probe outage: openai's half-open probe times out, which reopens its circuit for 60 s. The next
    meeting starts a second later, while every openai call would still hang. Its intake moves to its fallback provider at
    once, and its openai proposal, which meets the reopened circuit, neither waits nor makes a call, so the meeting ends at
    once with the other two proposals. Waiting for the reopened period (59 s) only sent the proposal into the outage: it
    cost the meeting a paid call, three claims and 151.5 s, for the same ending."""
    clock = wall_clock(monkeypatch)
    advisers = healthy_advisers(clock)
    first = seed(factory, suffix="first")
    assert run_on_clock(factory, {"openai": OutageAdviser("openai", clock, SLOW_PROBE), **advisers}, first, clock) == "completed_with_limitations"
    assert refused(decided(circuit, factory), 60)
    clock.now += timedelta(seconds=1)
    started = clock.now
    second = seed(factory, suffix="second")
    hanging = OutageAdviser("openai", clock, hang=True)
    status = run_on_clock(factory, {"openai": hanging, **advisers}, second, clock)
    with factory() as session:
        run = session.get(Run, second)
        proposal = session.scalar(select(Step).where(Step.run_id == second, Step.stage == "proposal", Step.role_slot_id == "openai"))
        waits = [event.payload for event in session.scalars(select(Event).where(Event.run_id == second, Event.event_type == "step.retry_scheduled"))
                 if event.payload.get("retry_after_seconds", 0) > 0]
    assert [stage for run_id, stage, _ in hanging.sent if run_id == second] == []
    assert (proposal.status, proposal.error_code, proposal.calls, proposal.infrastructure_claims) == ("failed", "circuit_open", 0, 1)
    assert waits == [] and clock.now == started
    assert (status, run.stop_reason) == ("completed_with_limitations", "protocol_complete")


def plan(planner, stage, failure, *, remaining=450.0, calls=0, claims=1, invalid_clock=False):
    configuration = {"limits": {"max_calls_per_step": 2, "active_seconds": 600}, "finish_policy": {"reserved_active_seconds": 190},
                     "fallbacks": {name: ["openai", "anthropic", "google"] for name in ("intake", "synthesis", "audit")}}
    if invalid_clock:
        configuration["active_clock_invalid"] = True
    run = SimpleNamespace(configuration=configuration, active_seconds=600 - remaining, active_started_at=None)
    step = SimpleNamespace(stage=stage, provider="openai", calls=calls, infrastructure_claims=claims)
    return planner(run, step, failure, synthesizer="anthropic", logical_calls=calls, logical_claims=claims)


def longest_wait(remaining):
    """The longest wait after which a proposal still gets its minimum viable deadline, by protocol.recovery_fits."""
    waits = [wait / 10 for wait in range(0, 6000) if recovery_fits(stage="proposal", remaining_seconds=remaining, wait_seconds=wait / 10,
                                                                    policy=pinned_policy({}))]
    return max(waits) if waits else None


@pytest.mark.parametrize("remaining", [600.0, 450.0, 300.0, 280.0])
def test_a_proposal_waits_only_for_a_short_open_circuit_that_fits(planner, remaining):
    """A proposal waits for exactly the time the circuit names, but only for a short open circuit, at most its first open
    period, and only when the call it then sends still gets its minimum viable deadline. A longer wait is a reopened circuit
    or another attempt's probe in flight, which promises nothing."""
    longest = longest_wait(remaining)
    for wait in (0.5, 29.5, 30.0, 30.001, 59.0, 449.0, 600.0):
        recovered = plan(planner, "proposal", ProviderFailure("circuit_open", may_have_sent=False, retry_after=wait), remaining=remaining)
        waits = wait <= FIRST_OPEN_SECONDS and longest is not None and wait <= longest
        assert recovered == (Recovery(True, wait) if waits else Recovery(False))
    # Each kind of wait is met at least once, so the cap, and not the fit alone, decides the longer ones.
    if remaining >= 450:
        assert longest >= 59.0


@pytest.mark.parametrize("wait", [None, float("nan"), float("inf"), -1.0, True])
def test_a_proposal_does_not_wait_for_a_circuit_that_names_no_usable_wait(planner, wait):
    assert plan(planner, "proposal", ProviderFailure("circuit_open", may_have_sent=False, retry_after=wait)) == Recovery(False)


def test_a_proposal_waits_only_within_its_claims_and_calls_and_never_on_a_regressed_clock(planner):
    failure = ProviderFailure("circuit_open", may_have_sent=False, retry_after=20.0)
    assert plan(planner, "proposal", failure, claims=2).retry
    assert plan(planner, "proposal", failure, claims=3) == Recovery(False)
    assert plan(planner, "proposal", failure, calls=2, claims=2) == Recovery(False)
    assert plan(planner, "proposal", failure, invalid_clock=True) == Recovery(False, clock_regressed=True)


@pytest.mark.parametrize("stage", ["intake", "synthesis", "audit"])
@pytest.mark.parametrize("wait", [None, 20.0, 600.0])
def test_a_moderator_refused_by_an_open_circuit_moves_to_its_fallback_at_once(planner, stage, wait):
    recovered = plan(planner, stage, ProviderFailure("circuit_open", may_have_sent=False, retry_after=wait))
    assert recovered.retry and recovered.delay_seconds == 0 and recovered.fallback_provider not in (None, "openai")


# --- the manual Retry's codes -----------------------------------------------------------------------------------------------

def test_every_manual_retry_code_is_one_the_product_sets():
    source_root = Path(__file__).resolve().parents[2] / "src" / "round_robin"
    source = "\n".join(path.read_text(encoding="utf-8") for path in sorted(source_root.rglob("*.py"))
                       if path.relative_to(source_root).as_posix() != "orchestration/policies.py")
    unset = sorted(code for code in MANUAL_RETRY_CODES if not re.search(rf"[\"']{re.escape(code)}[\"']", source))
    assert unset == []
    assert not {"rate_limited", "server_error", "provider_unavailable", "worker_lost", "persistence_failed"} & MANUAL_RETRY_CODES
