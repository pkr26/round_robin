"""Saved finish reserves determine whether manual retries fit.

A synthesis Retry is offered only when the retried call would get its 60 s minimum viable deadline before the
synthesis's tail (half the finish reserve, at least 95 s) and the 25 s margin (worker-dispatch-5). A reserve below the
190 s floor counts as 190 s, as it does in the worker, which would refuse the call otherwise.
"""

from datetime import timedelta

import pytest

from backend.tests.test_audit_runtime_fixes import retained_terminal_run
from backend.tests.test_orchestration import factory
from round_robin.database.models import Run, utcnow
from round_robin.orchestration.policies import retryable_steps


@pytest.mark.parametrize("reserved, threshold", [(300, 235), (190, 180), (100, 180)])
def test_synthesis_retry_uses_configured_finish_seconds(factory, monkeypatch, reserved, threshold):
    run_id = retained_terminal_run(factory, expires_at=utcnow() + timedelta(hours=1))
    with factory.begin() as session:
        run = session.get(Run, run_id)
        run.configuration = {
            **run.configuration,
            "finish_policy": {**run.configuration["finish_policy"], "reserved_active_seconds": reserved},
        }
        monkeypatch.setattr("round_robin.orchestration.policies.remaining_active", lambda run: threshold - 0.5)
        assert retryable_steps(session, run) == []
        monkeypatch.setattr("round_robin.orchestration.policies.remaining_active", lambda run: threshold)
        assert len(retryable_steps(session, run)) == 1
