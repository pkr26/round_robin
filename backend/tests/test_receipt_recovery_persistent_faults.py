"""Fresh independent controls for permanent receipt loss and recovery rollback."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError

from backend.tests.test_orchestration import factory, seed
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Event, Outbox, ReportVersion, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.dispatcher import service
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import ProviderFailure
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker import tasks


def initialize(factory, monkeypatch, unknown):
    from dataclasses import replace as _live_profile_replace
    from round_robin.orchestration import configuration as _live_profile_configuration
    monkeypatch.setattr(_live_profile_configuration, "settings", _live_profile_replace(_live_profile_configuration.settings, execution_mode="live"))
    monkeypatch.setattr('round_robin.orchestration.configuration.verify_frozen_configuration', lambda _: None)
    config = run_configuration(Settings(provider_config_file=None), 'simulated')
    config.update(mode='live', funded=True)
    run_id = seed(factory, suffix='new_tester_faults', config=config)
    with factory.begin() as session:
        for policy in lock_policies(session, 'owner_test'):
            policy.spending_locked = False
            policy.limit_usd = '13'
            policy.metadata_json = {'daily_usd': '13', 'monthly_usd': '41'}
        advance_run(session, lock_work_run(session, run_id))
        step_id = session.scalars(select(Step.id).where(Step.run_id == run_id)).one()
        for item in session.scalars(select(Outbox).where(Outbox.run_id == run_id)):
            item.status = 'done'
    sent = {}

    class PausingProvider(SimulatedProvider):
        def conservative_bound(self, request):
            return Decimal('0.237')

        def generate(self, request):
            output = super().generate(request)
            with factory.begin() as session:
                step = session.get(Step, step_id)
                sent['lease'] = step.lease_owner
                deployment, _ = lock_policies(session, 'owner_test')
                deployment.metadata_json = {**deployment.metadata_json, 'dispatch_locked': True}
            sent['done'] = True
            if unknown:
                raise ProviderFailure('tester_response_lost', may_have_sent=True)
            return replace(output, simulated=False, cost_usd=Decimal('0.109'))

    return run_id, step_id, PausingProvider('openai'), sent


def immutable_receipt(session, attempt_id):
    def row(model):
        item = session.get(model, attempt_id)
        return deepcopy({column.name: getattr(item, column.name) for column in item.__table__.columns})
    return row(Attempt), row(BudgetOperation)


@pytest.mark.parametrize('unknown', [False, True])
def test_all_receipt_persistence_retries_fail_then_redelivery_never_resends(factory, monkeypatch, unknown):
    run_id, step_id, provider, sent = initialize(factory, monkeypatch, unknown)
    failures = []
    engine = factory.kw['bind']

    def reject_events(connection, cursor, statement, parameters, context, executemany):
        if sent.get('done') and statement.startswith('INSERT INTO events'):
            failures.append(statement)
            raise OperationalError('tester permanent post-send event volume failure', {}, Exception('synthetic'))

    event.listen(engine, 'before_cursor_execute', reject_events)
    try:
        answer = tasks.execute_step(step_id, session_factory=factory, adapter_registry={'openai': provider})
    finally:
        event.remove(engine, 'before_cursor_execute', reject_events)
    assert len(failures) == 3 and answer['status'] == 'persistence_unconfirmed', (len(failures), answer)
    assert provider.calls == 1
    with factory() as session:
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == step_id)).one()
        attempt_id = attempt.id
        assert attempt.status == 'authorized' and attempt.completed_at is None and attempt.response_json is None
        assert session.get(BudgetOperation, attempt_id).status == 'reserved'
        assert session.get(Step, step_id).status == 'authorized'
    assert tasks.execute_step(step_id, session_factory=factory, adapter_registry={'openai': provider})['status'] == 'already_claimed'
    with factory.begin() as session:
        session.get(Step, step_id).lease_expires_at = utcnow() - timedelta(seconds=3)
    service.reconcile_once(session_factory=factory)
    with factory() as session:
        step, attempt = session.get(Step, step_id), session.get(Attempt, attempt_id)
        assert (step.status, step.error_code, step.lease_owner) == ('failed', 'worker_lost_after_authorization', None)
        assert attempt.status == attempt.usage_certainty == 'unknown' and attempt.completed_at
        assert session.get(BudgetOperation, attempt_id).status == 'unknown'
        before = immutable_receipt(session, attempt_id)
    assert tasks.execute_step(step_id, session_factory=factory, adapter_registry={'openai': provider})['status'] == 'settled'
    with factory.begin() as session:
        session.get(Run, run_id).active_started_at = utcnow() - timedelta(seconds=811)
    service.reconcile_once(session_factory=factory)
    with factory() as session:
        assert session.get(Run, run_id).stop_reason == 'active_deadline_exceeded'
        report = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one()
        assert attempt_id in report.content['usage']['unknown_operation_ids']
        assert immutable_receipt(session, attempt_id) == before
        assert not list(session.scalars(select(Outbox).where(Outbox.step_id == step_id, Outbox.kind == 'execute', Outbox.status.in_(['pending', 'published']))))
    assert provider.calls == 1


@pytest.mark.parametrize('unknown', [False, True])
def test_recovery_failure_event_write_rolls_back_then_recovers_exactly_once(factory, monkeypatch, unknown):
    run_id, step_id, provider, sent = initialize(factory, monkeypatch, unknown)
    answer = tasks.execute_step(step_id, session_factory=factory, adapter_registry={'openai': provider})
    assert answer['status'] == 'late_result_fenced'
    with factory.begin() as session:
        step = session.get(Step, step_id)
        step.status, step.error_code = 'authorized', None
        step.lease_owner, step.lease_expires_at = sent['lease'], utcnow() - timedelta(seconds=2)
        attempt_id = session.scalars(select(Attempt.id).where(Attempt.step_id == step_id)).one()
    with factory() as session:
        before = immutable_receipt(session, attempt_id)
        prior_failures = len(list(session.scalars(select(Event.id).where(Event.run_id == run_id, Event.event_type == 'step.failed'))))
    engine = factory.kw['bind']
    failures = []

    def reject_recovery_event(connection, cursor, statement, parameters, context, executemany):
        if statement.startswith('INSERT INTO events'):
            failures.append(statement)
            raise OperationalError('tester recovery event write unavailable', {}, Exception('synthetic'))

    event.listen(engine, 'before_cursor_execute', reject_recovery_event)
    try:
        service.reconcile_once(session_factory=factory)
    finally:
        event.remove(engine, 'before_cursor_execute', reject_recovery_event)
    assert len(failures) == 1
    with factory() as session:
        step = session.get(Step, step_id)
        assert step.status == 'authorized' and step.lease_owner == sent['lease']
        assert immutable_receipt(session, attempt_id) == before
        assert len(list(session.scalars(select(Event.id).where(Event.run_id == run_id, Event.event_type == 'step.failed')))) == prior_failures
    for _ in range(3):
        service.reconcile_once(session_factory=factory)
        tasks.execute_step(step_id, session_factory=factory, adapter_registry={'openai': provider})
    with factory() as session:
        step = session.get(Step, step_id)
        assert (step.status, step.error_code, step.lease_owner, step.lease_expires_at) == ('failed', 'late_result_fenced', None, None)
        assert immutable_receipt(session, attempt_id) == before
        assert len(list(session.scalars(select(Event.id).where(Event.run_id == run_id, Event.event_type == 'step.failed')))) == prior_failures + 1
        assert not list(session.scalars(select(Outbox).where(Outbox.step_id == step_id, Outbox.kind == 'execute', Outbox.status.in_(['pending', 'published']))))
    assert provider.calls == 1
