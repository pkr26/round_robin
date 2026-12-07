"""Preserve paid proposal receipts across a native export storage failure."""

from dataclasses import replace
from decimal import Decimal
import errno
import json
import os
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.tests.test_orchestration import drain
from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_providers import response_for
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Event, Owner, PolicyBucket, Run, Step
from round_robin.database.services import lock_policies
from round_robin.dispatcher.service import reconcile_once
from round_robin.fixtures import sample_brief
from round_robin.operations import durability
from round_robin.ops import set_policy_flag
from round_robin.orchestration import configuration
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.http import HTTPProvider
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker.tasks import execute_step


def command(**fields):
    return {'command_id': str(uuid4()), **fields}


def brief(title):
    return sample_brief().model_copy(update={'title': title}).model_dump(mode='json')


def export(client, run, report, format='json'):
    payload = command(report_id=report, format=format)
    return client.post(f'/api/runs/{run}/exports', json=payload), payload


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    source = tmp_path / 'synthetic-provider.json'
    provider_data = synthetic_configuration()
    for item in provider_data['capabilities'].values():
        item['context_window_tokens'] = 131072
    source.write_text(json.dumps(provider_data))
    settings = replace(Settings(), paid_access_enabled=True, execution_mode="live", provider_config_file=source,
                       artifact_directory=tmp_path / 'artifacts', durability_control_directory=tmp_path / 'control')
    monkeypatch.setattr(configuration, 'settings', settings)
    app = create_app(f'sqlite:///{tmp_path / "test.sqlite"}', settings=settings, initialize=True)
    try:
        with TestClient(app) as client:
            yield app, client
    finally:
        app.state.engine.dispose()


def start(app, client, owner, title, *, live=False):
    app.state.identity_provider = lambda _: owner
    if live:
        with app.state.session_factory.begin() as session:
            session.add(Owner(id=owner))
            session.flush()
            for policy in lock_policies(session, owner):
                policy.spending_locked, policy.limit_usd = False, '14'
                policy.metadata_json = {'daily_usd': '14', 'monthly_usd': '80'}
    created = client.post('/api/meetings', json=command(brief=brief(title)))
    assert created.status_code == 201, created.text
    meeting_id = created.json()['id']
    quote = client.post(f'/api/meetings/{meeting_id}/preflight', json=command(expected_draft_revision=1, mode='live' if live else 'simulated'))
    assert quote.status_code == 200 and not quote.json()['blockers'], quote.text
    accepted = client.post(f'/api/meetings/{meeting_id}/runs', json=command(expected_draft_revision=1, preflight_id=quote.json()['id']))
    assert accepted.status_code == 202, accepted.text
    return accepted.json()['id']


