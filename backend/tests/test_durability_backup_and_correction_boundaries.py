"""Durability backup and correction boundaries with native funded HTTP mocks."""

import json
from dataclasses import replace
from uuid import uuid4
import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_providers import response_for
from round_robin.app import create_app
from round_robin.api.auth import require_owner
from round_robin.configuration import Settings
from round_robin.database.models import Attempt
from round_robin.database.models import BudgetOperation
from round_robin.database.models import Owner
from round_robin.database.models import Run
from round_robin.database.models import Step
from round_robin.database.services import lock_policies
from round_robin.fixtures import sample_brief
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.http import HTTPProvider
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker.tasks import execute_step
from decimal import Decimal
import errno
from pathlib import Path
from backend.tests.test_orchestration import drain
from round_robin.dispatcher.service import reconcile_once
from round_robin.operations import durability
from round_robin.operations import recovery
from round_robin.ops import set_policy_flag


@pytest.fixture
def funded(tmp_path, monkeypatch):
    cfg = tmp_path / 'funded-native.json'
    synthetic = synthetic_configuration()
    for capability in synthetic['capabilities'].values():
        capability['context_window_tokens'] = 200000
    cfg.write_text(json.dumps(synthetic))
    settings = replace(
        Settings(),
        provider_config_file=cfg,
        paid_access_enabled=True, execution_mode="live",
        artifact_directory=tmp_path / 'paid-artifacts',
        durability_control_directory=tmp_path / 'paid-control'
    )
    import round_robin.orchestration.configuration as frozen
    monkeypatch.setattr(frozen, 'settings', settings)
    app = create_app(f"sqlite:///{tmp_path / 'paid.sqlite'}", settings=settings, initialize=True)
    f = app.state.session_factory
    with TestClient(app, base_url='http://127.0.0.1:8000') as client:
        m = client.post(
            '/api/meetings',
            json={'command_id': str(uuid4()), 'brief': sample_brief().model_dump(mode='json')}
        )
        assert m.status_code == 201, m.text
        mid = m.json()['id']
        with f.begin() as s:
            for policy in lock_policies(s, 'owner_local'):
                policy.spending_locked = False
                policy.limit_usd = '12'
                policy.metadata_json = {'daily_usd': '12', 'monthly_usd': '60'}
        pre = client.post(
            f'/api/meetings/{mid}/preflight',
            json={'command_id': str(uuid4()), 'expected_draft_revision': 1, 'mode': 'live'}
        )
        assert pre.status_code == 200 and (not pre.json()['blockers']), pre.text
        run = client.post(
            f'/api/meetings/{mid}/runs',
            json={
                'command_id': str(uuid4()),
                'expected_draft_revision': 1,
                'preflight_id': pre.json()['id']
            }
        )
        assert run.status_code == 202, run.text
        rid = run.json()['id']
        with f.begin() as s:
            advance_run(s, lock_work_run(s, rid))
        with f() as s:
            sid = s.scalar(select(Step.id).where(Step.run_id == rid))
            p = s.get(Step, sid).provider
            configuration = s.get(Run, rid).configuration
        with f.begin() as s:
            s.add(Owner(id='owner_tester_queued'))
            s.flush()
            for policy in lock_policies(s, 'owner_tester_queued'):
                policy.spending_locked = False
                policy.limit_usd = '12'
                policy.metadata_json = {'daily_usd': '12', 'monthly_usd': '60'}
        app.dependency_overrides[require_owner] = lambda : 'owner_tester_queued'
        other = client.post(
            '/api/meetings',
            json={'command_id': str(uuid4()), 'brief': sample_brief().model_dump(mode='json')}
        )
        assert other.status_code == 201, other.text
        omid = other.json()['id']
        opre = client.post(
            f'/api/meetings/{omid}/preflight',
            json={'command_id': str(uuid4()), 'expected_draft_revision': 1, 'mode': 'live'}
        )
        assert opre.status_code == 200 and (not opre.json()['blockers']), opre.text
        orun = client.post(
            f'/api/meetings/{omid}/runs',
            json={
                'command_id': str(uuid4()),
                'expected_draft_revision': 1,
                'preflight_id': opre.json()['id']
            }
        )
        assert orun.status_code == 202, orun.text
        app.state.tester_queued = orun.json()['id']
        app.dependency_overrides.pop(require_owner)
        with f.begin() as s:
            advance_run(s, lock_work_run(s, app.state.tester_queued))
        yield (app, client, f, settings, rid, sid, p, configuration)
    app.state.engine.dispose()


