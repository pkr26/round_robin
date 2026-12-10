"""Publish identifiers with at-least-once delivery; recover from database state."""

from datetime import timedelta
import logging
import os
import signal
import threading
import time

from sqlalchemy import JSON, and_, cast, func, or_, select
from sqlalchemy.exc import SQLAlchemyError

from round_robin.database.models import Attempt, BudgetOperation, Meeting, Outbox, PolicyBucket, Run, Step, utcnow
from round_robin.database.services import append_event, enqueue
from round_robin.database.session import SessionLocal
from round_robin.orchestration.saved_state import read_saved_steps
from round_robin.orchestration.admission import TERMINAL, attempt_occupies_capacity, lock_work_run
from round_robin.orchestration.budget import BudgetDenied, aware, ledger_amount, reconcile_operation, release_unused_finish, remaining_active, validate_run_ledger
from round_robin.orchestration.controller import advance_run, guard_run_progress, finalize_cancelled_safely, finalize_run
from round_robin.orchestration.configuration import verify_execution_mode
from round_robin.orchestration.pauses import PAUSE_KEY
from round_robin.worker.app import celery_app


def _send(kind, payload):
    celery_app.send_task(f"round_robin.{kind}", args=[payload], queue=os.environ.get("ROUND_ROBIN_TASK_QUEUE", "round_robin"), retry=False)


def _execute_scope_valid(session, run, step):
    if run is None or step is None or step.run_id != run.id:
        return False
    meeting = session.get(Meeting, run.meeting_id, populate_existing=True)
    return bool(meeting and meeting.owner_id == run.owner_id and meeting.deleted_at is None)


def _mode_publishable_intention(session):
    """Filter paused intentions before the bounded Outbox selection."""
    from round_robin.orchestration.configuration import settings

    dialect = session.get_bind().dialect.name
    if dialect == "sqlite":
        configuration = Run.configuration
        object_configuration = func.json_type(configuration) == "object"
        absent_mode = func.json_type(configuration, "$.mode").is_(None)
        mode = configuration["mode"].as_string().collate("BINARY")
    elif dialect == "postgresql":
        configuration = cast(Run.configuration, JSON)
        object_configuration = func.json_typeof(configuration) == "object"
        absent_mode = configuration["mode"].is_(None)
        mode = configuration["mode"].as_string().collate("C")
    else:
        raise BudgetDenied("dispatch_paused")
    allowed_mode = or_(absent_mode, mode == "simulated")
    if getattr(settings, "execution_mode", None) == "live":
        allowed_mode = or_(allowed_mode, mode == "live")
    run_exists = select(Run.id).where(Run.id == Outbox.run_id).correlate(Outbox).exists()
    eligible_run = select(Run.id).where(
        Run.id == Outbox.run_id,
        or_(and_(object_configuration, allowed_mode),
            and_(Outbox.kind == "advance", Run.status.in_(sorted(TERMINAL | {"cancel_requested"})))),
    ).correlate(Outbox).exists()
    return or_(Outbox.kind == "finalize", ~run_exists, eligible_run)


