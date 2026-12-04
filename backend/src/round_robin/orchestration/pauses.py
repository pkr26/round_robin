"""Account durability outages without renewing execution or funding authority.

Call mutating helpers under the usual deployment-policy, owner-policy, run lock
order. Read helpers only inspect state. Executor leases and admission tickets
always retain their original wall-clock bounds.
"""

from dataclasses import dataclass
from datetime import datetime
import logging

from sqlalchemy import select

from round_robin.database.models import PolicyBucket, Run, utcnow
from round_robin.database.services import lock_policies
from .budget import BudgetDenied, active_elapsed, aware, freeze_active


PAUSE_KEY = "durability_pause"
_ACTIVE_STATUSES = {"queued", "running", "awaiting_input", "cancel_requested"}


@dataclass(frozen=True)
class DurabilityPauseState:
    paused: bool
    cutoff_pending: bool = False
    gate_observed: bool = False


def _instant(value):
    try:
        return aware(datetime.fromisoformat(value))
    except (TypeError, ValueError, OverflowError):
        return None


def _pause_state(session, *, now):
    from round_robin.configuration import settings
    from round_robin.operations.durability import control_path, marker_cutoff_snapshot

    deployment = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
    data = deployment.metadata_json if deployment is not None else {}
    compromised = bool(data.get("durability_compromised"))
    artifact_directory = session.info.get("artifact_directory", settings.artifact_directory)
    control_directory = session.info.get("durability_control_directory")
    marker_blocked = cutoff_pending = False
    timestamps = []
    try:
        directory = control_path(artifact_directory, control_directory)
        marker_blocked, markers, cutoff_pending = marker_cutoff_snapshot(directory, database_gate=compromised)
        for _, marker in markers:
            timestamp = _instant(marker["timestamp"])
            if timestamp is not None:
                timestamps.append(timestamp)
    except (ValueError, OSError, TypeError, KeyError):
        # An unreadable marker proves only that the gate is closed. It cannot
        # establish earlier saved execution time or grant retroactive credit.
        marker_blocked = True
    database_anchor = _instant(data.get("durability_failed_at")) if compromised else None
    if database_anchor is not None:
        timestamps.append(database_anchor)
    blocked = marker_blocked or compromised
    # A visible cutoff can bound the provisional active time while an
    # exclusive writer is still preparing an earlier failure marker.
    anchor = min(timestamps, default=None)
    if anchor is not None and anchor > now and anchor != database_anchor:
        if cutoff_pending or anchor <= aware(utcnow()):
            # The marker crossed the reader's sample. Retry on a coherent
            # sample before saving an earlier, irreversible checkpoint.
            return blocked, None, None, deployment, True
        # A marker still ahead of the clock establishes the gate only.
        anchor = database_anchor
    cutoff = None if cutoff_pending else now
    if anchor is not None:
        cutoff = min(now, anchor)
    return blocked, cutoff, anchor, deployment, cutoff_pending


def _reconciled_active_seconds(run, pause, *, saved, anchor):
    if anchor is None or saved is None or anchor >= saved:
        return None
    elapsed = float(run.active_seconds or 0)
    start = _instant(pause.get("active_interval_started_at"))
    previous = pause.get("prior_active_seconds")
    if start is None or type(previous) not in (int, float) or not 0 <= previous <= elapsed:
        return None
    # A legacy or inconsistent checkpoint cannot establish how much of the
    # saved total belongs to this interval. Keep previously completed time.
    if previous + max(0, (saved - start).total_seconds()) != elapsed:
        return None
    return previous + max(0, (anchor - start).total_seconds())


