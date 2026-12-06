"""Bounded terminal cleanup progresses past invalid money without new work."""

from datetime import timedelta

from round_robin.database.models import BudgetOperation, Event, Run, utcnow
from round_robin.dispatcher.service import reconcile_terminal_reserves
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from sqlalchemy import select

from backend.tests.test_orchestration import factory as factory  # noqa: PLC0414
from backend.tests.test_orchestration import seed


def terminal_hold(factory, suffix, now, *, invalid=False):
    run_id = seed(factory, suffix=suffix)
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        advance_run(session, run)
        run.first_terminal_at = now - timedelta(minutes=31)
        run.status, run.stage, run.active_started_at = "failed", "finished", None
        run.configuration = {**run.configuration, "mode": "live", "saved_state_unavailable": True}
        hold = session.get(BudgetOperation, f"finish_{run_id}")
        hold.reserved_usd = "0.38"
        hold.metadata_json = ({"unverifiable": True} if invalid else
                              {"roles_remaining": ["audit"], "initial_reserved_usd": "0.40"})
    return run_id


def test_slow_pages_advance_past_invalid_holds_and_survive_repeated_invocation(factory, monkeypatch):
    now = utcnow()
    clock = [now]
    monkeypatch.setattr("round_robin.dispatcher.service.utcnow", lambda: clock[0])
    monkeypatch.setattr("round_robin.dispatcher.service.TERMINAL_RESERVE_PAGE_SIZE", 2)
    bad = [terminal_hold(factory, name, now, invalid=True) for name in ("a", "b")]
    valid = terminal_hold(factory, "c", now)

    assert reconcile_terminal_reserves(session_factory=factory) == 0
    # A second invocation/recreated session sees the persisted slow-phase claim.
    assert reconcile_terminal_reserves(session_factory=factory) == 0
    with factory() as session:
        assert session.get(BudgetOperation, f"finish_{valid}").status == "held"

    clock[0] += timedelta(seconds=60)
    assert reconcile_terminal_reserves(session_factory=factory) == 1
    clock[0] += timedelta(seconds=60)
    assert reconcile_terminal_reserves(session_factory=factory) == 0
    clock[0] += timedelta(seconds=60)
    assert reconcile_terminal_reserves(session_factory=factory) == 0
    with factory() as session:
        hold = session.get(BudgetOperation, f"finish_{valid}")
        assert (hold.status, hold.reserved_usd) == ("released", "0")
        assert all(session.get(BudgetOperation, f"finish_{run_id}").status == "held" for run_id in bad)
        events = list(session.scalars(select(Event).where(
            Event.run_id == valid, Event.event_type == "run.retry_reserve_released")))
        assert len(events) == 1 and events[0].payload == {"reason": "retry_window_expired"}


def test_cleanup_rechecks_terminal_status_after_acquiring_run_lock(factory, monkeypatch):
    now = utcnow()
    monkeypatch.setattr("round_robin.dispatcher.service.utcnow", lambda: now)
    run_id = terminal_hold(factory, "retry_wins", now)

    def retry_before_lock(session, identity):
        # The selection was terminal, but a prior command has now queued work.
        run = session.get(Run, identity)
        run.status = "queued"
        session.flush()
        return lock_work_run(session, identity)

    monkeypatch.setattr("round_robin.dispatcher.service.lock_work_run", retry_before_lock)
    assert reconcile_terminal_reserves(session_factory=factory) == 0
    with factory() as session:
        assert session.get(Run, run_id).status == "queued"
        assert session.get(BudgetOperation, f"finish_{run_id}").status == "held"
        assert not session.scalar(select(Event.id).where(
            Event.run_id == run_id, Event.event_type == "run.retry_reserve_released"))


def test_expired_older_retry_does_not_block_a_current_start_ticket(factory, monkeypatch):
    now = utcnow()
    monkeypatch.setattr("round_robin.orchestration.admission.utcnow", lambda: now)
    prior = seed(factory, suffix="older_retry")
    with factory.begin() as session:
        run = lock_work_run(session, prior)
        advance_run(session, run)
        run.first_terminal_at = now - timedelta(minutes=30)
        run.status, run.active_started_at = "queued", None
        run.resumption_expires_at = now + timedelta(minutes=10)
    current = seed(factory, suffix="current_start")
    with factory.begin() as session:
        run = lock_work_run(session, current)
        advance_run(session, run)
        assert run.status == "running"
        old = session.get(Run, prior)
        assert old.status == "queued"
        assert old.resumption_expires_at.replace(tzinfo=now.tzinfo) == now + timedelta(minutes=10)