def dispatch_once(*, session_factory=SessionLocal, sender=None, limit=50):
    sender = sender or _send
    published = 0
    with session_factory() as session, session.begin():
        deployment = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        if deployment and (deployment.metadata_json.get("dispatch_locked") or deployment.metadata_json.get("restore_quarantine")):
            return 0
        from round_robin.operations.durability import marker_pending
        if marker_pending(session=session):
            return 0
        work = list(session.scalars(select(Outbox).where(Outbox.status == "pending", Outbox.kind.in_(["advance", "execute", "finalize", "research"]), Outbox.due_at <= utcnow(), _mode_publishable_intention(session)).order_by(Outbox.due_at, Outbox.id).limit(limit).with_for_update(skip_locked=True)))
        for item in work:
            if item.kind not in {"advance", "execute", "finalize", "research"}:
                # Export/storage services own their independent job families.
                continue
            if item.kind in {"advance", "execute", "research"}:
                run = session.get(Run, item.run_id, populate_existing=True)
                if run is not None and not (item.kind == "advance" and run.status in TERMINAL | {"cancel_requested"}):
                    try:
                        verify_execution_mode(run)
                    except BudgetDenied:
                        # Retain the unsent intention and all paid history.
                        continue
            if item.kind == "execute":
                step = session.get(Step, item.step_id, populate_existing=True) if item.step_id else None
                if not _execute_scope_valid(session, run, step):
                    item.status = "cancelled"
                    continue
                current_generation = run.configuration.get("step_dispatch", {}).get(item.step_id, {}).get("generation", 0)
                if current_generation != item.payload.get("dispatch_generation", 0):
                    item.status = "done"
                    continue
            item.publication_attempts = (item.publication_attempts or 0) + 1
            try:
                argument = item.run_id
                if item.kind == "execute":
                    argument = {"step_id": item.step_id, "dispatch_generation": item.payload.get("dispatch_generation", 0)}
                elif item.kind == "finalize" and any(key in item.payload for key in ("reason", "execution_fence", "recovery_generation")):
                    argument = {"run_id": item.run_id, **{key: item.payload[key] for key in
                        ("reason", "execution_fence", "recovery_generation") if key in item.payload}}
                sender(item.kind, argument)
            except Exception:
                # Redis failure leaves the original committed intention pending.
                item.due_at = utcnow() + timedelta(seconds=5)
                continue
            item.status, item.published_at = "published", utcnow()
            published += 1
    return published


def _validate_attempt_ledger(session, run, step, attempt):
    """Verify saved ownership before changing any attempt or liability."""
    from round_robin.providers.base import PROVIDERS
    if (step is None or step.run_id != run.id or attempt.run_id != run.id
            or attempt.step_id != step.id or attempt.provider not in PROVIDERS or attempt.provider != step.provider
            or (attempt.lease_owner is not None and step.lease_owner is not None and attempt.lease_owner != step.lease_owner)):
        raise BudgetDenied("attempt_identity_unavailable")
    ledger = session.scalar(select(BudgetOperation).where(BudgetOperation.id == attempt.id, BudgetOperation.run_id == run.id, BudgetOperation.owner_id == run.owner_id).with_for_update().execution_options(populate_existing=True))
    if (ledger is None or ledger.run_id != run.id or ledger.owner_id != run.owner_id or ledger.kind != "model"
            or ledger.status not in {"reserved", "unknown", "settled"}
            or ledger_amount(ledger.reserved_usd) != ledger_amount(attempt.reserved_usd)):
        raise BudgetDenied("attempt_identity_unavailable")
    if ledger.status == "settled":
        ledger_amount(ledger.settled_usd)
    return ledger


