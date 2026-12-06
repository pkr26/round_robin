"""Independent tester: recovery faults and interleaved image/text receipts.

Only native synthetic fixtures, FakeImageAdapter, SimulatedProvider; no paid I/O.
Callbacks record progress; required results are asserted outside adapter handling.
"""

import errno
import os
from pathlib import Path
from datetime import timedelta
import threading
import pytest
from sqlalchemy import select
from backend.tests.test_artifacts_api import artifacts
from backend.tests.test_orchestration import factory, seed, drain
from backend.tests.test_image_worker import image_factory, seed_image, FakeImageAdapter
from backend.tests.test_image_provider import image_configuration
from round_robin.database.models import (
    Run,
    Step,
    Attempt,
    BudgetOperation,
    PolicyBucket,
    utcnow,
)
from round_robin.database.visual_models import DesignVersion
from round_robin.operations import durability
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.orchestration.budget import remaining_active
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker.tasks import execute_step
from round_robin.worker.image_tasks import execute_image_operation


@pytest.fixture
def controlled(factory, tmp_path, monkeypatch):
    initial = utcnow()
    ticks = [0]
    now = lambda: initial + timedelta(seconds=ticks[0])
    for name in (
        'orchestration.admission',
        'orchestration.budget',
        'orchestration.controller',
        'database.services',
        'dispatcher.service',
        'operations.durability',
        'worker.tasks',
        'orchestration.circuits',
        'api.events',
    ):
        monkeypatch.setattr('round_robin.' + name + '.utcnow', now)
    try:
        import round_robin.orchestration.pauses as pauses
    except ImportError:
        pass
    else:
        monkeypatch.setattr(pauses, 'utcnow', now)
    artifacts, control = (tmp_path / 'artifacts', tmp_path / 'control')
    factory.configure(info={'artifact_directory': artifacts, 'durability_control_directory': control})
    run_id = seed(factory, suffix='independent_recovery')
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
    return (factory, artifacts, control, run_id, ticks)


def record(env):
    factory, artifacts, control, _, _ = env
    assert durability.mark_failure(
        factory,
        'artifact_storage_failed',
        artifact_directory=artifacts,
        control_directory=control,
    )


def clear(env):
    factory, artifacts, control, _, _ = env
    return durability.storage_check(factory, artifacts, clear=True, control_directory=control)


def test_failed_recovery_probe_does_not_lose_cutoff_or_open_gate(controlled, monkeypatch):
    fac, artifacts, control, run_id, ticks = controlled
    ticks[0] = 13
    record(controlled)
    original_open, original_sync = (os.open, os.fsync)
    probe_fds = set()
    hits = []

    def opening(path, flags, *args, **kwargs):
        fd = original_open(path, flags, *args, **kwargs)
        if Path(path).name.startswith('.durability_probe_'):
            probe_fds.add(fd)
        return fd

    def syncing(fd):
        if fd in probe_fds:
            hits.append(fd)
            raise OSError(errno.EIO, 'independent recovery-proof fault')
        return original_sync(fd)

    ticks[0] = 91
    with monkeypatch.context() as patch:
        patch.setattr(os, 'open', opening)
        patch.setattr(os, 'fsync', syncing)
        with pytest.raises(OSError):
            clear(controlled)
    assert hits and durability.marker_pending(artifacts, control_directory=control)
    with fac() as session:
        run = session.get(Run, run_id)
        policy = session.scalar(
            select(PolicyBucket).where(PolicyBucket.key == 'deployment')
        )
        assert (
            policy.metadata_json['durability_compromised']
            and policy.metadata_json['dispatch_locked']
        )
        assert (
            run.status == 'running'
            and run.active_started_at is None
            and (run.active_seconds == 13)
        )
        assert session.scalar(select(Attempt)) is None
    ticks[0] = 704
    assert clear(controlled)['durability_gate_cleared']
    with fac.begin() as session:
        run = lock_work_run(session, run_id)
        advance_run(session, run)
        assert remaining_active(run) == 587
    drain(fac)
    with fac() as session:
        assert session.get(Run, run_id).status == 'completed'


def test_partial_clear_marker_unlink_fault_and_new_failure_keep_earliest_anchor(
    controlled, monkeypatch,
):
    fac, artifacts, control, run_id, ticks = controlled
    ticks[0] = 17
    record(controlled)
    original = Path.unlink
    hits = []

    def unlink(path, *args, **kwargs):
        if path.parent == control and path.name.startswith('failure_'):
            hits.append(path.name)
            raise OSError(errno.EACCES, 'independent marker cleanup fault')
        return original(path, *args, **kwargs)

    ticks[0] = 89
    with monkeypatch.context() as patch:
        patch.setattr(Path, 'unlink', unlink)
        with pytest.raises(OSError):
            clear(controlled)
    assert hits and durability.marker_pending(artifacts, control_directory=control)
    with fac.begin() as session:
        run = lock_work_run(session, run_id)
        advance_run(session, run)
        assert (
            run.status == 'running'
            and run.active_seconds == 17
            and (run.active_started_at is None)
        )
        assert session.scalar(
            select(PolicyBucket).where(PolicyBucket.key == 'deployment')
        ).metadata_json['durability_compromised']
    ticks[0] = 703
    record(controlled)
    ticks[0] = 804
    clear(controlled)
    with fac.begin() as session:
        run = lock_work_run(session, run_id)
        advance_run(session, run)
        assert run.status == 'running' and remaining_active(run) == 583
    drain(fac)
    with fac() as session:
        assert session.get(Run, run_id).status == 'completed'