def deliver_native(rig, callback):
    (app, client, f, settings, rid, sid, p, cfg) = rig
    packets = []
    sent = []
    outputs = []
    progress = []

    def respond(wire):
        sent.append(str(wire.url))
        output = SimulatedProvider(p).generate(packets[-1]).output.model_dump(mode='json')
        outputs.append(output)
        callback(progress)
        return httpx.Response(
            200,
            headers={'x-request-id': 'tester-original-funded-791'},
            json=response_for(p, output)
        )

    class ObservedHTTP(HTTPProvider):

        def generate(self, request):
            packets.append(request)
            return super().generate(request)
    adapter = ObservedHTTP(
        p,
        cfg,
        api_key='synthetic-offline',
        transport=httpx.MockTransport(respond)
    )
    result = execute_step(sid, session_factory=f, adapter_registry={p: adapter})
    return (result, adapter, sent, outputs, progress)


def paid_saved(rig):
    (_, _, f, _, rid, sid, _, _) = rig
    with f() as s:
        attempt = s.scalars(select(Attempt).where(Attempt.step_id == sid)).one()
        ledger = s.get(BudgetOperation, attempt.id)
        step = s.get(Step, sid)
        return {
            'status': attempt.status,
            'cost': attempt.settled_usd,
            'certainty': attempt.usage_certainty,
            'request_id': attempt.provider_request_id,
            'response': attempt.response_json,
            'ledger': ledger.status,
            'ledger_cost': ledger.settled_usd,
            'step': step.status,
            'content': step.result_json,
            'run': s.get(Run, rid).status
        }


def test_real_backup_snapshot_failure_keeps_paid_receipt_and_both_original_meetings(funded, tmp_path, monkeypatch):
    (app, client, f, settings, rid, sid, provider, cfg) = funded
    qid = app.state.tester_queued
    with f() as s:
        originals = {x: (
            s.get(Run, x).initial_admission_expires_at,
            s.get(Run, x).configuration['expires_at'],
            s.get(Run, x).execution_fence,
            s.get(Run, x).deployment_epoch
        ) for x in [rid, qid]}
    faults = []

    def callback(progress):
        real = recovery._private_write

        def write(path, data):
            if Path(path).name == 'snapshot.json':
                faults.append(str(path))
                raise OSError(errno.EIO, 'tester snapshot write interruption')
            return real(path, data)
        with monkeypatch.context() as mp:
            mp.setattr(recovery, '_private_write', write)
            try:
                recovery.backup(
                    app.state.engine,
                    settings.artifact_directory,
                    tmp_path / 'interrupted-snapshot',
                    tmp_path / 'tester-manifest.jsonl',
                    control_directory=settings.durability_control_directory
                )
            except OSError as e:
                progress.append(('backup_errno', e.errno))
        reconcile_once(session_factory=f)
        progress.append('reconciled')
    (result, adapter, sent, outputs, progress) = deliver_native(funded, callback)
    assert progress == [('backup_errno', errno.EIO), 'reconciled'] and len(faults) == 1
    saved = paid_saved(funded)
    assert saved['status'] == saved['step'] == 'succeeded' and saved['run'] == 'running', saved
    assert saved['content']['output'] == saved['response']['output'] == outputs[0]
    assert saved['request_id'] == 'tester-original-funded-791' and saved['certainty'] == 'reported'
    assert saved['ledger'] == 'settled' and Decimal(saved['cost']) == Decimal(saved['ledger_cost']) == Decimal('0.0002')
    with f() as s:
        assert s.get(Run, qid).status == 'queued'
        attempt = s.scalars(select(Attempt).where(Attempt.step_id == sid)).one()
        identity = (
            attempt.id,
            attempt.lease_owner,
            attempt.authorized_at,
            attempt.authorization_epoch,
            attempt.recovery_generation
        )
    with pytest.raises(ValueError, match='new verified backup'):
        durability.storage_check(
            f,
            settings.artifact_directory,
            clear=True,
            control_directory=settings.durability_control_directory
        )
    assert durability.marker_pending(
        settings.artifact_directory,
        control_directory=settings.durability_control_directory
    )
    replacement = recovery.backup(
        app.state.engine,
        settings.artifact_directory,
        tmp_path / 'replacement-after-fault',
        tmp_path / 'tester-manifest.jsonl',
        control_directory=settings.durability_control_directory
    )
    assert replacement['status'] == 'backup_saved'
    assert durability.storage_check(
        f,
        settings.artifact_directory,
        clear=True,
        control_directory=settings.durability_control_directory
    )['durability_gate_cleared']
    reconcile_once(session_factory=f)
    assert paid_saved(funded) == saved
    with f() as s:
        assert s.get(Run, rid).stage == 'intake' and s.get(Run, qid).status == 'queued'
        for (x, initial) in originals.items():
            run = s.get(Run, x)
            assert (
                run.initial_admission_expires_at,
                run.configuration['expires_at'],
                run.execution_fence,
                run.deployment_epoch
            ) == initial
    execute_step(sid, session_factory=f, adapter_registry={provider: adapter})
    assert len(sent) == 1 and paid_saved(funded) == saved
    assert set_policy_flag(f, name='spending_locked', value=False)['provider_requests'] == 0
    reconcile_once(session_factory=f)
    counts = []

    class NativeFinish(HTTPProvider):

        def generate(self, request):
            counts.append(request.step_id)
            output = SimulatedProvider(self.provider).generate(request).output.model_dump(mode='json')
            adapter = HTTPProvider(
                self.provider,
                cfg,
                api_key='synthetic-offline',
                transport=httpx.MockTransport(lambda wire: httpx.Response(
                    200,
                    json=response_for(self.provider, output)
                ))
            )
            return adapter.generate(request)
    registry = {p: NativeFinish(
        p,
        cfg,
        api_key='synthetic-offline',
        transport=httpx.MockTransport(lambda _: httpx.Response(500))
    ) for p in ['openai', 'anthropic', 'google']}
    drain(f, registry=registry, ceiling=40)
    with f() as s:
        assert [s.get(Run, x).status for x in [rid, qid]] == ['completed', 'completed']
        a = s.get(Attempt, identity[0])
        assert (
            a.id,
            a.lease_owner,
            a.authorized_at,
            a.authorization_epoch,
            a.recovery_generation
        ) == identity
        assert s.get(Step, sid).result_json['output'] == outputs[0]
        assert len(s.scalars(select(Attempt).where(Attempt.step_id == sid)).all()) == 1
        assert s.get(BudgetOperation, identity[0]).settled_usd == saved['ledger_cost']
    assert sid not in counts and len(sent) == 1