def _settle_completed_step(session, run, step):
    """Recover an old discarded receipt without authorizing another send."""
    if not step.lease_owner or not _execute_scope_valid(session, run, step):
        raise BudgetDenied("attempt_identity_unavailable")
    receipts = list(session.scalars(select(Attempt).where(
        Attempt.step_id == step.id, Attempt.lease_owner == step.lease_owner
    ).order_by(Attempt.id).with_for_update().execution_options(populate_existing=True)))
    if len(receipts) != 1:
        raise BudgetDenied("attempt_identity_unavailable")
    receipt = receipts[0]
    configuration, request = receipt.configuration, receipt.request_json
    if (run.status != "running" or step.status != "authorized"
            or not receipt.completed_at or receipt.status not in {"succeeded", "failed", "unknown"}
            or not isinstance(receipt.response_json, dict) or receipt.response_json.get("content_discarded") is not True
            or receipt.authorization_epoch != run.deployment_epoch
            or receipt.recovery_generation != step.generation or step.generation != run.recovery_generation
            or step.stage_iteration != run.configuration.get("stage_iteration", 0)
            or step.stage != ("proposal" if run.stage == "proposals" else run.stage)
            or not isinstance(configuration, dict) or type(configuration.get("execution_fence")) is not int
            or configuration["execution_fence"] != run.execution_fence
            or configuration.get("mode") != run.configuration.get("mode", "simulated")
            or not isinstance(configuration.get("model"), str) or not configuration["model"]
            or configuration["model"] != run.configuration.get("models", {}).get(step.provider)
            or configuration.get("pricing_version") != run.configuration.get("pricing", {}).get(step.provider, {}).get("version")
            or not isinstance(request, dict) or request.get("stage") != step.stage or request.get("role") != step.role_slot_id):
        raise BudgetDenied("attempt_identity_unavailable")
    if "round" not in configuration and "stage_iteration" not in configuration:
        # Historical packets do not bind either value. Only the initial
        # protocol tuple is recoverable without guessing a later authorization.
        if step.round != 0 or step.stage_iteration != 0:
            raise BudgetDenied("attempt_identity_unavailable")
    elif (type(configuration.get("round")) is not int or type(configuration.get("stage_iteration")) is not int
            or configuration["round"] != step.round or configuration["stage_iteration"] != step.stage_iteration):
        raise BudgetDenied("attempt_identity_unavailable")
    ledger = _validate_attempt_ledger(session, run, step, receipt)
    if receipt.usage_certainty == "unknown":
        if ledger.status != "unknown" or receipt.settled_usd is not None or ledger.settled_usd is not None:
            raise BudgetDenied("attempt_identity_unavailable")
    elif receipt.usage_certainty in {"reported", "proven_not_sent"}:
        if (ledger.status != "settled" or receipt.settled_usd is None or ledger.settled_usd is None
                or ledger_amount(receipt.settled_usd) != ledger_amount(ledger.settled_usd)
                or receipt.usage_certainty == "proven_not_sent" and ledger_amount(receipt.settled_usd) != 0):
            raise BudgetDenied("attempt_identity_unavailable")
    else:
        raise BudgetDenied("attempt_identity_unavailable")
    # The original receipt already settled its liability. Only its orphaned
    # current step changes; neither content nor the paid attempt is replayed.
    step.status, step.error_code = "failed", "late_result_fenced"
    step.lease_owner, step.lease_expires_at = None, None
    append_event(session, run, "step.failed", {"step_id": step.id, "stage": step.stage,
        "provider": step.provider, "error_code": step.error_code})


def _expire_step(session, run, step):
    step = session.scalar(select(Step).where(Step.id == step.id, Step.run_id == run.id).with_for_update().execution_options(populate_existing=True))
    if step is None or step.run_id != run.id:
        raise BudgetDenied("attempt_identity_unavailable")
    pending = (Attempt.step_id == step.id, Attempt.status == "authorized", Attempt.completed_at.is_(None))
    # Detect foreign attempts before taking their locks. They are ambiguous,
    # not evidence that this step is safe to requeue.
    if session.scalar(select(Attempt.id).where(*pending, Attempt.run_id != run.id).limit(1)) is not None:
        raise BudgetDenied("attempt_identity_unavailable")
    attempts = list(session.scalars(select(Attempt).where(*pending, Attempt.run_id == run.id).order_by(Attempt.id).with_for_update().execution_options(populate_existing=True)))
    # Validate the entire batch before changing any row.
    for attempt in attempts:
        _validate_attempt_ledger(session, run, step, attempt)
    if not attempts and step.status == "authorized":
        _settle_completed_step(session, run, step)
        return
    if attempts:
        # A replacement cannot know whether a prior executor sent. Never blindly
        # send that attempt again. Explicit eligible final-stage retries retain
        # original counters and need a separate new reservation.
        for attempt in attempts:
            attempt.status, attempt.usage_certainty = "unknown", "unknown"
            attempt.completed_at = utcnow()
            reconcile_operation(session, attempt.id, None, "unknown")
        step.status, step.error_code = "failed", "worker_lost_after_authorization"
        append_event(session, run, "attempt.outcome_unknown", {"step_id": step.id, "attempt_ids": [attempt.id for attempt in attempts]})
    elif step.infrastructure_claims < 3:
        step.status = "pending"
        enqueue(session, run, "execute", step_id=step.id)
    else:
        step.status, step.error_code = "failed", "infrastructure_claim_limit"
    step.lease_owner, step.lease_expires_at = None, None


