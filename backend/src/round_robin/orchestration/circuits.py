"""Persisted scoped circuit state; probes are ordinary counted authorizations.

One circuit per configured provider, model and credential version, shared by the whole deployment (the deployment policy
bucket). transition() is its state machine, pure and without storage, so the council gateway's provider health
(rd-45, gateway/health.py) reuses it unchanged over its own table. before_attempt() and record_outcome() are its storage:
each locks the deployment bucket, applies one event and writes the state back only when it changed.

- Closed: three consecutive transient failures within 60 seconds open the circuit for 30 seconds. A success or any other
  failure breaks the streak; a call that never reached the provider, or whose outcome is unknown, does not.
- Open: every attempt is refused until the open period ends.
- Half-open: the next attempt is the one probe, and every other attempt is refused while it is in flight. The probe's own
  outcome decides: a success closes the circuit, and any failure, or an outcome nobody will learn because no live worker
  can still answer for the probe (an abandoned probe, below), reopens it for twice its last open period, up to 10
  minutes (IMPROVEMENT_PLAN 4.6). A probe that provably never reached the provider (refused before sending by the worker
  or the adapter, not a failure to connect) only frees the slot.
- Only the probe's outcome changes an open or half-open circuit; the late outcome of a call admitted before the circuit
  opened is ignored.
- The worker's receipt reports each call's outcome at most once, right after it settles the attempt's usage and before
  any fence, so a result that is kept, fenced, discarded or unreadable still reports what the provider did. A receipt
  that arrives after the reconciler settled its attempt reports only to settle the probe that attempt still is
  (record_outcome's ``probe_only``); no other late outcome is counted.
- A probe is abandoned only when no live worker can still answer for it. The reconciler abandons a running run's probe
  when its step's lease lapsed with no beat proving the worker's authority for 150 seconds (FAILURE_HANDLING.md JOB-12);
  that worker's late answer no longer counts. A finished run's step has no heartbeat, so the reconciler's settlement of
  its call at the 150-second capacity fallback says nothing about its worker and tells the circuit nothing: that probe is
  settled by its receipt, even a late one, or abandoned when the model-call task's hard time limit has passed since it
  was admitted (its lease), after which no live worker can still hold it.

(orchestration-control-11; docs/adr/0020-a-half-open-circuit-is-decided-by-its-one-probe.md)
"""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import hashlib
import math

from round_robin.database.models import utcnow
from round_robin.database.services import lock_policies
from round_robin.providers.base import ProviderFailure
from .budget import aware


TRANSIENT = {"timeout", "rate_limit", "transient", "connection_failure", "transport_failure"}

#: How one settled call ended, as its circuit counts it (outcome_of).
SUCCESS, TRANSIENT_FAILURE, FAILURE, NOT_SENT, ABANDONED = "success", "transient", "failure", "not_sent", "abandoned"
OUTCOMES = (SUCCESS, TRANSIENT_FAILURE, FAILURE, NOT_SENT, ABANDONED)


@dataclass(frozen=True)
class CircuitPolicy:
    #: A streak counts the transient failures of the last ``window_seconds``.
    window_seconds: float = 60
    #: Consecutive transient failures within the window that open a closed circuit.
    threshold: int = 3
    #: The first open period, doubled after each failed or abandoned probe up to ``max_open_seconds`` (IMPROVEMENT_PLAN 4.6).
    open_seconds: float = 30
    max_open_seconds: float = 600
    #: How long an admitted probe may stay without an outcome before it counts as abandoned: the model-call task's hard
    #: time limit (worker/app.py MODEL_CALL_TIME_LIMIT; a test keeps it at least that), after which no live worker still holds
    #: it. Only a running run's lost worker is settled sooner, by the reconciler under JOB-12 once no beat has proved its
    #: authority for 150 seconds; a finished run's probe waits for its receipt or for this lease.
    probe_lease_seconds: float = 450


POLICY = CircuitPolicy()


@dataclass(frozen=True)
class Admit:
    """An attempt asks to be sent, before its authorization. ``attempt_id`` None is an anonymous attempt (below)."""
    attempt_id: str | None


@dataclass(frozen=True)
class Settle:
    """An attempt settled with ``outcome`` (one of OUTCOMES). It settles the probe only when it is the probe's own
    attempt: the same identity, or both anonymous. The worker and the reconciler always name the attempt; an anonymous
    caller (the audit's unit probes) settles only an anonymous probe."""
    attempt_id: str | None
    outcome: str


@dataclass(frozen=True)
class Verdict:
    """What the circuit decided about an Admit: whether the attempt may be sent, whether it is the half-open probe, and,
    when refused, the seconds until the circuit next changes on its own (its open period ends, or its probe is
    abandoned)."""
    allowed: bool = True
    probe: bool = False
    wait_seconds: float = 0.0


