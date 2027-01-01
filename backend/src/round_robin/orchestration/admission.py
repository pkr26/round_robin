from datetime import timedelta

from sqlalchemy import func, select

from round_robin.database.models import Attempt, BudgetOperation, Meeting, Run, Step, utcnow
from round_robin.database.services import append_event, lock_policies, locked_run
from .budget import BudgetDenied, active_elapsed, aware, checked_finish_hold, validate_run_ledger, remaining_active, reserve_finish


TERMINAL = {"completed", "completed_with_limitations", "failed", "cancelled"}
#: The denials that pause a run instead of ending it: the deployment's dispatch pause (``dispatch_paused``: the dispatch
#: lock, a restore quarantine, or the spending lock the durability gate set, for a live run) and its durability gate
#: (``durability_compromised``: a durability marker is present). They stop new authorizations only. An advance or a worker
#: that meets one leaves the run waiting, never finalizes it; a call already sent keeps its result
#: (``check_eligible(receipt=True)``); and the run resumes when the operator clears the gate, or ends at its own active
#: deadline (docs-eng-failure-ops-2; docs/adr/0004, 0006).
PAUSES = frozenset({"dispatch_paused", "durability_compromised"})
#: The delay of the advance that orchestration/controller.py advance_run and orchestration/council.py advance queue for a
#: run that admission could not take yet; when the outbox already holds a pending or published advance of the run,
#: database/services.py enqueue keeps that one instead.
ADMISSION_RETRY = timedelta(seconds=5)
# Text admission and provider capacity read text calls only. An optional subsystem's work (the visual workspace's
# image and critique calls, quarantined under D2) never holds or delays text capacity, whatever its saved state, and
# waits for text calls instead (worker/image_tasks.py _capacity). So a deleted design's tombstone, or an image call in
# flight, cannot stop a text meeting (budget-admission-2, visual-core-4; docs/adr/0005).

#: Admission and capacity read other runs' queue tickets and calls through these plain columns only. Their saved
#: briefs, configuration, requests and responses are never decoded here, so an unreadable or unexpected saved value of
#: another run cannot fail this run's admission, transition or call (complexity-metrics-1; docs/adr/0003). The step an
#: attempt names is still read in full: capacity that cannot be inspected fails closed as capacity_state_invalid.
_CAPACITY_ATTEMPT = (Attempt.id, Attempt.run_id, Attempt.step_id, Attempt.provider, Attempt.lease_owner, Attempt.authorized_at)
_QUEUE_TICKET = (Run.id, Run.meeting_id, Run.created_at, Run.first_admitted_at, Run.resumption_expires_at, Run.initial_admission_expires_at)


def _authorized_attempts(session):
    """Every call that may still occupy a provider slot, as plain columns."""
    return session.execute(select(*_CAPACITY_ATTEMPT).where(Attempt.status == "authorized", Attempt.completed_at.is_(None))).all()


def lock_work_run(session, run_id):
    snapshot = session.get(Run, run_id)
    if not snapshot:
        return None
    lock_policies(session, snapshot.owner_id)
    return locked_run(session, run_id)


