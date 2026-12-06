from datetime import timedelta
import json

from sqlalchemy import Text, func, select

from round_robin.database.models import Attempt, BudgetOperation, Meeting, Run, Step, utcnow
from round_robin.database.services import append_event, lock_policies, locked_run
from round_robin.providers.inference import FINAL_LEASE_SECONDS, ORDINARY_LEASE_SECONDS
from .budget import BudgetDenied, active_elapsed, aware, checked_finish_hold, validate_run_ledger, remaining_active, reserve_finish


TERMINAL = {"completed", "completed_with_limitations", "failed", "cancelled"}
_EXTERNAL_MODEL_KINDS = {"visual_generation", "visual_edit", "visual_vision"}
EXTERNAL_EXECUTOR_LEASE_SECONDS = 720


class ReceiptCutoffPending(BudgetDenied):
    """An in-flight receipt awaits the durability writer's cutoff."""


def lock_work_run(session, run_id):
    snapshot = session.get(Run, run_id)
    if not snapshot:
        return None
    lock_policies(session, snapshot.owner_id)
    return locked_run(session, run_id)


def _dispatch_paused(policy, *, allow_durability_lock):
    durability_lock = policy.get("durability_compromised") and policy.get("durability_prior_dispatch_locked") is False
    return policy.get("restore_quarantine") or (
        policy.get("dispatch_locked") and not (allow_durability_lock and durability_lock)
    )


def _check_receipt_cutoff(run, policy, pause):
    if pause.cutoff_pending:
        if _dispatch_paused(policy, allow_durability_lock=True):
            raise BudgetDenied("dispatch_paused")
        if run.configuration.get("active_clock_invalid"):
            raise BudgetDenied("clock_regression")
        raise ReceiptCutoffPending("durability_compromised")


def check_eligible(
    session, run, *, receipt_commit=None, receipt_clock=utcnow, authorized_configuration_hash=None,
    authorized_configuration_expires_at=None, require_resolved_cutoff=False,
):
    """Return the receipt observation or the verified configuration expiry for new work."""
    receipt = receipt_commit is not None
    checked_finish_hold(session, run, lock=True)
    validate_run_ledger(list(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run.id))), simulated=run.configuration.get("mode", "simulated") == "simulated")
    from .protocol import verify_policy
    if not verify_policy(run.configuration):
        raise BudgetDenied("discussion_policy_incompatible")
    from .pauses import sync_durability_pause_state
    pause = sync_durability_pause_state(session, run)
    deployment, _ = lock_policies(session, run.owner_id)
    if pause.paused and not receipt:
        raise BudgetDenied("durability_compromised")
    data = deployment.metadata_json
    if receipt:
        _check_receipt_cutoff(run, data, pause)
    from .configuration import OperatorConfigurationReadFailed, verify_dispatch_configuration, verify_frozen_briefs, verify_frozen_configuration, verify_saved_discussion
    verify_frozen_briefs(run)
    verify_saved_discussion(session, run)
    configuration_read_failure = None
    configuration_expiry = None
    if not receipt:
        configuration_expiry = verify_dispatch_configuration(session, run)
    else:
        try:
            if authorized_configuration_expires_at is not None:
                configuration_expiry = verify_frozen_configuration(
                    run, paused_configuration_hash=authorized_configuration_hash if pause.gate_observed else None,
                    authorized_configuration_expires_at=authorized_configuration_expires_at,
                )
            else:
                configuration_expiry = verify_frozen_configuration(run)
        except OperatorConfigurationReadFailed as error:
            if pause.gate_observed:
                raise
            configuration_read_failure = error
    if receipt and not pause.gate_observed:
        # The writer can publish its marker during the operator file read,
        # while the receipt still holds the deployment policy lock.
        pause = sync_durability_pause_state(session, run)
        _check_receipt_cutoff(run, data, pause)
    meeting = session.get(Meeting, run.meeting_id)
    if not meeting or meeting.deleted_at:
        raise BudgetDenied("meeting_deleted")
    observed_at = None
    if receipt:
        from round_robin.operations.durability import hold_marker_observation

        # A clear gate stays clear through the receipt transaction. An
        # exclusive writer may need our SQL policy lock, so use its visible
        # anchor or let the caller release policy and wait for publication.
        directory, contended = receipt_commit.enter_context(hold_marker_observation(session))
        observed_at = receipt_clock()
        pause = sync_durability_pause_state(session, run, now=observed_at)
        _check_receipt_cutoff(run, data, pause)
        if directory is None and not pause.gate_observed:
            # A writer that released its lock between observations left no
            # ordered receipt observation. Retry after the SQL transaction.
            if contended:
                raise ReceiptCutoffPending("durability_compromised")
            raise BudgetDenied("durability_compromised")
        if configuration_read_failure is not None:
            # Only the ordered outage observation can justify checking the
            # immutable authorization when the current file could not be read.
            if (not pause.gate_observed or authorized_configuration_hash is None
                    or authorized_configuration_expires_at is None):
                raise configuration_read_failure
            configuration_expiry = verify_frozen_configuration(
                run, paused_configuration_hash=authorized_configuration_hash,
                authorized_configuration_expires_at=authorized_configuration_expires_at,
            )
        if configuration_expiry is not None and configuration_expiry <= aware(observed_at):
            raise BudgetDenied("frozen_configuration_expired")
    if _dispatch_paused(data, allow_durability_lock=receipt and pause.gate_observed):
        raise BudgetDenied("dispatch_paused")
    if deployment.metadata_json.get("deployment_epoch", run.deployment_epoch) != run.deployment_epoch:
        raise BudgetDenied("execution_epoch_changed")
    if run.configuration.get("schema_version", "1.0") != "1.0":
        raise BudgetDenied("schema_incompatible")
    if run.status in TERMINAL or run.status == "cancel_requested":
        raise BudgetDenied("run_terminal")
    if require_resolved_cutoff and pause.cutoff_pending and not run.configuration.get("active_clock_invalid"):
        raise BudgetDenied("durability_compromised")
    # A paused receipt keeps its hard deadline, including when storage is
    # clear and funding is pending. New dispatch retains its time reserve.
    if run.first_admitted_at and remaining_active(run, now=observed_at) <= (0 if receipt and pause.paused else 25):
        raise BudgetDenied("active_deadline_exceeded")
    return observed_at if receipt else configuration_expiry