@dataclass(frozen=True)
class _State:
    failures: tuple = ()
    open_until: datetime | None = None
    backoff: float = 0.0
    probe: bool = False
    probe_id: str | None = None
    probe_expires_at: datetime | None = None


def _instant(value):
    """A stored ISO time as an aware datetime, or None when it is absent or unreadable."""
    if not isinstance(value, str):
        return None
    try:
        return aware(datetime.fromisoformat(value))
    except (ValueError, OverflowError):
        return None


def _read(state, now, policy):
    """The stored state, read defensively: an unreadable time never raises. An unreadable open time counts as already
    passed, and an unreadable probe expiry as expired now, so the next attempt meets a decision rather than an error."""
    stored = state if isinstance(state, Mapping) else {}
    values = stored.get("failures")
    failures = tuple(sorted(instant for instant in (_instant(value) for value in (values if isinstance(values, (list, tuple)) else ()))
                            if instant is not None))
    if not stored.get("open_until"):
        return _State(failures=failures)
    open_until = _instant(stored.get("open_until")) or now
    backoff = stored.get("backoff_seconds")
    if (type(backoff) not in (int, float) or not math.isfinite(backoff)
            or not policy.open_seconds <= backoff <= policy.max_open_seconds):
        # A circuit opened before backoff was recorded was in its first open period.
        backoff = policy.open_seconds
    if stored.get("probe_in_flight") is not True:
        return _State(failures, open_until, backoff)
    probe_id = stored.get("probe_attempt_id")
    # A probe admitted before probes had an identity is anonymous: the worker and the reconciler, which always name their
    # attempt, never settle it, so its lease does.
    return _State(failures, open_until, backoff, True, probe_id if isinstance(probe_id, str) else None,
                  _instant(stored.get("probe_expires_at")) or now)


def _write(current):
    if current.open_until is None and not current.failures:
        return None
    written = {"failures": [instant.isoformat() for instant in current.failures], "probe_in_flight": current.probe}
    if current.open_until is not None:
        written["open_until"] = current.open_until.isoformat()
        written["backoff_seconds"] = current.backoff
        if current.probe:
            written["probe_expires_at"] = current.probe_expires_at.isoformat()
            if current.probe_id is not None:
                written["probe_attempt_id"] = current.probe_id
    return written


def _reopen(current, *, at, policy):
    """A failed or abandoned probe: the circuit opens again at ``at`` for twice its last open period, up to the maximum."""
    backoff = min(policy.max_open_seconds, current.backoff * 2)
    return replace(current, open_until=at + timedelta(seconds=backoff), backoff=backoff, probe=False, probe_id=None, probe_expires_at=None)


def _seconds(later, now):
    return max(0.0, (later - now).total_seconds())


def transition(state, event, *, now, policy=POLICY):
    """Apply one event to one circuit's stored state: pure, with no storage and no clock of its own.

    ``state`` is the stored mapping (None when the circuit has none), ``event`` an Admit or a Settle, and ``now`` an aware
    time. Returns ``(state, verdict)``: the state to store (None when there is nothing to keep; the same ``state`` object
    when nothing changed) and the Verdict of an Admit (an allowing Verdict for a Settle). The rules are in the module
    docstring.
    """
    now = aware(now)
    current, changed, verdict = _read(state, now, policy), False, Verdict()
    if current.probe and current.probe_expires_at <= now:
        # The probe's lease ended without an outcome: it was abandoned then, and the circuit reopened at that moment.
        current, changed = _reopen(current, at=current.probe_expires_at, policy=policy), True
    if isinstance(event, Admit):
        if current.open_until is None:
            pass
        elif current.probe:
            verdict = Verdict(False, wait_seconds=_seconds(current.probe_expires_at, now))
        elif now < current.open_until:
            verdict = Verdict(False, wait_seconds=_seconds(current.open_until, now))
        else:
            # Half-open: this attempt is the one probe.
            current = replace(current, probe=True, probe_id=event.attempt_id, probe_expires_at=now + timedelta(seconds=policy.probe_lease_seconds))
            changed, verdict = True, Verdict(True, probe=True)
    elif isinstance(event, Settle):
        if event.outcome not in OUTCOMES:
            raise ValueError(f"unknown circuit outcome {event.outcome!r}")
        if current.probe and event.attempt_id == current.probe_id:
            if event.outcome == SUCCESS:
                current = _State()
            elif event.outcome == NOT_SENT:
                # Nothing reached the provider: the slot is free again and the circuit stays half-open.
                current = replace(current, probe=False, probe_id=None, probe_expires_at=None)
            else:
                current = _reopen(current, at=now, policy=policy)
            changed = True
        elif current.open_until is not None:
            # Only the probe decides an open or half-open circuit: a call admitted before it opened is ignored.
            pass
        elif event.outcome in (SUCCESS, FAILURE):
            # A non-transient outcome breaks the consecutive streak.
            changed, current = bool(current.failures), _State()
        elif event.outcome == TRANSIENT_FAILURE:
            streak = [instant for instant in current.failures if instant >= now - timedelta(seconds=policy.window_seconds)] + [now]
            current = _State(failures=tuple(streak[-policy.threshold:]))
            if len(streak) >= policy.threshold:
                current = replace(current, open_until=now + timedelta(seconds=policy.open_seconds), backoff=policy.open_seconds)
            changed = True
        # A closed circuit learns nothing from a call that never reached the provider, or whose outcome is unknown.
    else:
        raise TypeError(f"unknown circuit event {event!r}")
    return (_write(current) if changed else state), verdict