def check_eligible(session, run, *, receipt=False):
    """Raise BudgetDenied with the reason ``run`` may not go on; return when it may.

    ``receipt`` is the check of a call that was already sent, before its result is committed. A pause (``PAUSES``: the
    dispatch lock, a restore quarantine, the durability gate's marker or its spending lock) stops new authorizations only,
    so it never denies a receipt: the identity-verified result is kept, because the receipt commits it to a healthy
    database, and its step settles (concurrency-durability-1, docs-eng-failure-ops-2; docs/adr/0004, 0006). Every other
    check still applies.
    """
    checked_finish_hold(session, run, lock=True)
    validate_run_ledger(list(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run.id))), simulated=run.configuration.get("mode", "simulated") == "simulated")
    from .protocol import verify_policy
    # The run's pinned protocol version must be released and its descriptor exact; a newer version never refuses it
    # (orchestration-control-8; docs/adr/0013).
    if not verify_policy(run.configuration):
        raise BudgetDenied("discussion_policy_incompatible")
    from round_robin.deliberation.spec import verify_spec
    from .council_store import is_council
    # A council run must pin a released protocol spec exactly (deliberation/spec.py; docs/adr/0028).
    if is_council(run.configuration) and not verify_spec(run.configuration):
        raise BudgetDenied("protocol_spec_incompatible")
    from round_robin.operations.durability import gate_spending_pause, marker_pending
    if not receipt and marker_pending(session=session):
        raise BudgetDenied("durability_compromised")
    from .configuration import verify_frozen_briefs, verify_frozen_configuration, verify_saved_discussion
    verify_frozen_briefs(run)
    if not is_council(run.configuration):
        # The legacy discussion ledger; a council run keeps none, and its executor checks its own contributions' seals.
        verify_saved_discussion(session, run)
    verify_frozen_configuration(run)
    meeting = session.get(Meeting, run.meeting_id)
    if not meeting or meeting.deleted_at:
        raise BudgetDenied("meeting_deleted")
    deployment, _ = lock_policies(session, run.owner_id)
    if not receipt and (deployment.metadata_json.get("dispatch_locked") or deployment.metadata_json.get("restore_quarantine")
                        or gate_spending_pause(run, deployment)):
        raise BudgetDenied("dispatch_paused")
    if deployment.metadata_json.get("deployment_epoch", run.deployment_epoch) != run.deployment_epoch:
        raise BudgetDenied("execution_epoch_changed")
    if run.configuration.get("schema_version", "1.0") != "1.0":
        raise BudgetDenied("schema_incompatible")
    if run.status in TERMINAL or run.status == "cancel_requested":
        raise BudgetDenied("run_terminal")
    if run.first_admitted_at and remaining_active(run) <= 25:
        raise BudgetDenied("active_deadline_exceeded")


def ensure_queue_capacity(session, owner_id, *, owner_limit=3, run_id=None):
    """Use under the common policy lock for every transition into queued."""
    query = select(func.count()).select_from(Run).where(Run.status == "queued")
    if run_id is not None:
        query = query.where(Run.id != run_id)
    if session.scalar(query.where(Run.owner_id == owner_id)) >= owner_limit:
        raise BudgetDenied("owner_queue_limit")
    if session.scalar(query) >= 20:
        raise BudgetDenied("deployment_queue_limit")


def capacity_delay_seconds(session, run_id=None):
    """The longest remaining lease of a text call, other than the asking run's own calls in flight, that may still hold
    a provider slot.

    A conservative occupied-capacity bound, not an availability prediction. It reads text calls only, never an optional
    subsystem's work (docs/adr/0005). A call whose lease cannot be inspected makes it infinite (capacity_state_invalid):
    retries and corrections then refuse, but the proposal cutoff never skips optional work on it
    (protocol.optional_cutoff_reached).

    ``run_id`` is the run that asks. Its own call in flight, the current call of one of its authorized steps
    (_awaited_by_its_run), is never its delay (orchestration-control-2; docs/adr/0009): its stage's barrier waits for that
    call anyway, the call's deadline already ends before the run's mandatory tail (worker/tasks.py build_request), and the
    heartbeat keeps renewing its lease to 150 seconds ahead, so counting it made a meeting skip its own sent proposals.
    Any other call counts, the run's own orphans included. Every caller in a run passes its ID; without one, every call
    counts.
    """
    now = utcnow()
    delays = [0.0]
    for attempt in _authorized_attempts(session):
        if run_id is not None and attempt.run_id == run_id and _awaited_by_its_run(session, attempt):
            continue
        try:
            expiry = _attempt_capacity_expiry(session, attempt)
        except BudgetDenied:
            return float("inf")
        delays.append(max(0.0, (expiry - now).total_seconds()))
    return max(delays)


def _awaited_by_its_run(session, attempt):
    """Whether ``attempt`` is the call in flight of an authorized step of its own run, which that run's barrier waits for.

    The step must be the attempt's own (same run and provider) and hold the attempt's lease. A call whose step was
    settled, re-claimed or skipped without it, or whose step cannot be read, is not awaited, so it still counts as delay.
    """
    try:
        step = session.get(Step, attempt.step_id, populate_existing=True)
        return (_attempt_step_scoped(attempt, step) and step.status == "authorized"
                and attempt.lease_owner is not None and step.lease_owner == attempt.lease_owner)
    except (AttributeError, TypeError, ValueError):
        return False


