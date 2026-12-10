"""Reasoning-length final replies fit inside their durable execution envelope."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json

import pytest
from sqlalchemy import select

from backend.tests.test_orchestration import drain, factory, seed
from backend.tests.test_provider_configuration import synthetic_configuration
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database import models, services
from round_robin.database.models import Attempt, BudgetOperation, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.orchestration import admission, budget, configuration, controller, policies
from round_robin.providers.base import ProviderFailure
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker import tasks
from round_robin.worker.app import celery_app


@pytest.mark.parametrize("long_stage", ["synthesis", "audit"])
def test_reasoning_length_final_reply_completes_within_the_original_meeting_budget(
    factory, tmp_path, monkeypatch, long_stage,
):
    operator = synthetic_configuration()
    operator["models"] = {
        "openai": "gpt-5-mini",
        "anthropic": "claude-sonnet-4-6",
        "google": "gemini-3-flash-preview",
    }
    for price in operator["pricing"].values():
        price["billable_output_bound_tokens"] = 65536
    path = tmp_path / "operator.json"
    path.write_text(json.dumps(operator))
    path.chmod(0o600)
    settings = replace(Settings(), paid_access_enabled=True, execution_mode="live", provider_config_file=path)
    monkeypatch.setattr(configuration, "settings", settings)

    frozen = run_configuration(settings, "live")
    run_id = seed(factory, config=frozen)
    with factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked = False
            policy.limit_usd = "10"
            policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}

    now = utcnow()

    def clock():
        return now

    for module in (models, services, admission, budget, configuration, controller, policies, tasks):
        monkeypatch.setattr(module, "utcnow", clock)

    observed = []
    cleared_lease_capacity = []
    reasoning_seconds = 110
    charge = Decimal("0.0123")

    class SyntheticTimedProvider(SimulatedProvider):
        def __init__(self, provider):
            super().__init__(provider)
            self.model = frozen["models"][provider]

        def conservative_bound(self, request):
            request.packet()
            return charge

        def generate(self, request):
            nonlocal now
            with factory() as session:
                step = session.get(Step, request.step_id)
                lease_seconds = (budget.aware(step.lease_expires_at) - clock()).total_seconds()
                observed.append((request.stage, request.timeout_seconds, lease_seconds))
                if request.stage == long_stage and request.timeout_seconds >= reasoning_seconds:
                    attempt = session.scalars(select(Attempt).where(Attempt.step_id == step.id)).one()
                    saved_at = budget.aware(attempt.authorized_at)
                    step.lease_expires_at = None
                    session.flush()
                    # Observe the authorization without the step lease in a
                    # disposable transaction, as cancellation would leave it.
                    cleared_lease_capacity.extend(
                        admission.attempt_occupies_capacity(
                            session, attempt, now=saved_at + timedelta(seconds=age),
                        )
                        for age in (150, lease_seconds - 0.000001, lease_seconds)
                    )
            if request.stage == long_stage:
                now += timedelta(seconds=min(reasoning_seconds, request.timeout_seconds))
                if request.timeout_seconds < reasoning_seconds:
                    raise ProviderFailure("timeout", retryable=True, cost_usd=charge)
            return replace(super().generate(request), cost_usd=charge, simulated=False)

    drain(factory, {provider: SyntheticTimedProvider(provider) for provider in frozen["models"]})

    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stop_reason) == ("completed", "protocol_complete"), observed
        assert run.configuration["limits"]["active_seconds"] == 600
        assert run.active_seconds == pytest.approx(reasoning_seconds, abs=1)
        step = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == long_stage))
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == step.id)).one()
        ledger = session.get(BudgetOperation, attempt.id)
        assert step.status == "succeeded" and step.calls == 1
        assert ledger.status == "settled" and Decimal(ledger.settled_usd) == charge

    assert all(timeout <= 90 for stage, timeout, _ in observed if stage in {"intake", "proposal"})
    [(_, timeout, lease)] = [call for call in observed if call[0] == long_stage]
    soft = tasks.execute_task.soft_time_limit or celery_app.conf.task_soft_time_limit
    hard = tasks.execute_task.time_limit or celery_app.conf.task_time_limit
    visibility = celery_app.conf.broker_transport_options["visibility_timeout"]
    assert reasoning_seconds <= timeout
    assert timeout + 25 <= soft < hard < lease < visibility
    assert cleared_lease_capacity == [True, True, False]