def test_post_publish_descriptor_exhaustion_cleans_only_new_export(artifacts, monkeypatch):
    from uuid import uuid4

    app, client, _, run_id, report = artifacts

    def export():
        return client.post(
            f'/api/runs/{run_id}/exports',
            json={
                'command_id': str(uuid4()),
                'report_id': report['id'],
                'format': 'json',
            },
        )

    prior = export().json()
    assert prior['status'] == 'ready'
    directory = app.state.settings.artifact_directory.resolve()
    real_open, real_replace = (os.open, os.replace)
    published = []
    hits = []

    def replace(source, target, *a, **kw):
        result = real_replace(source, target, *a, **kw)
        if Path(target).parent == directory and Path(target).name.startswith('export_'):
            published.append(str(target))
        return result

    def opening(path, flags, *a, **kw):
        if Path(path) == directory and published and (not hits):
            hits.append(str(path))
            raise OSError(errno.EMFILE, 'independent descriptor exhaustion after rename')
        return real_open(path, flags, *a, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'replace', replace)
        patch.setattr(os, 'open', opening)
        response = export()
    assert (
        published
        and hits
        and (response.status_code == 200)
        and (response.json()['status'] == 'failed')
    )
    assert response.json()['download_url'] is None
    assert client.get('/ready').status_code == 200
    assert client.get(prior['download_url']).json() == report
    assert (
        len(list(directory.glob('export_*.bin'))) == 1
        and (not list(directory.glob('*.pending')))
    )


def test_image_storage_fault_while_text_call_is_inflight_keeps_text_output_once(
    image_factory, image_configuration, tmp_path, monkeypatch,
):
    fac = image_factory
    artifacts = tmp_path / 'artifacts'
    control = tmp_path / 'control'
    fac.configure(info={'artifact_directory': artifacts, 'durability_control_directory': control})
    _, op_id = seed_image(fac, image_configuration)
    image_started = threading.Event()
    release_image = threading.Event()
    image_finished = threading.Event()
    progress = []
    errors = []
    results = []

    def image_callback(packet, authorization):
        progress.append('image_authorized')
        image_started.set()
        progress.append(('image_release', release_image.wait(20)))

    image_adapter = FakeImageAdapter('openai', image_configuration, fac, callback=image_callback)
    real_open = os.open
    write_faults = []

    def opening(path, flags, *a, **kw):
        if Path(path).suffix == '.png' and flags & os.O_CREAT:
            write_faults.append(str(path))
            raise OSError(errno.ENOSPC, 'independent image bytes fault')
        return real_open(path, flags, *a, **kw)

    def image_work():
        try:
            results.append(
                execute_image_operation(
                    op_id,
                    session_factory=fac,
                    provider_registry={'openai': image_adapter},
                    artifact_directory=artifacts,
                )
            )
        except BaseException as error:
            errors.append(repr(error))
        finally:
            image_finished.set()

    with monkeypatch.context() as patch:
        patch.setattr(os, 'open', opening)
        thread = threading.Thread(target=image_work)
        thread.start()
        try:
            assert image_started.wait(20)
            run_id = seed(fac, suffix='text_alongside_image')
            with fac.begin() as session:
                advance_run(session, lock_work_run(session, run_id))
                step_id = session.scalar(select(Step.id).where(Step.run_id == run_id))
            assert step_id is not None

            class Text(SimulatedProvider):
                def generate(self, request):
                    progress.append('text_authorized')
                    value = super().generate(request)
                    release_image.set()
                    progress.append(('image_finished', image_finished.wait(20)))
                    return value

            text = Text('openai')
            text_result = execute_step(step_id, session_factory=fac, adapter_registry={'openai': text})
        finally:
            release_image.set()
            thread.join(25)
    assert not thread.is_alive() and (not errors)
    assert progress == [
        'image_authorized',
        'text_authorized',
        ('image_release', True),
        ('image_finished', True),
    ] or progress == [
        'image_authorized',
        'text_authorized',
        ('image_finished', True),
        ('image_release', True),
    ]
    assert results and write_faults and (image_adapter.calls == 1) and (text.calls == 1)
    with fac() as session:
        run = session.get(Run, run_id)
        step = session.get(Step, step_id)
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
        assert (
            run.status == 'running'
            and run.stage == 'intake'
            and (step.status == 'succeeded')
            and step.result_json
        )
        assert (
            attempt.response_json.get('content_discarded') is not True
            and attempt.status == 'succeeded'
        )
        assert session.scalar(select(DesignVersion)) is None
        assert session.get(BudgetOperation, op_id).status == 'unknown'
    execute_step(step_id, session_factory=fac, adapter_registry={'openai': text})
    assert text.calls == 1
    durability.storage_check(fac, artifacts, clear=True, control_directory=control)
    drain(fac)
    with fac() as session:
        assert session.get(Run, run_id).status == 'completed'
