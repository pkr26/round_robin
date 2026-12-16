"""Publish identifiers with at-least-once delivery; recover from database state.

One run's failure stops only that run (IMPROVEMENT_PLAN 3.4; docs/adr/0003). Every loop here claims its work by
identity, reading plain columns only, and then handles each run or outbox item on its own: each run's reconciliation
is one isolated transition, and each outbox item is published or republished in its own savepoint. An item whose
saved state raises is retired once its run has finished, and otherwise waits RETRY_AFTER_ERROR. main() survives every
exception of each phase. So neither the loop nor the publication of any other meeting's work depends on one run's saved
state. What still fails closed for every run (capacity and the spending ledger) is listed in docs/adr/0003. A running run
past its active limit is finalized before any of its leases is expired, so it always frees the admission slot
(docs/adr/0004).
"""

from datetime import timedelta
from itertools import batched
import logging
import os
import signal
import threading
import time

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError

from round_robin.database.models import Attempt, BudgetOperation, Meeting, Outbox, PolicyBucket, Run, Step, utcnow
from round_robin.database.services import append_event, enqueue
from round_robin.database.session import SessionLocal
from round_robin.orchestration.saved_state import read_saved_step, read_saved_steps
from round_robin.orchestration.admission import TERMINAL, attempt_occupies_capacity, lock_work_run
from round_robin.orchestration.budget import BudgetDenied, aware, ledger_amount, reconcile_operation, release_unused_finish, remaining_active
from round_robin.orchestration.circuits import record_outcome
from round_robin.orchestration.controller import advance_run, finalize_cancelled_safely, finalize_run, isolate_transition
from round_robin.worker.app import celery_app

logger = logging.getLogger(__name__)

#: The outbox kinds this publisher owns. Export and storage services own their independent job families.
RUN_WORK = ("advance", "execute", "finalize", "research")
#: How long an outbox item whose saved state raised waits before it is tried again (docs/adr/0003).
RETRY_AFTER_ERROR = timedelta(seconds=30)


def _skipped(work, identity, error):
    """Log, without the error's message (it can quote private saved text), that one item waits for the next pass."""
    logger.warning("Dispatcher %s %s was left for the next pass after %s.", work, identity, type(error).__name__)


def _left_for_later(session, item_id, run_id, error, *, work):
    """One outbox item raised while its saved state was read: retire it if its run is gone or has finished, otherwise
    return it to pending, due after RETRY_AFTER_ERROR.

    The item's savepoint has already rolled back. Only plain columns are read and written here, so the saved data that
    raised is never decoded again. The log line names the item, its run and the error's type, never the error's message,
    which can quote private saved text.
    """
    status = session.scalar(select(Run.status).where(Run.id == run_id))
    if status is None or status in TERMINAL:
        values, outcome = {"status": "done"}, "retired because its run has finished"
    else:
        values, outcome = {"status": "pending", "due_at": utcnow() + RETRY_AFTER_ERROR}, f"retried in {RETRY_AFTER_ERROR.seconds} s"
    session.execute(update(Outbox).where(Outbox.id == item_id).values(**values).execution_options(synchronize_session=False))
    logger.warning("Dispatcher %s of outbox item %s for run %s raised %s; the item is %s.", work, item_id, run_id, type(error).__name__, outcome)


def _begin_now(session):
    """Open the pass's write transaction before its first item's savepoint, so each savepoint nests inside it.

    Legacy sqlite3 transaction mode opens a transaction only before a write. A savepoint issued first would open one
    itself and commit it when released, so on SQLite the pass would no longer be one transaction. BEGIN IMMEDIATE takes
    the write lock at once and waits for another writer, as the first write of the pass did before. A deferred BEGIN
    would not: the item reads would take a read lock, which SQLite refuses at once, without waiting, to upgrade while
    another connection writes. Callers call it only when the pass has items, so an idle pass takes no write lock, as
    before. PostgreSQL has begun already (database/services.py owner_lock takes SQLite's write lock the same way).
    """
    connection = session.connection()
    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def _send(kind, payload):
    celery_app.send_task(f"round_robin.{kind}", args=[payload], queue=os.environ.get("ROUND_ROBIN_TASK_QUEUE", "round_robin"), retry=False)


def _execute_scope_valid(session, run, step):
    if run is None or step is None or step.run_id != run.id:
        return False
    meeting = session.get(Meeting, run.meeting_id, populate_existing=True)
    return bool(meeting and meeting.owner_id == run.owner_id and meeting.deleted_at is None)


def _saved_step(session, step_id):
    """The step an outbox item names, read afresh; undecodable saved JSON raises SavedStateUnreadable."""
    return read_saved_step(session, select(Step).where(Step.id == step_id).execution_options(populate_existing=True))