TERMINAL_RESERVE_PAGE_SIZE = 100
TERMINAL_RESERVE_INTERVAL_SECONDS = 60


def reconcile_terminal_reserves(*, session_factory=SessionLocal):
    """Examine one indexed page per minute, independently of active work."""
    from round_robin.orchestration.policies import retryable_steps
    from round_robin.orchestration.protocol import verify_policy
    from round_robin.orchestration.retry_reserve import retry_reserve_expired

    now = utcnow()
    # Claim the page under the deployment lock, then release it before taking
    # policy -> owner -> run -> hold locks for each candidate. Advancing past
    # examined invalid holds prevents one damaged page starving later runs.
    with session_factory() as session, session.begin():
        deployment = session.scalar(select(PolicyBucket).where(
            PolicyBucket.key == "deployment").with_for_update().execution_options(populate_existing=True))
        if deployment is None:
            return 0
        saved = deployment.metadata_json.get("terminal_finish_reserves")
        state = saved if isinstance(saved, dict) else {}
        try:
            from datetime import datetime
            last_checked = aware(datetime.fromisoformat(state["last_checked_at"]))
        except (KeyError, ValueError, TypeError):
            last_checked = None
        if last_checked is not None and 0 <= (now - last_checked).total_seconds() < TERMINAL_RESERVE_INTERVAL_SECONDS:
            return 0
        query = select(Run.id).join(BudgetOperation, BudgetOperation.run_id == Run.id).where(
            Run.status.in_(TERMINAL), BudgetOperation.kind == "finish_hold",
            BudgetOperation.status == "held", BudgetOperation.id == "finish_" + Run.id)
        cursor = state.get("cursor")
        if isinstance(cursor, str):
            query = query.where(Run.id > cursor)
        retained_ids = list(session.scalars(query.order_by(Run.id).limit(TERMINAL_RESERVE_PAGE_SIZE)))
        deployment.metadata_json = {**deployment.metadata_json, "terminal_finish_reserves": {
            "last_checked_at": now.isoformat(),
            "cursor": retained_ids[-1] if len(retained_ids) == TERMINAL_RESERVE_PAGE_SIZE else None}}
    changed = 0
    for run_id in retained_ids:
        try:
            with session_factory() as session, session.begin():
                run = lock_work_run(session, run_id)
                if not run or run.status not in TERMINAL:
                    continue
                configuration = run.configuration
                if (not isinstance(configuration, dict) or not verify_policy(configuration)
                        or configuration.get("mode", "simulated") not in {"live", "simulated"}):
                    continue
                expired = retry_reserve_expired(run, now=now)
                emergency = configuration.get("saved_state_unavailable") or configuration.get("report_publication_blocked")
                if not expired and (emergency or retryable_steps(session, run)):
                    continue
                validate_run_ledger(list(session.scalars(select(BudgetOperation).where(
                    BudgetOperation.run_id == run.id))), simulated=configuration.get("mode", "simulated") == "simulated")
                # Only the separately validated unused canonical hold changes.
                # Unknown sent exposure and saved reports retain their records.
                if release_unused_finish(session, run):
                    reason = "retry_window_expired" if expired else "retry_no_longer_eligible"
                    append_event(session, run, "run.retry_reserve_released", {"reason": reason})
                    changed += 1
        except (SQLAlchemyError, BudgetDenied):
            continue
        except Exception:
            logging.getLogger(__name__).warning("A meeting's retained reserve could not be reconciled.")
    return changed


