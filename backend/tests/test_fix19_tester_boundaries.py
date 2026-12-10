"""Independent Fix19 boundaries and failure orderings; synthetic and offline."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import errno
import hashlib
from uuid import uuid4
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select, func
from backend.tests.test_api import command, create, start
from backend.tests.test_orchestration import drain
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Command, Event, ReportVersion, Run, utcnow
from round_robin.operations import recovery
from round_robin.operations.maintenance import maintenance

@pytest.fixture
def app(tmp_path):
    cfg = replace(Settings(), artifact_directory=tmp_path / 'files', durability_control_directory=tmp_path / 'control')
    application = create_app(f"sqlite:///{tmp_path / 'db.sqlite'}", settings=cfg, initialize=True)
    yield application
    application.state.engine.dispose()

def test_utf8_stream_cap_inclusive_at_multichunk_surrogate_boundary(monkeypatch):
    fragments = ['A' * 16383 + '🧭' + '\ud800', 'é' * 20000]
    expected = ''.join(fragments).encode('utf-8', errors='backslashreplace')
    state = {'last_verified_backup': None}
    monkeypatch.setattr(recovery, 'MAX_SNAPSHOT_BYTES', len(expected))
    assert b''.join(recovery._bounded_snapshot(iter(fragments), state)) == expected
    assert state['snapshot_bytes'] == len(expected)
    assert state['sha256'] == hashlib.sha256(expected).hexdigest()
    monkeypatch.setattr(recovery, 'MAX_SNAPSHOT_BYTES', len(expected) - 1)
    failed = {'last_verified_backup': {'sha256': 'a' * 64, 'at': 'historical'}}
    with pytest.raises(recovery.BackupTooLarge) as caught:
        b''.join(recovery._bounded_snapshot(iter(fragments), failed))
    assert caught.value.observed_bytes == len(expected)
    assert caught.value.last_verified_backup == failed['last_verified_backup']
    assert 'sha256' not in failed and 'snapshot_bytes' not in failed

def test_capacity_cleanup_io_failure_closes_gate_instead_of_becoming_an_alert(app, tmp_path, monkeypatch):
    with TestClient(app) as client:
        create(client)
        monkeypatch.setattr(recovery, 'MAX_SNAPSHOT_BYTES', 1)
        original = recovery.shutil.rmtree
        failures = []

        def cleanup(path, *args, **kwargs):
            if not failures:
                failures.append(str(path))
                raise OSError(errno.EACCES, 'independent synthetic cleanup denied')
            return original(path, *args, **kwargs)
        monkeypatch.setattr(recovery.shutil, 'rmtree', cleanup)
        with pytest.raises(OSError, match='cleanup denied'):
            recovery.backup(
                app.state.engine, app.state.settings.artifact_directory,
                tmp_path / 'backup', tmp_path / 'manifest.jsonl',
                control_directory=app.state.settings.durability_control_directory,
            )
        assert len(failures) == 1
        assert client.get('/ready').status_code == 503
        assert not (tmp_path / 'backup').exists() and (not list(tmp_path.glob('.backup_pending_*')))

def _snapshot(app, run_id):
    with app.state.session_factory() as s:
        run = s.get(Run, run_id)
        return (
            run.version, run.event_sequence, run.report_version,
            deepcopy(run.configuration),
            s.scalar(select(func.count()).select_from(Event).where(Event.run_id == run_id)),
            s.scalar(select(func.count()).select_from(ReportVersion).where(ReportVersion.run_id == run_id)),
            s.scalar(select(func.count()).select_from(Command).where(Command.command_type == 'attest_inputs')),
        )

def test_receipt_sealing_failure_rolls_back_then_cross_target_reverse_replay_is_exact(app, monkeypatch):
    from round_robin.api import assessments
    from round_robin.database.command_receipts import ReceiptUnavailable
    with TestClient(app) as c:
        meeting = create(c)
        started = start(c, meeting)
        assert started.status_code == 202
        run_id = started.json()['id']
        drain(app.state.session_factory)
        path = f'/api/runs/{run_id}/assessments'
        view = c.get(path).json()
        targets = [x for x in view['targets'] if x['target_type'] == 'requirement']
        assert len(targets) >= 2
        bodies = []
        pages = []
        for i, target in enumerate([targets[1], targets[0], targets[1]]):
            body = command(
                expected_run_version=c.get(path).json()['run_version'],
                result=['pass', 'fail', 'unknown'][i],
                attestation=f'Independent target {i}: é🧭',
                **{k: target[k] for k in [
                    'target_type', 'option_id', 'requirement_id', 'target_hash', 'reference_ids',
                ]},
            )
            if i == 1:
                before = _snapshot(app, run_id)
                with monkeypatch.context() as patch:

                    def reject(*args, **kwargs):
                        raise ReceiptUnavailable('independent synthetic seal refusal')
                    patch.setattr(assessments, 'assessment_receipt', reject)
                    response = c.post(path, json=body)
                assert response.status_code == 503, response.text
                assert response.json()['error']['command_outcome'] == 'not_committed'
                assert _snapshot(app, run_id) == before
                assert c.get('/api/commands/' + body['command_id']).status_code == 404
            response = c.post(path, json=body)
            assert response.status_code == 201, response.text
            bodies.append(body)
            pages.append(response.json())
        committed = _snapshot(app, run_id)
        for i in [2, 0, 1, 0, 2]:
            replay = c.post(path, json=bodies[i])
            assert replay.status_code == 201
            assert replay.json() == pages[i]
            assert c.get('/api/commands/' + bodies[i]['command_id']).json()['result'] == pages[i]
        assert _snapshot(app, run_id) == committed
        with app.state.session_factory.begin() as s:
            rows = [s.scalar(select(Command).where(Command.command_id == b['command_id'])) for b in bodies]
            saved = [deepcopy(r.result) for r in rows]
            rows[0].result = saved[2]
        denied = c.post(path, json=bodies[0])
        assert denied.status_code == 409
        assert denied.json()['error']['code'] == 'committed_receipt_unavailable'
        assert c.get('/api/commands/' + bodies[0]['command_id']).json()['result']['receipt_unavailable'] is True
        assert c.post('/api/commands/' + bodies[0]['command_id'] + '/abandon').json()['status'] == 'committed'
        assert _snapshot(app, run_id) == committed
        assert c.post(path, json=bodies[2]).json() == pages[2]

def test_retention_strict_cutoff_and_cursor_wrap_across_owners(app, tmp_path):
    now = utcnow()
    cutoff = now - timedelta(days=30)
    identities = []
    with app.state.session_factory.begin() as s:
        for owner, count in [('owner_a', 101), ('owner_z', 4)]:
            for i in range(count):
                identity = (owner, str(uuid4()))
                identities.append(identity)
                s.add(Command(
                    owner_id=owner, command_id=identity[1], command_type='synthetic_saved_action',
                    body_hash='f' * 64, result={'payload': owner + str(i)},
                    created_at=cutoff - timedelta(microseconds=1),
                ))
        edge = ('owner_edge', str(uuid4()))
        s.add(Command(
            owner_id=edge[0], command_id=edge[1], command_type='synthetic_saved_action',
            body_hash='e' * 64, result={'edge': 'retained'}, created_at=cutoff,
        ))
    counts = [maintenance(app.state.session_factory, app.state.settings.artifact_directory, now=now)['compacted_commands'] for _ in range(3)]
    assert counts == [100, 5, 0]
    with app.state.session_factory() as s:
        assert all((s.get(Command, k).result.get('receipt_expired') is True for k in identities))
        assert s.get(Command, edge).result == {'edge': 'retained'}
    assert maintenance(app.state.session_factory, app.state.settings.artifact_directory, now=now + timedelta(microseconds=1))['compacted_commands'] == 1