def admit_run(session, run) -> bool:
    check_eligible(session, run)
    if run.status == "running":
        return True
    if run.status != "queued":
        return False
    deployment, _ = lock_policies(session, run.owner_id)
    if deployment.metadata_json.get("draining"):
        return False
    now = utcnow()
    if run.first_admitted_at is None:
        if aware(run.initial_admission_expires_at) <= now:
            raise BudgetDenied("admission_expired")
    elif run.resumption_expires_at and aware(run.resumption_expires_at) <= now:
        raise BudgetDenied("resumption_expired")
    # The deployment policy lock serializes personal admission as well as spend.
    active = session.scalar(select(Run.id).where(Run.status == "running", Run.id != run.id).limit(1))
    if active:
        return False
    def ticket_key(candidate):
        # A clarification/retry joins the queue when its new 30-minute ticket
        # is issued; the original meeting's age must not jump the queue.
        issued = (aware(candidate.resumption_expires_at) - timedelta(minutes=30)
                  if candidate.first_admitted_at and candidate.resumption_expires_at
                  else aware(candidate.created_at))
        return issued, candidate.id

    current_ticket = ticket_key(run)
    # Another queued run is compared by its plain columns only, so its saved data is never decoded here.
    for queued in session.execute(select(*_QUEUE_TICKET).where(Run.status == "queued", Run.id != run.id)).all():
        expiry = queued.resumption_expires_at if queued.first_admitted_at else queued.initial_admission_expires_at
        meeting = session.get(Meeting, queued.meeting_id)
        if expiry and aware(expiry) > now and meeting and not meeting.deleted_at and ticket_key(queued) < current_ticket:
            return False
    resumed = run.first_admitted_at is not None
    run.status = "running"
    run.first_admitted_at = run.first_admitted_at or now
    run.active_started_at = now
    run.version += 1
    reserve_finish(session, run)
    append_event(session, run, "run.admitted", {"simulated": run.configuration.get("mode", "simulated") == "simulated", "active_seconds_remaining": remaining_active(run), "active_seconds": active_elapsed(run), "resumed": resumed})
    return True


def _attempt_step_scoped(attempt, step):
    from round_robin.providers.base import PROVIDERS
    if (step is None or step.run_id != attempt.run_id or not isinstance(attempt.provider, str)
            or attempt.provider not in PROVIDERS or step.provider != attempt.provider):
        return False
    return not (attempt.lease_owner is not None and step.lease_owner is not None and attempt.lease_owner != step.lease_owner)


def _attempt_capacity_expiry(session, attempt):
    """Never use an unbound step to shorten an attempt's capacity lease."""
    try:
        fallback = aware(attempt.authorized_at) + timedelta(seconds=150)
        step = session.get(Step, attempt.step_id, populate_existing=True)
        if _attempt_step_scoped(attempt, step) and step.lease_expires_at:
            return aware(step.lease_expires_at)
        return fallback
    except (AttributeError, TypeError, ValueError, OverflowError):
        raise BudgetDenied("capacity_state_invalid") from None


def attempt_occupies_capacity(session, attempt, *, now=None):
    """Separate a bounded executor lease from unresolved monetary exposure.

    Finalization clears step leases to fence content, so a recently cancelled
    upstream call retains its original maximum 150-second lease. A lost worker
    cannot occupy execution capacity indefinitely after that lease expires.
    """
    return _attempt_capacity_expiry(session, attempt) > aware(now or utcnow())


def attempt_capacity_provider(session, attempt):
    """Return only an independently scoped, recognized provider identity."""
    step = session.get(Step, attempt.step_id, populate_existing=True)
    return attempt.provider if _attempt_step_scoped(attempt, step) else None


def provider_capacity_available(session, provider, *, mandatory=False):
    """Whether a text call to ``provider`` may take a slot: three text calls in flight globally, two per provider.

    Only text calls hold these slots (docs/adr/0005): an optional subsystem's work waits for them, never the reverse.
    """
    if not mandatory and session.scalar(select(Run.id).where(Run.status == "running", Run.stage.in_(["synthesis", "audit"])).limit(1)):
        # Existing calls retain their leases; new optional work cannot take the
        # slot a ready mandatory final stage is waiting to acquire.
        return False
    pending = [attempt for attempt in _authorized_attempts(session) if attempt_occupies_capacity(session, attempt)]
    if any(attempt_capacity_provider(session, attempt) is None for attempt in pending):
        return False
    return len(pending) < 3 and sum(attempt.provider == provider for attempt in pending) < 2