def _freeze(run, cutoff, *, now, anchor):
    if run.status not in _ACTIVE_STATUSES:
        return
    configuration = dict(run.configuration)
    prior = configuration.get(PAUSE_KEY)
    pause = dict(prior) if isinstance(prior, dict) else {}
    prior_time = _instant(pause.get("started_at"))
    if ((cutoff is not None and (now - cutoff).total_seconds() < -1)
            or (prior_time is not None and (now - prior_time).total_seconds() < -1)):
        run.active_started_at = None
        run.configuration = {**configuration, "active_clock_invalid": True}
        return
    if prior_time is not None:
        cutoff = prior_time if cutoff is None else min(cutoff, prior_time)
    if run.active_started_at:
        try:
            # Detect a regressed current clock before bounding it to a marker.
            active_elapsed(run, now)
            if cutoff is not None:
                start = aware(run.active_started_at)
                pause["active_interval_started_at"] = start.isoformat()
                pause["prior_active_seconds"] = float(run.active_seconds or 0)
                freeze_active(run, max(start, cutoff))
        except BudgetDenied as error:
            if str(error) != "clock_regression":
                raise
            run.active_started_at = None
            configuration["active_clock_invalid"] = True
    elif prior_time is not None:
        # An observation without an earlier published anchor supplies no new
        # information about when the frozen interval ended.
        cutoff = min(prior_time, anchor) if anchor is not None else prior_time
        if cutoff < prior_time and not configuration.get("active_clock_invalid"):
            elapsed = _reconciled_active_seconds(run, pause, saved=prior_time, anchor=cutoff)
            if elapsed is None:
                # An unusable interval still cannot substantiate a correction
                # after the saved cutoff moves again.
                pause.pop("active_interval_started_at", None)
                pause.pop("prior_active_seconds", None)
            else:
                run.active_seconds = elapsed
    if cutoff is not None:
        configuration[PAUSE_KEY] = {**pause, "started_at": cutoff.isoformat()}
    if configuration != run.configuration:
        run.configuration = configuration


def freeze_for_durability(session, run, *, now=None):
    """Capture an observed outage, including before emergency cancellation.

    Return whether a durability gate exists. No version/fence is changed and no
    paused interval is resumed. Malformed markers remain fail-closed.
    """
    now = aware(now or utcnow())
    blocked, cutoff, anchor, _, _ = _pause_state(session, now=now)
    if blocked:
        _freeze(run, cutoff, now=now, anchor=anchor)
    return blocked


def sync_durability_pause(session, run, *, now=None):
    """Freeze during an outage; resume only after its applicable gates clear.

    Return True while dispatch must wait for durability recovery or funding.
    Full immutable authorization and lease checks still belong to the caller.
    """
    return sync_durability_pause_state(session, run, now=now).paused


def sync_durability_pause_state(session, run, *, now=None):
    """Distinguish a current storage gate from a pause awaiting funding."""
    now = aware(now or utcnow())
    blocked, cutoff, anchor, deployment, cutoff_pending = _pause_state(session, now=now)
    if blocked:
        # Shared policy checks also authorize subjects without text-run clocks.
        if isinstance(run, Run):
            _freeze(run, cutoff, now=now, anchor=anchor)
        return DurabilityPauseState(True, cutoff_pending=cutoff_pending, gate_observed=True)
    if not isinstance(run, Run) or PAUSE_KEY not in run.configuration:
        # A first writer can be between sampling its cutoff and recording a
        # gate. Keep that uncertainty separate from the admission policy.
        return DurabilityPauseState(False, cutoff_pending=cutoff_pending)
    prior = run.configuration.get(PAUSE_KEY)
    saved = _instant(prior.get("started_at")) if isinstance(prior, dict) else None
    if saved is not None and (now - saved).total_seconds() < -1:
        run.active_started_at = None
        run.configuration = {**run.configuration, "active_clock_invalid": True}
        return DurabilityPauseState(False, cutoff_pending=cutoff_pending)
    data = deployment.metadata_json if deployment is not None else {}
    if data.get("dispatch_locked") or data.get("restore_quarantine"):
        return DurabilityPauseState(True, cutoff_pending=cutoff_pending)
    if run.configuration.get("mode", "simulated") == "live":
        owner = session.scalar(select(PolicyBucket).where(PolicyBucket.key == f"owner:{run.owner_id}"))
        if deployment is None or deployment.spending_locked or owner is None or owner.spending_locked:
            return DurabilityPauseState(True, cutoff_pending=cutoff_pending)
    # A pause never revives a terminal/cancelled run, changes its epoch, or
    # creates an active interval for a queued/input-waiting admission ticket.
    if (run.status == "running" and not run.configuration.get("active_clock_invalid")
            and data.get("deployment_epoch", run.deployment_epoch) == run.deployment_epoch
            and run.active_started_at is None):
        run.active_started_at = now
    run.configuration = {key: value for key, value in run.configuration.items() if key != PAUSE_KEY}
    # Reopening after a clear does not resolve the next writer's cutoff.
    return DurabilityPauseState(False, cutoff_pending=cutoff_pending)


