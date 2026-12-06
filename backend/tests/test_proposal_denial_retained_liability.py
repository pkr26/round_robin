"""Tests for denied proposal retries and configuration read failures."""
from datetime import timedelta
from decimal import Decimal
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select
from backend.tests.test_orchestration import drain, elapse_retry_wait
from backend.tests.test_runtime_regressions import live_app, start_live
from backend.tests.test_study_runner import mock_registry
from round_robin.database.models import Attempt, BudgetOperation, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.orchestration import configuration as authority
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import operations_exposure
from round_robin.orchestration.circuits import _scope
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import ProviderFailure
from round_robin.worker.tasks import execute_step


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    app, config = live_app(tmp_path, monkeypatch, aggregate='20')
    factory = app.state.session_factory
    registry, requests = mock_registry(config)
    with TestClient(app) as client:
        _, run_id = start_live(client)
        with factory.begin() as session:
            advance_run(session, lock_work_run(session, run_id))
            intake = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == 'intake'))
        assert execute_step(intake, session_factory=factory, adapter_registry=registry)['status'] == 'persisted'
        with factory() as session:
            proposals = {s.provider:s.id for s in session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == 'proposal'))}
            assert len(proposals) == 3
        yield factory, registry, requests, client, run_id, proposals


def cap_at_exposure(factory, run_id, *, extra=Decimal('0')):
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        exposure = operations_exposure(list(session.scalars(select(BudgetOperation))), period='daily')
        deployment, _ = lock_policies(session, run.owner_id)
        deployment.metadata_json = {**deployment.metadata_json, 'daily_usd':str(exposure + extra)}
        return exposure + extra


def test_denied_retry_preserves_previous_unknown_send_and_is_idempotent(prepared):
    factory, registry, requests, client, run_id, proposals = prepared
    original = registry['google']
    class UnknownFirstSend:
        model = original.model
        sends = 0
        def conservative_bound(self, request): return original.conservative_bound(request)
        def generate(self, request):
            if request.stage == 'proposal':
                self.sends += 1
                raise ProviderFailure('timeout', retryable=True, may_have_sent=True)
            return original.generate(request)
    failing = UnknownFirstSend()
    registry['google'] = failing
    first = execute_step(proposals['google'], session_factory=factory, adapter_registry=registry)
    assert first['status'] == 'persisted'
    with factory() as session:
        step = session.get(Step, proposals['google'])
        assert step.status == 'pending' and step.calls == 1
        prior = session.scalar(select(Attempt).where(Attempt.step_id == step.id))
        unknown_id, bound = prior.id, Decimal(prior.reserved_usd)
        assert prior.usage_certainty == 'unknown' and bound > 0
        assert session.get(BudgetOperation, unknown_id).status == 'unknown'
    for provider in ('anthropic','openai'):
        assert execute_step(proposals[provider], session_factory=factory, adapter_registry=registry)['status'] == 'persisted'
    elapse_retry_wait(factory, proposals['google'])
    cap_at_exposure(factory, run_id)
    result = execute_step(proposals['google'], session_factory=factory, adapter_registry=registry)
    assert result == {'status':'policy_skipped', 'code':'deployment_daily_budget_exhausted'}
    assert execute_step(proposals['google'], session_factory=factory, adapter_registry=registry) == {'status':'settled'}
    assert failing.sends == 1
    drain(factory, registry)
    with factory() as session:
        unknown = session.get(BudgetOperation, unknown_id)
        assert unknown.status == 'unknown' and Decimal(unknown.reserved_usd) == bound
        step = session.get(Step, proposals['google'])
        assert (step.status,step.calls) == ('skipped',1)
        assert len(list(session.scalars(select(Attempt.id).where(Attempt.step_id == step.id)))) == 1
        assert session.get(Run, run_id).status == 'completed_with_limitations'
        assert operations_exposure([unknown]) == bound
    report = client.get(f'/api/runs/{run_id}/report').json()
    assert report['usage']['status'] == 'unknown'
    assert report['usage']['unknown_operation_ids'] == [unknown_id]
    assert report['usage']['actual_cost'] is None
    assert report['usage']['request_count'] == 6
    assert report['assessment']['synthesis_valid'] and report['assessment']['audit_succeeded']
    assert len(requests) == 5


def test_second_configuration_read_failure_rolls_back_half_open_probe(prepared, monkeypatch):
    factory, registry, requests, client, run_id, proposals = prepared
    circuit = {'open_until':(utcnow()-timedelta(seconds=1)).isoformat(), 'probe_in_flight':False}
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        scope = _scope(run, 'google')
        deployment, _ = lock_policies(session, run.owner_id)
        deployment.metadata_json = {**deployment.metadata_json, 'circuits':{scope:circuit}}
    original_read, reads = authority.read_operator_configuration, []
    def fail_second(path):
        reads.append(str(path))
        if len(reads) == 2: raise OSError('independent second-read failure')
        return original_read(path)
    with monkeypatch.context() as patch:
        patch.setattr(authority, 'read_operator_configuration', fail_second)
        result = execute_step(proposals['google'], session_factory=factory, adapter_registry=registry)
    assert result == {'status':'policy_skipped','code':'frozen_configuration_unavailable'}
    assert len(reads) >= 3, 'eager advancement must recheck restored authority'
    with factory() as session:
        step = session.get(Step, proposals['google'])
        assert (step.status,step.calls,step.infrastructure_claims) == ('skipped',0,1)
        assert step.lease_owner is None and step.lease_expires_at is None
        assert session.scalar(select(Attempt.id).where(Attempt.step_id == step.id)) is None
        deployment, _ = lock_policies(session, 'owner_local')
        assert deployment.metadata_json['circuits'][scope] == circuit
        assert len(list(session.scalars(select(BudgetOperation.id).where(BudgetOperation.run_id == run_id)))) == 2
    drain(factory, registry)
    report = client.get(f'/api/runs/{run_id}/report').json()
    assert report['execution_status'] == 'completed_with_limitations'
    assert report['assessment']['synthesis_valid'] and report['assessment']['audit_succeeded']
    assert len(requests) == 5