def ensure_queue_capacity(session, owner_id, *, owner_limit=3, run_id=None):
    """Use under the common policy lock for every transition into queued."""
    query = select(func.count()).select_from(Run).where(Run.status == "queued")
    if run_id is not None:
        query = query.where(Run.id != run_id)
    if session.scalar(query.where(Run.owner_id == owner_id)) >= owner_limit:
        raise BudgetDenied("owner_queue_limit")
    if session.scalar(query) >= 20:
        raise BudgetDenied("deployment_queue_limit")


def capacity_delay_seconds(session, exclude_run_id=None):
    """Estimate text finishing delay, excluding the supplied run's own work."""
    now = utcnow()
    delays = [0.0]
    for attempt in session.scalars(select(Attempt).where(Attempt.status == "authorized", Attempt.completed_at.is_(None))):
        if exclude_run_id is not None and attempt.run_id == exclude_run_id:
            continue
        try:
            expiry = _attempt_capacity_expiry(session, attempt)
        except BudgetDenied:
            return float("inf")
        delays.append(max(0.0, (expiry - now).total_seconds()))
    return max(delays)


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
    from .retry_reserve import retry_reserve_expired
    if retry_reserve_expired(run, now=now):
        raise BudgetDenied("resumption_expired")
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
    for queued in session.scalars(select(Run).where(Run.status == "queued", Run.id != run.id)):
        expiry = queued.resumption_expires_at if queued.first_admitted_at else queued.initial_admission_expires_at
        meeting = session.get(Meeting, queued.meeting_id)
        if (expiry and aware(expiry) > now and not retry_reserve_expired(queued, now=now)
                and meeting and not meeting.deleted_at and ticket_key(queued) < current_ticket):
            return False
    from round_robin.providers.base import PROVIDERS
    if any(not provider_capacity_available(session, provider, mandatory=True) for provider in PROVIDERS):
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
        authorized_at = aware(attempt.authorized_at)
        step = session.get(Step, attempt.step_id, populate_existing=True)
        if _attempt_step_scoped(attempt, step) and step.lease_expires_at:
            return aware(step.lease_expires_at)
        # The ledger survives deletion redaction and binds the original lease
        # even if the step's live lease has been cleared.
        attempt_id = getattr(attempt, "id", None)
        ledger = session.get(BudgetOperation, attempt_id, populate_existing=True) if attempt_id is not None else None
        lease_seconds = ORDINARY_LEASE_SECONDS
        if (ledger is not None and ledger.run_id == attempt.run_id and ledger.kind == "model"
                and ledger.reserved_usd == attempt.reserved_usd and isinstance(ledger.metadata_json, dict)):
            metadata = ledger.metadata_json
            duration = metadata.get("execution_lease_seconds")
            if (metadata.get("model_call") is True and metadata.get("step_id") == attempt.step_id
                    and type(metadata.get("epoch")) is int and metadata["epoch"] == attempt.authorization_epoch
                    and metadata.get("finish_role") in ("synthesis", "audit")
                    and type(duration) is int and duration == FINAL_LEASE_SECONDS):
                run = session.get(Run, attempt.run_id)
                if run is not None and ledger.owner_id == run.owner_id:
                    lease_seconds = duration
        return authorized_at + timedelta(seconds=lease_seconds)
    except (AttributeError, TypeError, ValueError, OverflowError):
        raise BudgetDenied("capacity_state_invalid") from None