def _effective_active_elapsed(session, run, *, now, configuration, defer_pending=False):
    """Account for visible outage anchors after validating the active clock."""
    if configuration.get("active_clock_invalid"):
        raise BudgetDenied("clock_regression")
    elapsed = active_elapsed(run, now)
    blocked, cutoff, anchor, _, cutoff_pending = _pause_state(session, now=now)
    prior = configuration.get(PAUSE_KEY)
    saved = _instant(prior.get("started_at")) if isinstance(prior, dict) else None
    if saved is not None and (now - saved).total_seconds() < -1:
        raise BudgetDenied("clock_regression")
    if defer_pending and cutoff_pending:
        raise BudgetDenied("durability_compromised")
    if run.active_started_at is None and run.status in _ACTIVE_STATUSES:
        reconciled = _reconciled_active_seconds(run, prior, saved=saved, anchor=anchor)
        return elapsed if reconciled is None else reconciled
    if saved is not None:
        cutoff = saved if cutoff is None else min(cutoff, saved)
        blocked = True
    if (blocked or cutoff_pending) and run.active_started_at:
        start = aware(run.active_started_at)
        if cutoff is not None:
            return active_elapsed(run, max(start, cutoff))
        # Only the previously counted intervals can be reported yet.
        return active_elapsed(run, start)
    return elapsed


def effective_active_elapsed(session, run, *, now=None):
    """Read the same outage cutoff without modifying a run, policy or version."""
    now = aware(now or utcnow())
    return _effective_active_elapsed(session, run, now=now, configuration=run.configuration)


def freeze_active_for_finalization(session, run, *, now, defer_pending=True):
    """Close active time at the observable outage cutoff during finalization.

    Finalization may follow a committed Stop without a dispatch observation.
    Reuse the observable outage cutoff without resuming or renewing authority.
    A pending writer's cutoff can correct a previously frozen interval, so
    report publication awaits the resolved cutoff.
    Emergency integrity fences may close using already counted intervals.
    Historical terminal rows retain the existing session-free clock behavior.
    """
    now = aware(now)
    if run.status not in _ACTIVE_STATUSES:
        freeze_active(run, now)
        return
    # Emergency fencing must still close an unreadable run. This view grants
    # no configuration authority and never changes the saved configuration.
    configuration = run.configuration if isinstance(run.configuration, dict) else {}
    run.active_seconds = _effective_active_elapsed(session, run, now=now, configuration=configuration, defer_pending=defer_pending)
    run.active_started_at = None


def capture_durability_pauses(session, cutoff, *, anchor, now=None):
    """Freeze readable active rows without allowing one bad row to lose a gate.

    A cutoff may be bounded to the observation. A correction to previously
    frozen time requires independent evidence of an earlier failure anchor.
    The caller already holds the deployment policy lock. Separate savepoints
    isolate decoding/clock failures from the safety-policy transaction.
    """
    now = aware(now or utcnow())
    runs = list(session.execute(select(Run.id, Run.owner_id).where(Run.status.in_(_ACTIVE_STATUSES))))
    for run_id, owner_id in runs:
        try:
            with session.begin_nested():
                lock_policies(session, owner_id)
                run = session.scalar(select(Run).where(Run.id == run_id).with_for_update().execution_options(populate_existing=True))
                if run is not None:
                    _freeze(run, cutoff, now=now, anchor=anchor)
        except Exception:
            logging.getLogger(__name__).warning("A meeting's durability clock could not be captured.")
