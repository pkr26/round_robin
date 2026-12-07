"""Independent saved-authority regression: completed round0 receipt cannot settle round1."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import pytest
from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified
from backend.tests.test_orchestration import factory, seed
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Event, Outbox, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.dispatcher import service
from round_robin.orchestration import budget
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker import tasks

def row_values(row):
    return deepcopy({column.name: getattr(row, column.name) for column in row.__table__.columns})

def receipt_values(session, attempt_id):
    values = (row_values(session.get(Attempt, attempt_id)), row_values(session.get(BudgetOperation, attempt_id)))
    return json.dumps(values, sort_keys=True, default=str)

def step_values(session, step_id):
    return row_values(session.get(Step, step_id))

def dropped_receipt(factory, monkeypatch, *, change_round_during_send=False):
    """Make a real paid-shaped receipt, then retain its historical live lease."""
    from dataclasses import replace as _live_profile_replace
    from round_robin.orchestration import configuration as _live_profile_configuration
    monkeypatch.setattr(_live_profile_configuration, "settings", _live_profile_replace(_live_profile_configuration.settings, execution_mode="live"))
    monkeypatch.setattr('round_robin.orchestration.configuration.verify_frozen_configuration', lambda _: None)
    settings = run_configuration(Settings(provider_config_file=None), 'simulated')
    settings.update(mode='live', funded=True)
    run_id = seed(factory, suffix='supplemental', config=settings)
    with factory.begin() as session:
        for policy in lock_policies(session, 'owner_test'):
            policy.spending_locked = False
            policy.limit_usd = '10'
            policy.metadata_json = {'daily_usd': '10', 'monthly_usd': '50'}
        advance_run(session, lock_work_run(session, run_id))
        step_id = session.scalars(select(Step.id).where(Step.run_id == run_id)).one()
        for item in session.scalars(select(Outbox).where(Outbox.run_id == run_id)):
            item.status = 'done'
    authorized = {}

    class Adapter(SimulatedProvider):

        def conservative_bound(self, request):
            return Decimal('0.0625')

        def generate(self, request):
            result = super().generate(request)
            with factory.begin() as session:
                step = session.get(Step, request.step_id)
                authorized.update(lease=step.lease_owner, expiry=step.lease_expires_at)
                if change_round_during_send:
                    step.round += 1
                (deployment, _) = lock_policies(session, 'owner_test')
                deployment.metadata_json = {**deployment.metadata_json, 'dispatch_locked': True}
            return replace(result, cost_usd=Decimal('0.03125'), simulated=False)
    adapter = Adapter('openai')
    outcome = tasks.execute_step(step_id, session_factory=factory, adapter_registry={'openai': adapter})
    assert outcome['status'] == 'late_result_fenced', outcome
    assert adapter.calls == 1
    with factory.begin() as session:
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == step_id)).one()
        assert attempt.completed_at and attempt.usage_certainty == 'reported'
        assert attempt.response_json['content_discarded'] is True
        step = session.get(Step, step_id)
        if change_round_during_send:
            assert step.status == 'authorized' and step.round == 1
        step.status = 'authorized'
        step.error_code = None
        step.lease_owner = authorized['lease']
        step.lease_expires_at = utcnow() - timedelta(seconds=2)
        return (run_id, step_id, attempt.id, adapter)

@pytest.mark.parametrize('when', ['during_send', 'after_completion'])
def test_recovery_cannot_settle_a_different_logical_round_using_previous_round_receipt(factory, monkeypatch, when):
    (run_id, step_id, attempt_id, adapter) = dropped_receipt(factory, monkeypatch, change_round_during_send=when == 'during_send')
    if when == 'after_completion':
        with factory.begin() as session:
            step = session.get(Step, step_id)
            assert step.round == 0
            step.round = 1
    with factory() as session:
        receipt_before = receipt_values(session, attempt_id)
        step_before = step_values(session, step_id)
        failures_before = list(session.scalars(select(Event.id).where(Event.run_id == run_id, Event.event_type == 'step.failed')))
    service.reconcile_once(session_factory=factory)
    with factory() as session:
        assert receipt_values(session, attempt_id) == receipt_before
        assert step_values(session, step_id) == step_before
        assert list(session.scalars(select(Event.id).where(Event.run_id == run_id, Event.event_type == 'step.failed'))) == failures_before
        assert session.get(Run, run_id).status == 'running'
    assert adapter.calls == 1