def _publish(session, item, sender):
    """Publish one pending item, inside its own savepoint. Returns 1 when it was sent, otherwise 0."""
    if item is None:
        return 0
    if item.kind == "execute":
        run = session.get(Run, item.run_id, populate_existing=True)
        if run is not None and run.status in TERMINAL:
            # A finished run's step is never sent again, so its saved state is not even read.
            item.status = "done"
            return 0
        step = _saved_step(session, item.step_id) if item.step_id else None
        if not _execute_scope_valid(session, run, step):
            item.status = "cancelled"
            return 0
        current_generation = run.configuration.get("step_dispatch", {}).get(item.step_id, {}).get("generation", 0)
        if current_generation != item.payload.get("dispatch_generation", 0):
            item.status = "done"
            return 0
    item.publication_attempts = (item.publication_attempts or 0) + 1
    try:
        argument = item.run_id
        if item.kind == "execute":
            argument = {"step_id": item.step_id, "dispatch_generation": item.payload.get("dispatch_generation", 0)}
        sender(item.kind, argument)
    except Exception:
        # Redis failure leaves the original committed intention pending.
        item.due_at = utcnow() + timedelta(seconds=5)
        return 0
    item.status, item.published_at = "published", utcnow()
    return 1


def dispatch_once(*, session_factory=SessionLocal, sender=None, limit=50):
    sender = sender or _send
    published = 0
    with session_factory() as session, session.begin():
        from round_robin.operations.durability import marker_pending
        if marker_pending(session=session):
            return 0
        deployment = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        if deployment and (deployment.metadata_json.get("dispatch_locked") or deployment.metadata_json.get("restore_quarantine")):
            return 0
        # Claim the batch by identity only: each item's saved state is read inside its own savepoint below, so one
        # run's unreadable or unexpected saved value never stops the batch or rolls back what was already sent.
        work = session.execute(select(Outbox.id, Outbox.run_id).where(Outbox.status == "pending", Outbox.kind.in_(RUN_WORK), Outbox.due_at <= utcnow())
                               .order_by(Outbox.due_at, Outbox.id).limit(limit).with_for_update(skip_locked=True)).all()
        if work:
            _begin_now(session)
        for item_id, run_id in work:
            try:
                with session.begin_nested():
                    published += _publish(session, session.get(Outbox, item_id), sender)
            except SQLAlchemyError:
                # The database is unavailable or the outcome unknown: the whole pass rolls back, as it always has, and
                # what it sent is sent again (delivery is at least once).
                raise
            except Exception as error:  # noqa: BLE001 - one item's saved state never stops dispatch for the others
                _left_for_later(session, item_id, run_id, error, work="dispatch")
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


def _finished_claim(session, run, step):
    """The completed attempt of an authorized step's current claim, whose receipt settled that call's usage.

    Such a step has no call in flight: its receipt left it authorized (a fenced result, before concurrency-durability-1
    was fixed), so the lease expiry settles it. Without that attempt it is unknown whether a call was sent, so this raises
    attempt_identity_unavailable and the step stays as it is; its run still ends at its deadline, which the reconciler
    checks first (docs/adr/0004).
    """
    finished = None
    if step.lease_owner is not None:
        finished = session.scalar(select(Attempt).where(Attempt.step_id == step.id, Attempt.run_id == run.id, Attempt.lease_owner == step.lease_owner,
                                                        Attempt.completed_at.is_not(None)).order_by(Attempt.id).limit(1))
    if finished is None:
        raise BudgetDenied("attempt_identity_unavailable")
    _validate_attempt_ledger(session, run, step, finished)
    return finished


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
    if attempts:
        # A replacement cannot know whether a prior executor sent. Never blindly
        # send that attempt again. Explicit eligible final-stage retries retain
        # original counters and need a separate new reservation.
        for attempt in attempts:
            attempt.status, attempt.usage_certainty = "unknown", "unknown"
            attempt.completed_at = utcnow()
            reconcile_operation(session, attempt.id, None, "unknown")
            # The worker lost its authority: no beat proved it for 150 seconds (FAILURE_HANDLING.md JOB-12). A half-open probe
            # it held is abandoned and reopens its circuit, and a late answer from it no longer counts (orchestration-control-11).
            record_outcome(session, run, attempt.provider, attempt_id=attempt.id, abandoned=True)
        step.status, step.error_code = "failed", "worker_lost_after_authorization"
        append_event(session, run, "attempt.outcome_unknown", {"step_id": step.id, "attempt_ids": [attempt.id for attempt in attempts]})
    elif step.status == "authorized":
        # No call of this step is open, and its current claim's call has finished: settle the step (raises otherwise).
        _finished_claim(session, run, step)
        step.status, step.error_code = "failed", "lease_expired"
        append_event(session, run, "step.failed", {"step_id": step.id, "stage": step.stage, "provider": step.provider, "error_code": step.error_code})
    elif step.infrastructure_claims < 3:
        step.status = "pending"
        enqueue(session, run, "execute", step_id=step.id)
    else:
        step.status, step.error_code = "failed", "infrastructure_claim_limit"
    step.lease_owner, step.lease_expires_at = None, None


