"""Each stage uses its own latency estimate at paid dispatch and persistence."""


from dataclasses import replace
import json

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from backend.tests.test_final_role_failover import Workflow
from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_study_runner import mock_registry
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, Base, BudgetOperation, Run, Step, utcnow
from round_robin.orchestration import configuration
from round_robin.schemas.provider_configuration import ProviderConfiguration


P50 = {'intake': 37.5, 'proposal': 41.0, 'synthesis': 58.25, 'audit': 62.0}


TAIL = {'intake': 190, 'proposal': 190, 'synthesis': 95, 'audit': 0}


@pytest.fixture
def mixed(tmp_path, monkeypatch, request):
    raw = synthetic_configuration()
    if 'heterogeneous' in request.node.name:
        raw['latency'] = {'version': 'stage-latency-v1', 'basis': 'uncalibrated_assumption', 'stage_p50_seconds': P50}
    for cap in raw['capabilities'].values():
        cap['context_window_tokens'] = 131072
    operator = tmp_path / 'mixed.json'
    operator.write_text(json.dumps(raw))
    operator.chmod(384)
    settings = replace(Settings(), database_url=f"sqlite:///{tmp_path / 'mixed.sqlite'}", provider_config_file=operator, paid_access_enabled=True, execution_mode="live", real_model_v0=False, artifact_directory=tmp_path / 'artifacts', durability_control_directory=tmp_path / 'durability')
    monkeypatch.setattr(configuration, 'settings', settings)
    engine = create_engine(settings.database_url)
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False, info={'artifact_directory': settings.artifact_directory, 'durability_control_directory': settings.durability_control_directory})
    frozen = run_configuration(settings, 'live')
    flow = Workflow(factory, settings, frozen)
    flow.registry, flow.records = mock_registry(ProviderConfiguration.model_validate(raw))
    flow.sent = []
    for name, adapter in flow.registry.items():
        original = adapter.generate

        def generate(request, _original=original, _provider=name):
            flow.sent.append((_provider, request))
            return _original(request)
        adapter.generate = generate
    yield flow
    engine.dispose()


def remaining(flow, seconds):
    with flow.factory.begin() as session:
        r = session.get(Run, 'run_final_roles')
        r.active_seconds = 600 - seconds
        r.active_started_at = utcnow()


def receipts(flow, step):
    with flow.factory() as s:
        return (s.get(Step, step).calls, list(s.scalars(select(Attempt).where(Attempt.step_id == step))), list(s.scalars(select(BudgetOperation).where(BudgetOperation.run_id == 'run_final_roles', BudgetOperation.kind == 'model'))))


@pytest.mark.parametrize('stage', ['audit', 'proposal', 'intake', 'synthesis'])
@pytest.mark.parametrize('margin', [-0.125, 2.0])
def test_heterogeneous_stage_estimate_controls_actual_paid_send(mixed, stage, margin):
    flow = mixed
    step = flow.until(stage)
    floor = max(45, 1.2 * P50[stage])
    remaining(flow, TAIL[stage] + 25 + floor + margin)
    before = {x.id for x in receipts(flow, step)[2]}
    outcome = flow.execute(step)
    calls, attempts, ops = receipts(flow, step)
    sent = [r for _, r in flow.sent if r.step_id == step]
    if margin < 0:
        assert calls == 0 and (not attempts) and (not sent), (outcome, calls, attempts, sent)
        assert {x.id for x in ops} == before
    else:
        assert calls == len(attempts) == len(sent) == 1, (outcome, calls, len(attempts), len(sent))
        assert floor <= sent[0].timeout_seconds < floor + margin
        assert attempts[0].status == 'succeeded'
        assert 'deadline_monotonic' not in attempts[0].request_json