def outcome_of(failure=None, *, abandoned=False):
    """How a settled call ended, as its circuit counts it: abandoned (its worker was lost, so its outcome stays unknown), a
    success (the provider answered, whatever then happened to the answer), a transient failure (a failure to connect counts,
    sent or not), a call that provably never reached the provider (``may_have_sent`` False: the worker's or the adapter's
    own refusal before sending, such as task_time_exhausted or context_limit, which says nothing about the provider), or any
    other failure."""
    if abandoned:
        return ABANDONED
    if failure is None:
        return SUCCESS
    if failure.code in TRANSIENT:
        return TRANSIENT_FAILURE
    if not failure.may_have_sent:
        return NOT_SENT
    return FAILURE


def _scope(run, provider):
    model = run.configuration.get("models", {}).get(provider, provider)
    credential = run.configuration.get("credential_versions", {}).get(provider, run.configuration.get("version", "simulated"))
    return hashlib.sha256(f"{provider}:{model}:{credential}".encode()).hexdigest()


def _circuits(bucket):
    stored = bucket.metadata_json.get("circuits", {})
    return dict(stored) if isinstance(stored, dict) else {}


def _store(bucket, circuits, scope, state):
    if state == circuits.get(scope):
        return
    if state is None:
        circuits.pop(scope, None)
    else:
        circuits[scope] = state
    bucket.metadata_json = {**bucket.metadata_json, "circuits": circuits}


def before_attempt(session, run, provider, *, attempt_id=None):
    """Admit ``attempt_id`` on ``run``'s circuit for ``provider``, or refuse it with ProviderFailure("circuit_open").

    The worker calls it in the savepoint of the attempt's authorization, with the attempt's identity, so a denied
    authorization never commits a phantom probe and the probe is settled by its own outcome. The refusal's
    ``retry_after`` is the seconds until the circuit next changes on its own (Verdict).
    """
    bucket, _ = lock_policies(session, run.owner_id)
    circuits = _circuits(bucket)
    scope = _scope(run, provider)
    state, verdict = transition(circuits.get(scope), Admit(attempt_id), now=utcnow())
    _store(bucket, circuits, scope, state)
    if not verdict.allowed:
        raise ProviderFailure("circuit_open", may_have_sent=False, cost_usd=None, retry_after=verdict.wait_seconds)
    return verdict


def record_outcome(session, run, provider, failure=None, *, attempt_id=None, abandoned=False, probe_only=False):
    """Tell the circuit how ``attempt_id`` on ``provider`` ended, counting each call at most once.

    ``failure`` is the call's ProviderFailure, or None when the provider answered; ``abandoned`` marks a call whose worker
    was lost, so its outcome stays unknown. A half-open probe is found by its own identity, so it settles even when its
    run's configuration was redacted by a deletion. Another call of such a run, or of a run whose saved configuration
    cannot name a circuit, is not counted: its circuit cannot be known, and the receipt that reports it must still commit.
    ``probe_only`` is a late receipt's report: the reconciler settled its attempt first, as a finished run's call past its
    150-second capacity fallback or as a lost worker's call (JOB-12). Its outcome then settles only the probe that
    attempt still is, and is otherwise not counted, so no outcome is counted twice.
    """
    bucket, _ = lock_policies(session, run.owner_id)
    circuits = _circuits(bucket)
    scope = None if attempt_id is None else next(
        (key for key, value in circuits.items()
         if isinstance(value, dict) and value.get("probe_in_flight") is True and value.get("probe_attempt_id") == attempt_id), None)
    if scope is None:
        if probe_only or not isinstance(run.configuration, dict) or run.configuration.get("deleted") is True:
            return
        try:
            scope = _scope(run, provider)
        except (AttributeError, TypeError):
            return
    state, _ = transition(circuits.get(scope), Settle(attempt_id, outcome_of(failure, abandoned=abandoned)), now=utcnow())
    _store(bucket, circuits, scope, state)