def _reconcile_run(session, run):
    """Reconcile one non-terminal run: cancellation, input expiry, the active deadline, lapsed leases, then its advance.

    The deadline comes before the leases. A running run past its active limit is finalized whatever its steps hold, so a
    step whose lease cannot be expired never keeps it running past its deadline, holding the deployment's one admission
    slot (concurrency-durability-1; docs/adr/0004). A finalized run's open attempts get their unknown outcome from the
    orphan-attempt loop once their lease ends. Returns the number of changes it made. reconcile_once runs it as one
    isolated transition of the run.
    """
    now = utcnow()
    if run.status == "cancel_requested":
        finalize_cancelled_safely(session, run)
        return 1
    if run.status == "awaiting_input":
        if run.input_expires_at and aware(run.input_expires_at) <= now:
            finalize_run(session, run, reason="input_expired")
            return 1
        return 0
    try:
        expired = bool(run.first_admitted_at and remaining_active(run) <= 0)
    except BudgetDenied as failure:
        if str(failure) != "clock_regression":
            raise
        finalize_run(session, run, reason="clock_regression")
        return 1
    if expired:
        finalize_run(session, run, reason="active_deadline_exceeded")
        return 1
    changed = 0
    for step in read_saved_steps(session, select(Step).where(Step.run_id == run.id, Step.status.in_(["claimed", "authorized"]))):
        if step.lease_expires_at is None or aware(step.lease_expires_at) <= now:
            _expire_step(session, run, step)
            changed += 1
    from round_robin.research.service import reconcile_public_research
    reconcile_public_research(session, run)
    advance_run(session, run)
    return changed


def reconcile_once(*, session_factory=SessionLocal):
    changed = 0
    with session_factory() as session:
        run_ids = list(session.scalars(select(Run.id).where(Run.status.in_(["queued", "running", "awaiting_input", "cancel_requested"]))))
        orphan_ids = list(session.scalars(select(Attempt.id).join(Run, Run.id == Attempt.run_id).where(Run.status.in_(TERMINAL), Attempt.status == "authorized", Attempt.completed_at.is_(None))))
        retained_ids = list(session.scalars(select(Run.id).join(BudgetOperation, BudgetOperation.run_id == Run.id).where(
            Run.status.in_(TERMINAL), BudgetOperation.kind == "finish_hold", BudgetOperation.status == "held")))
    for run_id in retained_ids:
        try:
            with session_factory() as session, session.begin():
                run = lock_work_run(session, run_id)
                if not run or run.status not in TERMINAL:
                    continue
                from round_robin.orchestration.policies import retryable_steps
                hold = session.get(BudgetOperation, f"finish_{run_id}")
                if hold and hold.status == "held" and not run.configuration.get("saved_state_unavailable") and not retryable_steps(session, run):
                    # This is unused authorization, not an unresolved attempt.
                    # Unknown sent exposure remains in its separate ledger row.
                    if release_unused_finish(session, run):
                        append_event(session, run, "run.retry_reserve_released", {"reason": "retry_no_longer_eligible"})
                        changed += 1
        except (SQLAlchemyError, BudgetDenied):
            continue
        except Exception as error:  # noqa: BLE001 - one terminal run's saved state never blocks the others
            _skipped("finish release for run", run_id, error)
            continue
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
                # Its circuit hears nothing here: no heartbeat runs for a finished run's step, so its call may still be live
                # past this 150-second capacity bound (admission._attempt_capacity_expiry). A probe it holds is settled by its
                # receipt, even one that arrives after this, or abandoned when the probe's lease ends (orchestration-control-11;
                # docs/adr/0020).
                append_event(session, run, "attempt.outcome_unknown", {"step_id": attempt.step_id, "attempt_ids": [attempt.id]})
                changed += 1
        except (SQLAlchemyError, BudgetDenied):
            continue
        except Exception as error:  # noqa: BLE001 - one orphan's saved state never blocks the others
            _skipped("orphan attempt", attempt_id, error)
            continue
    for run_id in run_ids:
        try:
            with session_factory() as session, session.begin():
                run = lock_work_run(session, run_id)
                if not run or run.status in TERMINAL:
                    continue
                counted = []
                # One isolated transition per run: unreadable saved state fences it and any other error (a report
                # that fails its publication gate, say) quarantines only it, so every other run is still reconciled.
                outcome = isolate_transition(session, run, lambda session, run: counted.append(_reconcile_run(session, run)),
                                             where="dispatcher reconciler")
                changed += 1 if outcome else sum(counted)
        except (SQLAlchemyError, BudgetDenied):
            # An unrelated run must not be blocked by unconfirmed work.
            continue
        except Exception as error:  # noqa: BLE001 - an environment error, or a run row that cannot be loaded: it waits
            _skipped("run", run_id, error)
            continue
    with session_factory() as session, session.begin():
        # Repair previously accumulated duplicate timers while retaining one recoverable intention. Advances always
        # inspect current state. Only identities are read, so no item's saved payload is decoded here.
        seen_advances, duplicates = set(), []
        for item_id, run_id in session.execute(select(Outbox.id, Outbox.run_id).where(Outbox.kind == "advance", Outbox.status.in_(["pending", "published"]))
                                               .order_by(Outbox.id).with_for_update(skip_locked=True)).all():
            if run_id in seen_advances:
                duplicates.append(item_id)
            else:
                seen_advances.add(run_id)
        for chunk in batched(duplicates, 500):
            session.execute(update(Outbox).where(Outbox.id.in_(chunk)).values(status="done").execution_options(synchronize_session=False))
        # Republish work whose delivery may have been lost, each item in its own savepoint, as dispatch_once does.
        republishable = session.execute(select(Outbox.id, Outbox.run_id).where(Outbox.status == "published", Outbox.kind.in_(RUN_WORK))
                                        .order_by(Outbox.id).with_for_update(skip_locked=True)).all()
        if republishable:
            _begin_now(session)
        for item_id, run_id in republishable:
            try:
                with session.begin_nested():
                    changed += _republish(session, session.get(Outbox, item_id))
            except SQLAlchemyError:
                raise
            except Exception as error:  # noqa: BLE001 - one item's saved state never stops republication for the others
                _left_for_later(session, item_id, run_id, error, work="republication")
    return changed