def test_second_paid_role_survives_a_real_export_io_gate_with_independent_queued_owner(runtime, monkeypatch):
    app, client = runtime
    factory = app.state.session_factory
    settings = app.state.settings
    exporter = 'owner_counterfactual_archive'
    saved = start(app, client, exporter, 'Fictional Cobalt test archive')
    drain(factory)
    report = client.get(f'/api/runs/{saved}/report').json()
    prior, _ = export(client, saved, report['id'])
    assert prior.status_code == 200 and prior.json()['status'] == 'ready'
    other_url = prior.json()['download_url']
    downloaded = client.get(other_url).content
    paid = start(app, client, 'owner_counterfactual_paid', 'Fictional Juniper paid comparison', live=True)
    queued = start(app, client, 'owner_counterfactual_queue', 'Fictional Willow queued comparison')
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, paid))
        active = session.get(Run, paid)
        assert active.status == 'running' and session.get(Run, queued).status == 'queued'
        frozen = active.configuration
        intake = session.scalars(select(Step).where(Step.run_id == paid, Step.stage == 'intake')).one()
    sent, preserved_outputs, fault_calls = [], {}, []
    os_open = os.open

    def storage_fault(path, flags, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)) and Path(path).parent == settings.artifact_directory and Path(path).suffix == '.pending' and flags & os.O_CREAT:
            fault_calls.append('native export write')
            raise OSError(errno.EROFS, 'synthetic private volume read-only')
        return os_open(path, flags, *args, **kwargs)

    def publish_storage_gate():
        app.state.identity_provider = lambda _: exporter
        with monkeypatch.context() as patch:
            patch.setattr(os, 'open', storage_fault)
            rejected, _ = export(client, saved, report['id'], 'markdown')
        assert rejected.status_code == 200 and rejected.json()['status'] == 'failed', rejected.text
        assert client.get('/ready').status_code == 503
        assert client.get(other_url).content == downloaded
        assert client.get(f'/api/runs/{saved}/report').json() == report

    def adapter(step, publish=False):
        packets = []

        def deliver(wire):
            sent.append((step.id, wire.method))
            output = SimulatedProvider(step.provider).generate(packets[-1]).output.model_dump(mode='json')
            preserved_outputs[step.id] = output
            if publish:
                publish_storage_gate()
            response = response_for(step.provider, output)
            if step.provider == 'google':
                response['usageMetadata'] = {'promptTokenCount': 317, 'totalTokenCount': 372}
            else:
                response['usage'] = {'input_tokens': 317, 'output_tokens': 55}
            return httpx.Response(200, json=response, headers={'x-request-id': 'synthetic-r12-second-paid-role'})

        class ProposalFixture(HTTPProvider):
            def generate(self, request):
                packets.append(request)
                return super().generate(request)

        return {step.provider: ProposalFixture(step.provider, frozen, api_key='offline-synthetic', transport=httpx.MockTransport(deliver))}

    assert execute_step(intake.id, session_factory=factory, adapter_registry=adapter(intake))['status'] == 'persisted'
    with factory() as session:
        proposals = list(session.scalars(select(Step).where(Step.run_id == paid, Step.stage == 'proposal').order_by(Step.provider)))
        assert len(proposals) == 3
    selected, other = proposals[:2]
    registry = adapter(selected, publish=True)
    outcome = execute_step(selected.id, session_factory=factory, adapter_registry=registry)
    assert fault_calls == ['native export write'] and sent == [(intake.id, 'POST'), (selected.id, 'POST')]
    assert outcome['status'] == 'persisted', outcome
    assert execute_step(selected.id, session_factory=factory, adapter_registry=registry)['status'] == 'settled'
    execute_step(other.id, session_factory=factory, adapter_registry=adapter(other))
    reconcile_once(session_factory=factory)
    with factory() as session:
        assert [(session.get(Run, identity).status, session.get(Run, identity).stop_reason) for identity in (paid, queued)] == [('running', None), ('queued', None)]
        for wanted in (intake, selected):
            step = session.get(Step, wanted.id)
            attempt = session.scalars(select(Attempt).where(Attempt.step_id == step.id)).one()
            ledger = session.get(BudgetOperation, attempt.id)
            assert step.calls == 1 and step.status == attempt.status == 'succeeded'
            assert attempt.response_json['output'] == step.result_json['output'] == preserved_outputs[step.id]
            assert ledger.status == 'settled' and Decimal(ledger.settled_usd) > 0
        committed = list(session.scalars(select(Event).where(Event.run_id == paid, Event.event_type == 'content.committed')))
        assert len(committed) == 2 and {row.payload['step_id'] for row in committed} == {intake.id, selected.id}
    assert sent == [(intake.id, 'POST'), (selected.id, 'POST')]
    cleared = durability.storage_check(factory, settings.artifact_directory, clear=True, control_directory=settings.durability_control_directory)
    assert cleared['durability_gate_cleared'] and not cleared['spending_unlocked']
    with factory() as session:
        deployment = session.scalars(select(PolicyBucket).where(PolicyBucket.key == 'deployment')).one()
        assert deployment.spending_locked
    assert set_policy_flag(factory, name='spending_locked', value=False)['provider_requests'] == 0
    recovered = execute_step(other.id, session_factory=factory, adapter_registry=adapter(other))
    assert recovered['status'] == 'persisted', recovered
    assert sent == [(intake.id, 'POST'), (selected.id, 'POST'), (other.id, 'POST')]
