"""Receipt ambiguity and exact active-deadline boundaries."""

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from backend.tests.test_orchestration import factory  # noqa: PLC0414
from backend.tests.test_changed_round_authority import dropped_receipt, receipt_values, row_values, step_values
from round_robin.database.models import Attempt, BudgetOperation, Event, Run, Step, utcnow
from round_robin.dispatcher import service
from round_robin.orchestration import budget

def test_recovery_refuses_duplicate_same_lease_receipts_as_one_atomic_decision(factory, monkeypatch):
    run_id, step_id, attempt_id, adapter = dropped_receipt(factory, monkeypatch)
    with factory.begin() as session:
        attempt = row_values(session.get(Attempt, attempt_id))
        operation = row_values(session.get(BudgetOperation, attempt_id))
        attempt["id"], operation["id"] = "duplicate_receipt", "duplicate_receipt"
        session.add(Attempt(**attempt))
        session.add(BudgetOperation(**operation))
    with factory() as session:
        before = {identity: receipt_values(session, identity) for identity in (attempt_id, "duplicate_receipt")}
        before_step = step_values(session, step_id)
    for _ in range(2):
        service.reconcile_once(session_factory=factory)
    with factory() as session:
        assert step_values(session, step_id) == before_step
        assert {identity: receipt_values(session, identity) for identity in before} == before
        assert session.get(Run, run_id).status == "running"
    assert adapter.calls == 1

@pytest.mark.parametrize("seconds_remaining,settled", [(Decimal("0"), False), (Decimal("0.000001"), True)])
def test_deadline_tie_precedes_receipt_recovery_and_preserves_receipt(factory, monkeypatch, seconds_remaining, settled):
    run_id, step_id, attempt_id, adapter = dropped_receipt(factory, monkeypatch)
    instant = utcnow()
    monkeypatch.setattr(service, "utcnow", lambda: instant)
    monkeypatch.setattr(budget, "utcnow", lambda: instant)
    with factory.begin() as session:
        run = session.get(Run, run_id)
        run.active_started_at = instant - timedelta(seconds=600 - float(seconds_remaining))
        run.active_seconds = 0
        session.get(Step, step_id).lease_expires_at = instant
    with factory() as session:
        before = receipt_values(session, attempt_id)
        prior_failure_count = len(list(session.scalars(select(Event.id).where(Event.run_id == run_id, Event.event_type == "step.failed"))))
    service.reconcile_once(session_factory=factory)
    with factory() as session:
        run, step = session.get(Run, run_id), session.get(Step, step_id)
        assert receipt_values(session, attempt_id) == before
        failures = list(session.scalars(select(Event.id).where(Event.run_id == run_id, Event.event_type == "step.failed")))
        assert len(failures) == prior_failure_count + int(settled)
        if settled:
            assert run.status == "running"
            assert step.status == "failed" and step.lease_owner is None
        else:
            assert run.status == "failed" and run.stop_reason == "active_deadline_exceeded"
            # Terminal fencing discards content, but a sent authorization is a
            # failed paid contribution, never an unsent skipped contribution.
            assert step.status == "failed" and step.error_code == "active_deadline_exceeded"
            assert step.lease_owner is None and step.lease_expires_at is None
            assert step.result_json is None
    assert adapter.calls == 1