def reconcile_once(*, session_factory=SessionLocal):
    changed = 0
    # A slow reserve-maintenance failure must not stop active/orphan recovery.
    try:
        changed += reconcile_terminal_reserves(session_factory=session_factory)
    except Exception:
        logging.getLogger(__name__).warning("Terminal reserve maintenance is unavailable.")
    with session_factory() as session:
        run_ids = list(session.scalars(select(Run.id).where(Run.status.in_(["queued", "running", "awaiting_input", "cancel_requested"]))))
        orphan_ids = list(session.scalars(select(Attempt.id).join(Run, Run.id == Attempt.run_id).where(Run.status.in_(TERMINAL), Attempt.status == "authorized", Attempt.completed_at.is_(None))))
    # A run may be cancelled or finalized while its worker is lost. Those runs
    # no longer enter the ordinary step reconciler, but their authorizations
    # still need an honest unknown outcome after the bounded executor lease.
    for attempt_id in orphan_ids:
        try:
            with session_factory() as session, session.begin():
                snapshot = session.get(Attempt, attempt_id)
                if not snapshot:
                    continue
                run = lock_work_run(session, snapshot.run_id)
                attempt = session.scalar(select(Attempt).where(Attempt.id == attempt_id).with_for_update().execution_options(populate_existing=True))
                if not run or not attempt or attempt.run_id != run.id or run.status not in TERMINAL or attempt.completed_at or attempt.status != "authorized" or attempt_occupies_capacity(session, attempt):
                    continue
                step = session.scalar(select(Step).where(Step.id == attempt.step_id, Step.run_id == run.id).with_for_update().execution_options(populate_existing=True))
                _validate_attempt_ledger(session, run, step, attempt)
                attempt.status, attempt.usage_certainty = "unknown", "unknown"
                attempt.completed_at = utcnow()
                reconcile_operation(session, attempt.id, None, "unknown")
                append_event(session, run, "attempt.outcome_unknown", {"step_id": attempt.step_id, "attempt_ids": [attempt.id]})
                changed += 1
        except (SQLAlchemyError, BudgetDenied):
            continue
        except Exception:
            logging.getLogger(__name__).warning("A meeting's outstanding attempt could not be reconciled.")
    for run_id in run_ids:
        try:
            with session_factory() as session, session.begin():
                run = lock_work_run(session, run_id)
                if not run or run.status in TERMINAL:
                    continue
                previous_changed = changed
                previous_fence = run.execution_fence
                with guard_run_progress(session, run):
                    now = utcnow()
                    if run.status == "cancel_requested":
                        finalize_cancelled_safely(session, run)
                        changed += 1
                        continue
                    if run.status == "awaiting_input":
                        if run.input_expires_at and aware(run.input_expires_at) <= now:
                            finalize_run(session, run, reason="input_expired")
                            changed += 1
                        continue
                    from round_robin.orchestration.pauses import sync_durability_pause_state
                    pause = sync_durability_pause_state(session, run, now=now)
                    if (pause.cutoff_pending and (pause.paused or run.first_admitted_at is not None)
                            and not run.configuration.get("active_clock_invalid")):
                        continue
                    try:
                        expired = bool(run.first_admitted_at and remaining_active(run, now=now) <= 0)
                    except BudgetDenied as failure:
                        if str(failure) != "clock_regression":
                            raise
                        finalize_run(session, run, reason="clock_regression")
                        changed += 1
                        continue
                    if expired:
                        finalize_run(session, run, reason="active_deadline_exceeded")
                        changed += 1
                    else:
                        if pause.paused:
                            # A genuine pause stops active time, not an already
                            # reached deadline. Executor leases stay bounded;
                            # recovery handles them after the gate clears.
                            continue
                        # A refused or ambiguous lease recovery cannot suspend
                        # the run's bounded active deadline indefinitely.
                        for step in read_saved_steps(session, select(Step).where(Step.run_id == run.id, Step.status.in_(["claimed", "authorized"]))):
                            if step.lease_expires_at is None or aware(step.lease_expires_at) <= now:
                                _expire_step(session, run, step)
                                changed += 1
                        from round_robin.research.service import reconcile_public_research
                        reconcile_public_research(session, run)
                        advance_run(session, run)
                if run.execution_fence != previous_fence:
                    changed = previous_changed
                    changed += 1
        except (SQLAlchemyError, BudgetDenied):
            # An unrelated run must not be blocked by unconfirmed work.
            continue
        except Exception:
            logging.getLogger(__name__).warning("A meeting's progress could not be reconciled.")
    with session_factory() as session, session.begin():
        seen_advances = set()
        for item in session.scalars(select(Outbox).where(Outbox.kind == "advance", Outbox.status.in_(["pending", "published"]))
                .order_by(Outbox.id).with_for_update(skip_locked=True)):
            # Repair previously accumulated duplicate timers while retaining
            # one recoverable intention. Advances always inspect current state.
            if item.run_id in seen_advances:
                item.status = "done"
            else:
                seen_advances.add(item.run_id)
        for item in session.scalars(select(Outbox).where(Outbox.status == "published", Outbox.kind.in_(["advance", "execute", "finalize", "research"])).with_for_update(skip_locked=True)):
            run = session.get(Run, item.run_id)
            if not run or run.status in TERMINAL:
                item.status = "done"
                continue
            if item.kind == "execute" and not item.step_id:
                item.status = "cancelled"
                continue
            if item.step_id:
                step = session.get(Step, item.step_id, populate_existing=True)
                if step is None:
                    item.status = "done"
                    continue
                if item.kind == "execute" and not _execute_scope_valid(session, run, step):
                    item.status = "cancelled"
                    continue
                current_generation = run.configuration.get("step_dispatch", {}).get(item.step_id, {}).get("generation", 0)
                if not step or step.status in {"authorized", "succeeded", "failed", "skipped"} or item.payload.get("dispatch_generation", 0) != current_generation:
                    item.status = "done"
                    continue
            elif item.kind == "research" and run.status == "running":
                research_state = run.configuration.get("research_state")
                if research_state == "running":
                    # A lease can still return to pending before sending.
                    continue
                if research_state != "pending":
                    item.status = "done"
                    continue
                if session.scalar(select(Outbox.id).where(
                    Outbox.run_id == run.id, Outbox.kind == "research", Outbox.status == "pending",
                ).limit(1)) is not None:
                    # A recoverable delivery already exists.
                    item.status = "done"
                    continue
                if PAUSE_KEY in run.configuration:
                    # The run reconciler releases the saved pause when its
                    # gates reopen. Keep the published intent during that hold.
                    continue
            elif run.status != "queued" and item.kind != "finalize":
                item.status = "done"
                continue
            if item.published_at and aware(item.published_at) + timedelta(seconds=15) <= utcnow():
                item.status, item.due_at = "pending", utcnow()
                changed += 1
    return changed


def _reconcile_visual_liabilities():
    from round_robin.visual.recovery import reconcile_visual_liabilities
    reconcile_visual_liabilities(session_factory=SessionLocal)


def main():
    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    last_maintenance = 0.0
    while not stopped.is_set():
        for phase in (reconcile_once, dispatch_once, _reconcile_visual_liabilities):
            try:
                phase()
            except Exception:
                logging.getLogger(__name__).warning("A dispatcher phase is unavailable; continuing independent work.")
        if time.monotonic() - last_maintenance >= 60:
            try:
                from round_robin.operations.maintenance import maintenance
                from round_robin.configuration import Settings
                maintenance(SessionLocal, Settings().artifact_directory)
            except Exception:
                logging.getLogger(__name__).warning('Artifact cleanup unavailable; inspect the protected operator purge state.')
            last_maintenance = time.monotonic()
        stopped.wait(float(os.getenv("ROUND_ROBIN_DISPATCH_INTERVAL_SECONDS", "1")))


if __name__ == "__main__":
    main()