def attempt_occupies_capacity(session, attempt, *, now=None):
    """Separate a bounded executor lease from unresolved monetary exposure.

    Finalization clears step leases to fence content, so a recently cancelled
    upstream call retains its original authorization lease. A lost worker
    cannot occupy execution capacity indefinitely after that lease expires.
    """
    return _attempt_capacity_expiry(session, attempt) > aware(now or utcnow())


def attempt_capacity_provider(session, attempt):
    """Return only an independently scoped, recognized provider identity."""
    step = session.get(Step, attempt.step_id, populate_existing=True)
    return attempt.provider if _attempt_step_scoped(attempt, step) else None


def external_executor_providers(session, *, now=None):
    """Read bounded paid authorizations without consulting optional tables.

    A returned executor can retain unknown billing. Only an explicit completion
    receipt ends its local lease early; old records retain their original finite
    allowance. An unreadable provider consumes one slot for every provider until
    that same bound, rather than gaining an indefinite veto over text work.
    """
    from round_robin.providers.base import PROVIDERS

    now = aware(now or utcnow())
    query = select(BudgetOperation.run_id, BudgetOperation.owner_id, BudgetOperation.authorized_at,
                   BudgetOperation.metadata_json.cast(Text)).where(
                       BudgetOperation.kind.in_(_EXTERNAL_MODEL_KINDS),
                       BudgetOperation.authorized_at > now - timedelta(seconds=EXTERNAL_EXECUTOR_LEASE_SECONDS))
    providers = []
    for run_id, owner_id, authorized_at, raw_metadata in session.execute(query):
        try:
            expiry = aware(authorized_at) + timedelta(seconds=EXTERNAL_EXECUTOR_LEASE_SECONDS)
        except (AttributeError, TypeError, ValueError, OverflowError):
            raise BudgetDenied("capacity_state_invalid") from None
        if expiry <= now:
            continue
        try:
            metadata = json.loads(raw_metadata)
        except (TypeError, ValueError):
            metadata = None
        if not isinstance(metadata, dict):
            providers.append(None)
            continue
        provider = metadata.get("provider")
        scoped = (isinstance(run_id, str) and bool(run_id) and isinstance(owner_id, str) and bool(owner_id)
                  and metadata.get("model_call") is True and metadata.get("session_id") == run_id
                  and type(metadata.get("fence")) is int and metadata["fence"] >= 0
                  and type(metadata.get("epoch")) is int and metadata["epoch"] >= 1
                  and isinstance(provider, str) and provider in PROVIDERS)
        executor = metadata.get("executor_capacity")
        if scoped and isinstance(executor, dict) and executor.get("completed") is True:
            continue
        providers.append(provider if scoped else None)
    return providers


def provider_capacity_available(session, provider, *, mandatory=False):
    if not mandatory and session.scalar(select(Run.id).where(Run.status == "running", Run.stage.in_(["synthesis", "audit"])).limit(1)):
        # Existing calls retain their leases; new optional work cannot take the
        # slot a ready mandatory final stage is waiting to acquire.
        return False
    pending = [attempt for attempt in session.scalars(select(Attempt).where(Attempt.status == "authorized", Attempt.completed_at.is_(None))) if attempt_occupies_capacity(session, attempt)]
    if any(attempt_capacity_provider(session, attempt) is None for attempt in pending):
        return False
    external = external_executor_providers(session)
    return (len(pending) + len(external) < 3
            and sum(attempt.provider == provider for attempt in pending)
            + sum(current is None or current == provider for current in external) < 2)
