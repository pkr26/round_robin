"""The audit retry uses its remaining active-time boundary.

An audit Retry is offered only when the retried call would get its 60 s minimum viable deadline before the 25 s
persistence margin (worker-dispatch-5). Until then it was offered with 26 s left and sent with a 1 s deadline.
"""

from datetime import timedelta

from sqlalchemy import select

from backend.tests.test_audit_runtime_fixes import retained_terminal_run
from backend.tests.test_orchestration import factory
from round_robin.database.models import BudgetOperation, Run, Step, utcnow
from round_robin.orchestration.policies import retryable_steps


def test_audit_retry_is_available_from_its_minimum_viable_deadline(factory, monkeypatch):
    run_id = retained_terminal_run(factory, expires_at=utcnow() + timedelta(hours=1))
    with factory.begin() as session:
        run = session.get(Run, run_id)
        step = session.scalar(select(Step).where(Step.run_id == run_id))
        step.stage = "audit"
        hold = session.get(BudgetOperation, f"finish_{run_id}")
        hold.metadata_json = {**hold.metadata_json, "roles_remaining": ["audit"]}
        for remaining in (26, 60, 84.9):
            monkeypatch.setattr("round_robin.orchestration.policies.remaining_active", lambda run, remaining=remaining: remaining)
            assert retryable_steps(session, run) == [], remaining
        monkeypatch.setattr("round_robin.orchestration.policies.remaining_active", lambda run: 85)
        assert retryable_steps(session, run) == [step]
