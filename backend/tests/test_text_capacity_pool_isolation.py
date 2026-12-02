"""Optional visual state cannot remove text capacity or its finishing time."""

from copy import deepcopy
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, text

from backend.tests.test_image_provider import synthetic_image_configuration
from backend.tests.test_image_worker import seed_image
from backend.tests.test_orchestration import drain, factory, seed
from round_robin.database.models import BudgetOperation, Meeting, Owner, PreflightRecord, Run, Step, utcnow
from round_robin.database.visual_models import DesignOperation, DesignSession
from round_robin.orchestration.admission import capacity_delay_seconds, provider_capacity_available
from round_robin.orchestration.budget import operations_exposure


def visual_rows(session):
    # Raw reads also certify opaque/unreadable optional payloads are untouched.
    return [tuple(row) for row in session.execute(text(
        'SELECT id, session_id, provider, payload, created_at FROM design_operations ORDER BY id'
    ))]


@pytest.mark.parametrize('condition', [
    'healthy_call', 'authorized_tombstone', 'unknown_tombstone', 'three_tombstones',
    'invalid_provider', 'different_owner', 'invalid_json',
])
def test_text_meetings_finish_without_reading_or_mutating_visual_capacity(factory, condition):
    seed_image(factory, synthetic_image_configuration())
    now = utcnow()
    with factory.begin() as session:
        design = session.get(DesignSession, 'design_image')
        operation = session.get(DesignOperation, 'image_operation_one')
        operation.payload = {**operation.payload, 'status': 'authorized',
                             'lease_expires_at': (now + timedelta(seconds=720)).isoformat()}
        if condition != 'healthy_call':
            design.status = 'deleted'
            session.get(Meeting, design.meeting_id).deleted_at = now
            operation.payload = {'status': 'unknown' if condition == 'unknown_tombstone' else 'authorized'}
        if condition == 'invalid_provider': operation.provider = 'unrecognized_provider'
        if condition == 'different_owner': design.owner_id = 'unrecognized_owner'
        session.add(BudgetOperation(id=operation.id, run_id=design.id, owner_id='owner_image',
                                    kind='visual_generation', status='unknown', reserved_usd='0.60',
                                    metadata_json={'model_call': True, 'provider': 'openai', 'session_id': design.id}))
        if condition == 'three_tombstones':
            for number, provider in enumerate(('anthropic', 'google')):
                session.add(DesignOperation(id=f'old_critic_{number}', session_id=design.id,
                                            provider=provider, payload={'status': 'unknown'}))
    if condition == 'invalid_json':
        with factory.begin() as session:
            session.execute(text('UPDATE design_operations SET payload=:value'), {'value': '{unreadable'})
    with factory() as session:
        before_rows = visual_rows(session)
        ledger = session.get(BudgetOperation, 'image_operation_one')
        before_ledger = deepcopy({column.name: getattr(ledger, column.name) for column in ledger.__table__.columns})
        assert capacity_delay_seconds(session) == 0
        assert all(provider_capacity_available(session, provider, mandatory=mandatory)
                   for provider in ('openai', 'anthropic', 'google') for mandatory in (False, True))
    first, other = seed(factory, suffix='first_text'), seed(factory, suffix='other_text')
    with factory.begin() as session:
        session.add(Owner(id='owner_independent'))
        session.get(Run, other).owner_id = 'owner_independent'
        session.get(Meeting, 'meeting_other_text').owner_id = 'owner_independent'
        session.get(PreflightRecord, 'preflight_other_text').owner_id = 'owner_independent'
    drain(factory)
    with factory() as session:
        for run_id in (first, other):
            assert (session.get(Run, run_id).status, session.get(Run, run_id).stop_reason) == ('completed', 'protocol_complete')
            proposals = list(session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == 'proposal')))
            assert len(proposals) == 3 and all(step.status == 'succeeded' and step.calls == 1 for step in proposals)
        assert visual_rows(session) == before_rows
        ledger = session.get(BudgetOperation, 'image_operation_one')
        assert {column.name: getattr(ledger, column.name) for column in ledger.__table__.columns} == before_ledger
        assert operations_exposure([ledger]) == Decimal('0.60')
        assert capacity_delay_seconds(session) == 0


def test_text_runtime_does_not_require_optional_visual_tables(factory):
    with factory.begin() as session:
        for table in ('design_reviews', 'design_versions', 'design_operations', 'design_sessions'):
            session.execute(text('DROP TABLE ' + table))
    run_id = seed(factory)
    drain(factory)
    with factory() as session:
        assert session.get(Run, run_id).status == 'completed'
        assert capacity_delay_seconds(session) == 0
        assert provider_capacity_available(session, 'openai', mandatory=True)