def test_gate_arriving_during_correction_funding_rolls_back_barrier_but_keeps_paid_audit(funded, monkeypatch):
    import json, os
    from round_robin.database.models import Event, utcnow
    from round_robin.orchestration import controller
    from round_robin.orchestration.admission import lock_work_run
    (app, _, f, settings, rid, sid, provider, cfg) = funded
    calls = []
    gates = []
    original_checks = controller._policy_checks

    def checks(session, run, extra):
        if run.id == rid and run.stage == 'audit' and (not gates):
            control = settings.durability_control_directory
            with durability._marker_lock(control):
                path = control / 'failure_tester_correction.json'
                with path.open('x') as handle:
                    json.dump(
                        {'code': 'artifact_storage_failed', 'timestamp': utcnow().isoformat()},
                        handle
                    )
                    handle.flush()
                    os.fsync(handle.fileno())
                durability._sync_directory(control)
            gates.append(str(path))
        return original_checks(session, run, extra)
    monkeypatch.setattr(controller, '_policy_checks', checks)

    class CorrectingHTTP(HTTPProvider):

        def generate(self, request):
            with f() as s:
                iteration = s.get(Step, request.step_id).stage_iteration
            calls.append((request.step_id, request.stage, iteration, request.run_id))
            output = SimulatedProvider(self.provider).generate(request).output.model_dump(mode='json')
            if request.stage == 'audit' and iteration == 0 and (request.run_id == rid):
                output.update(
                    audit_passed=False,
                    critical_defects=['The independent tester requires the installation schedule to be corrected.']
                )
            if request.open_objections and request.stage in ['synthesis', 'audit']:
                output['objection_responses'] = [{
                    'objection_id': issue['id'],
                    'disposition': 'resolved' if request.stage == 'audit' else 'answered',
                    'response': 'The installation schedule has been checked against the supplied evidence.',
                    'reference_ids': [request.evidence[0]['id']]
                } for issue in request.open_objections]
            local = HTTPProvider(
                self.provider,
                cfg,
                api_key='synthetic-offline',
                transport=httpx.MockTransport(lambda wire: httpx.Response(
                    200,
                    headers={'x-request-id': 'tester-correction-paid'},
                    json=response_for(self.provider, output)
                ))
            )
            return local.generate(request)
    registry = {p: CorrectingHTTP(
        p,
        cfg,
        api_key='synthetic-offline',
        transport=httpx.MockTransport(lambda _: httpx.Response(500))
    ) for p in ['openai', 'anthropic', 'google']}
    for _ in range(15):
        with f() as s:
            pending = list(s.scalars(select(Step.id).where(
                Step.run_id == rid,
                Step.status == 'pending'
            )))
        for identity in pending:
            execute_step(identity, session_factory=f, adapter_registry=registry)
        if gates:
            break
        with f.begin() as s:
            controller.advance_run(s, lock_work_run(s, rid))
    assert len(gates) == 1 and durability.marker_pending(
        settings.artifact_directory,
        control_directory=settings.durability_control_directory
    )
    with f() as s:
        run = s.get(Run, rid)
        audit = s.scalars(select(Step).where(
            Step.run_id == rid,
            Step.stage == 'audit',
            Step.stage_iteration == 0
        )).one()
        assert run.status == 'running' and run.stage == 'audit' and (run.configuration.get('stage_iteration', 0) == 0)
        assert f'audit:{run.recovery_generation}:0' not in run.configuration.get('closed_barriers', [])
        assert audit.status == 'succeeded' and audit.result_json['output']['audit_passed'] is False
        first_audit_id = audit.id
        first_content = audit.result_json
        receipt = s.scalars(select(Attempt).where(Attempt.step_id == audit.id)).one()
        ledger = s.get(BudgetOperation, receipt.id)
        assert receipt.status == 'succeeded' and receipt.usage_certainty == 'reported' and (Decimal(receipt.settled_usd) == Decimal(ledger.settled_usd) == Decimal('0.0002'))
        receipt_identity = (
            receipt.id,
            receipt.provider_request_id,
            receipt.completed_at,
            receipt.settled_usd,
            receipt.response_json
        )
        events = list(s.scalars(select(Event).where(Event.run_id == rid)))
        assert not [e for e in events if e.event_type == 'stage.settled' and e.payload.get('stage') == 'audit']
        assert not [e for e in events if e.event_type == 'audit.correction_scheduled']
        hold = s.scalars(select(BudgetOperation).where(
            BudgetOperation.run_id == rid,
            BudgetOperation.kind == 'finish_hold'
        )).one()
        assert hold.metadata_json['roles_remaining'] == [] and 'correction_reserved_usd' not in hold.metadata_json
    before = list(calls)
    reconcile_once(session_factory=f)
    execute_step(first_audit_id, session_factory=f, adapter_registry=registry)
    assert calls == before
    assert durability.storage_check(
        f,
        settings.artifact_directory,
        clear=True,
        control_directory=settings.durability_control_directory
    )['durability_gate_cleared']
    assert set_policy_flag(f, name='spending_locked', value=False)['provider_requests'] == 0
    reconcile_once(session_factory=f)
    with f() as s:
        run = s.get(Run, rid)
        assert run.status == 'running' and run.stage == 'synthesis' and (run.configuration['stage_iteration'] == 1)
        events = list(s.scalars(select(Event).where(Event.run_id == rid)))
        assert len([e for e in events if e.event_type == 'audit.correction_scheduled']) == 1
        assert len([e for e in events if e.event_type == 'stage.settled' and e.payload.get('stage') == 'audit']) == 1
    drain(f, registry=registry, ceiling=40)
    with f() as s:
        assert s.get(Run, rid).status == 'completed'
        assert s.get(Step, first_audit_id).result_json == first_content
        a = s.get(Attempt, receipt_identity[0])
        assert (
            a.id,
            a.provider_request_id,
            a.completed_at,
            a.settled_usd,
            a.response_json
        ) == receipt_identity
        events = list(s.scalars(select(Event).where(Event.run_id == rid)))
        assert len([e for e in events if e.event_type == 'audit.correction_scheduled']) == 1
    assert len([c for c in calls if c[0] == first_audit_id]) == 1
    assert len([c for c in calls if c[1] == 'synthesis' and c[2] == 1 and (c[3] == rid)]) == 1
    assert len([c for c in calls if c[1] == 'audit' and c[2] == 1 and (c[3] == rid)]) == 1