def _republish(session, item):
    """Return one published item whose delivery may be lost to pending, inside its own savepoint. Returns 1 if it was."""
    if item is None:
        return 0
    run = session.get(Run, item.run_id)
    if not run or run.status in TERMINAL:
        item.status = "done"
        return 0
    if item.kind == "execute" and not item.step_id:
        item.status = "cancelled"
        return 0
    if item.step_id:
        step = _saved_step(session, item.step_id)
        if step is None:
            item.status = "done"
            return 0
        if item.kind == "execute" and not _execute_scope_valid(session, run, step):
            item.status = "cancelled"
            return 0
        current_generation = run.configuration.get("step_dispatch", {}).get(item.step_id, {}).get("generation", 0)
        if step.status in {"authorized", "succeeded", "failed", "skipped"} or item.payload.get("dispatch_generation", 0) != current_generation:
            item.status = "done"
            return 0
    elif run.status != "queued":
        item.status = "done"
        return 0
    if item.published_at and aware(item.published_at) + timedelta(seconds=15) <= utcnow():
        item.status, item.due_at = "pending", utcnow()
        return 1
    return 0


def _image_reconcile():
    from round_robin.worker.image_tasks import reconcile_image_operations
    reconcile_image_operations()


def _image_dispatch():
    from round_robin.worker.image_tasks import dispatch_pending_image_operations
    dispatch_pending_image_operations()


def _run_phase(name, work):
    """One phase of a dispatcher iteration. Its failure never ends the loop or skips the phases after it.

    A database error is expected while PostgreSQL is unavailable and passes silently, as it always has; any other
    error is logged by type only (its message can quote private saved text) and the next iteration tries again.
    """
    try:
        work()
    except SQLAlchemyError:
        pass
    except Exception as error:  # noqa: BLE001 - the dispatcher must outlive any one phase's failure
        logger.warning("Dispatcher %s phase failed with %s; the next iteration retries it.", name, type(error).__name__)


def main():
    stopped = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    signal.signal(signal.SIGINT, lambda *_: stopped.set())
    last_maintenance = 0.0
    while not stopped.is_set():
        # Each phase is isolated: one run's error stays inside reconcile_once, and anything that still escapes a
        # phase is logged while the other phases and the next iteration go on (complexity-metrics-1).
        _run_phase("reconcile", reconcile_once)
        _run_phase("dispatch", dispatch_once)
        _run_phase("image reconcile", _image_reconcile)
        _run_phase("image dispatch", _image_dispatch)
        if time.monotonic() - last_maintenance >= 60:
            try:
                from round_robin.operations.maintenance import maintenance
                from round_robin.configuration import Settings
                maintenance(SessionLocal, Settings().artifact_directory)
            except Exception:
                logger.warning('Artifact cleanup unavailable; inspect the protected operator purge state.')
            last_maintenance = time.monotonic()
        stopped.wait(float(os.getenv("ROUND_ROBIN_DISPATCH_INTERVAL_SECONDS", "1")))


if __name__ == "__main__":
    main()
