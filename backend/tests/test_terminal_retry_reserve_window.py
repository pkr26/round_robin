"""A terminal retry cannot renew the original finishing authorization."""

from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from round_robin.database.models import BudgetOperation, Run, utcnow
from round_robin.database.services import append_event
from round_robin.orchestration.admission import admit_run, lock_work_run
from round_robin.orchestration.budget import BudgetDenied, release_unused_finish
from round_robin.orchestration.controller import (
    advance_run,
    fence_unreadable_saved_state,
    quarantine_publication,
)
from round_robin.orchestration.policies import retryable_steps
from round_robin.orchestration.retry_reserve import (
    mark_first_terminal,
    retry_reserve_deadline,
    retry_reserve_expired,
)

from backend.tests.test_audit_runtime_fixes import retained_terminal_run
from backend.tests.test_orchestration import factory as factory  # noqa: PLC0414
from backend.tests.test_orchestration import seed


def test_first_terminal_window_survives_retries_later_events_and_reterminalization():
    now = datetime(2026, 12, 5, 12, tzinfo=UTC)
    run = SimpleNamespace(first_terminal_at=None, created_at=now - timedelta(hours=1),
                          status="running", report_version=0)
    assert retry_reserve_deadline(run) is None
    mark_first_terminal(run, now=now)
    for status in ("failed", "queued", "running", "completed_with_limitations", "failed"):
        run.status = status
        run.updated_at = now + timedelta(days=1)
        mark_first_terminal(run, now=now + timedelta(days=1))
        assert run.first_terminal_at == now
        assert retry_reserve_deadline(run) == now + timedelta(minutes=30)
    before = now + timedelta(minutes=30, microseconds=-1)
    assert not retry_reserve_expired(run, now=before)
    assert retry_reserve_expired(run, now=now + timedelta(minutes=30))
    offset = timezone(timedelta(hours=-7))
    assert retry_reserve_expired(run, now=(now + timedelta(minutes=30)).astimezone(offset))


@pytest.mark.parametrize("status,report_version", [("failed", 0), ("completed", 0), ("running", 1), ("queued", 2)])
def test_legacy_terminal_history_uses_creation_time_without_read_or_reterminal_renewal(status, report_version):
    created = datetime(2026, 12, 1, tzinfo=UTC)
    run = SimpleNamespace(first_terminal_at=None, created_at=created.replace(tzinfo=None),
                          status=status, report_version=report_version)
    assert retry_reserve_deadline(run) == created + timedelta(minutes=30)
    assert run.first_terminal_at is None
    mark_first_terminal(run, now=created + timedelta(days=3))
    assert run.first_terminal_at == created


def test_shared_retry_expiry_preserves_earlier_funding_and_rejects_released_hold(factory, monkeypatch):
    now = utcnow()
    run_id = retained_terminal_run(factory, expires_at=now + timedelta(hours=1))
    clock = [now]
    monkeypatch.setattr("round_robin.orchestration.policies.utcnow", lambda: clock[0])
    with factory.begin() as session:
        run = session.get(Run, run_id)
        run.first_terminal_at = now
        assert retryable_steps(session, run)
        append_event(session, run, "attempt.outcome_unknown", {})
        clock[0] = now + timedelta(minutes=30, microseconds=-1)
        assert retryable_steps(session, run)
        clock[0] = now + timedelta(minutes=30)
        assert retryable_steps(session, run) == []
        clock[0] = now
        run.configuration = {**run.configuration, "expires_at": now.isoformat()}
        assert retryable_steps(session, run) == []
        run.configuration = {**run.configuration, "expires_at": (now + timedelta(hours=1)).isoformat()}
        assert release_unused_finish(session, run)
        assert retryable_steps(session, run) == []
        unknown = session.get(BudgetOperation, "attempt_still_unknown")
        assert (unknown.status, unknown.reserved_usd) == ("unknown", "0.02")
        session.delete(session.get(BudgetOperation, "finish_" + run_id))
        session.flush()
        assert retryable_steps(session, run) == []


def test_expired_queued_manual_retry_preserves_ticket_and_running_admitted_work(factory, monkeypatch):
    run_id = seed(factory)
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        advance_run(session, run)
        now = utcnow()
        run.first_terminal_at = now - timedelta(minutes=30)
        run.recovery_generation = 1
        run.resumption_expires_at = now + timedelta(minutes=29)
        ticket = run.resumption_expires_at
        monkeypatch.setattr("round_robin.orchestration.admission.utcnow", lambda: now)
        assert admit_run(session, run) is True
        hold = session.get(BudgetOperation, "finish_" + run_id)
        original_hold = (hold.status, hold.reserved_usd, hold.metadata_json)
        run.status, run.active_started_at = "queued", None
        with pytest.raises(BudgetDenied, match="^resumption_expired$"):
            admit_run(session, run)
        assert run.resumption_expires_at == ticket
        assert (hold.status, hold.reserved_usd, hold.metadata_json) == original_hold


@pytest.mark.parametrize("fence", [fence_unreadable_saved_state, quarantine_publication])
def test_emergency_terminal_anchor_and_hold_are_preserved_on_later_progress(factory, monkeypatch, fence):
    run_id = seed(factory)
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        advance_run(session, run)
        now = utcnow()
        clock = [now]
        monkeypatch.setattr("round_robin.orchestration.controller.utcnow", lambda: clock[0])
        hold = session.get(BudgetOperation, "finish_" + run_id)
        original_hold = (hold.status, hold.reserved_usd, hold.metadata_json)
        fence(session, run)
        assert run.first_terminal_at == now
        assert (hold.status, hold.reserved_usd, hold.metadata_json) == original_hold
        clock[0] += timedelta(hours=1)
        fence(session, run)
        assert run.first_terminal_at == now
        assert (hold.status, hold.reserved_usd, hold.metadata_json) == original_hold
