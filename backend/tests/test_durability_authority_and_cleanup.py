"""Native durability gates preserve authority and complete cleanup."""

from datetime import timedelta
from decimal import Decimal
import errno
import json
import os

import pytest
from sqlalchemy import select

import round_robin.app
from backend.tests.test_api import application, client, command, create, start
from backend.tests.test_durability_gate_recovery_behavior import native_gate
from backend.tests.test_orchestration import factory
from round_robin.database.models import Attempt, ReportVersion, Run, Step, utcnow
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run, finalize_cancelled_safely


@pytest.mark.parametrize('gate_first',[True,False])
@pytest.mark.parametrize('changed',[True])
def test_atomic_readable_operator_replacement_with_complete_callback_progress(native_gate,monkeypatch,gate_first,changed):
    path=native_gate.settings.provider_config_file
    before=json.loads(path.read_text())
    replacement=json.loads(path.read_text())
    if changed:replacement['models'][native_gate.provider]+='-changed-atomically'
    progress=[]
    with native_gate.factory() as session:
        original_hash=session.get(Run,native_gate.running).configuration['operator_configuration_hash']
    def during(_request):
        progress.append('entered')
        if gate_first:native_gate.install_gate(monkeypatch,'marker')
        pending=path.with_suffix('.replacement')
        pending.write_text(json.dumps(replacement));pending.replace(path)
        progress.append('replaced')
        if not gate_first:native_gate.install_gate(monkeypatch,'marker')
        with native_gate.factory() as session:
            run=session.get(Run,native_gate.running);step=session.get(Step,native_gate.step_id)
            attempt=session.scalars(select(Attempt).where(Attempt.step_id==step.id)).one()
            progress.append({'run_hash':run.configuration['operator_configuration_hash'],'attempt_hash':attempt.configuration.get('operator_configuration_hash'),'lease_present':step.lease_expires_at is not None})
        progress.append('returned')
    adapter=native_gate.adapter(during)
    native_gate.deliver(adapter)
    # All callback progress/authority observations are asserted outside callback.
    assert progress[:2]==['entered','replaced'] and progress[-1]=='returned',progress
    assert len(native_gate.sent)==1
    receipt=native_gate.receipt()
    assert receipt['ledger_status']=='settled' and receipt['certainty']=='reported'
    assert Decimal(receipt['cost'])==Decimal(receipt['ledger_cost'])==Decimal('0.0002')
    if changed:
        assert receipt['step_result'] is None
        assert receipt['response'] is None or receipt['response'].get('content_discarded') is True
    else:
        assert receipt['step_status']=='succeeded'
        assert receipt['response']['output']==receipt['step_result']['output']==native_gate.outputs[0]
        native_gate.assert_original_runs_paused()
    native_gate.deliver(adapter)
    assert len(native_gate.sent)==1 and native_gate.receipt()==receipt
    assert json.loads(path.read_text())==replacement
    # Strict binding check follows all cost/content/no-resend observations, so
    # accepted missing binding cannot abort the synthetic provider callback.
    assert progress[2]=={'run_hash':original_hash,'attempt_hash':original_hash,'lease_present':True},progress


@pytest.mark.parametrize('protected',[True,False])
def test_three_real_guards_release_after_first_local_and_second_native_write_fault(factory,tmp_path,monkeypatch,protected):
    from round_robin.operations.artifact_lifecycle import hold_artifact_lifecycle, _local
    from round_robin.reports.storage import ArtifactStore
    directories=[tmp_path/('guard-'+str(i)) for i in range(3)]
    observed=[];fds=set();real_open,real_sync=os.open,os.fsync
    def opening(path,flags,*args,**kwargs):
        fd=real_open(path,flags,*args,**kwargs)
        if str(path).endswith('.pending'):fds.add(fd)
        return fd
    def syncing(fd):
        if fd in fds:
            fds.remove(fd);observed.append('protected_fsync_entered');raise OSError(errno.EIO,'TESTER_PRIVATE_SENTINEL')
        return real_sync(fd)
    class Guard:
        def __init__(self,underlying,index):self.underlying,self.index=underlying,index
        def __exit__(self,*args):
            self.underlying.__exit__(*args)
            observed.append('released_'+str(self.index))
            if self.index==2:raise OSError(errno.EMFILE,'TESTER_LOCAL_SENTINEL')
            if self.index==1 and protected:ArtifactStore(directories[1]).put(b'private immutable tester bytes')
    caught=None
    with monkeypatch.context() as patch:
        patch.setattr(os,'open',opening);patch.setattr(os,'fsync',syncing)
        try:
            with factory.begin() as session:
                for directory in directories:hold_artifact_lifecycle(session,directory)
                guards=session.info['artifact_lifecycle_guards']
                for index,directory in enumerate(directories):guards[str(directory.resolve())]=Guard(guards[str(directory.resolve())],index)
        except OSError as error:caught=error
    pre_cleanup_held=[str(d.resolve()) for d in directories if str(d.resolve()) in getattr(_local,'held',{})]
    # Accepted may abort its cleanup loop. Close only our still-held native guards
    # after preserving that observation, so a deliberate before failure leaks no fd.
    for index,directory in enumerate(directories):
        if str(directory.resolve()) in getattr(_local,'held',{}):
            guards[str(directory.resolve())].underlying.__exit__(None,None,None)
    # Assert actual releases outside the event owner; no synthetic guard fulfills the mutation path.
    assert [x for x in observed if x.startswith('released_')]==['released_2','released_1','released_0'],observed
    assert pre_cleanup_held==[],pre_cleanup_held
    assert caught is not None
    if protected:
        assert observed.count('protected_fsync_entered')==1
        assert type(caught).__name__=='DurableStorageFailure' and caught.errno==errno.EIO
        assert 'TESTER_PRIVATE_SENTINEL' not in str(caught)
    else:
        assert observed==['released_2','released_1','released_0']
        assert type(caught) is OSError and caught.errno==errno.EMFILE
    # A later unclassified read must remain a plain local error in a new transaction.
    unrelated=None
    try:
        with factory.begin():raise OSError(errno.EIO,'TESTER_READ_SENTINEL')
    except OSError as error:unrelated=error
    assert type(unrelated) is OSError and unrelated.errno==errno.EIO


@pytest.mark.parametrize('drift',[-1,-1.000001])
def test_native_committed_stop_preserves_exact_saved_pause_clock_tolerance(application,client,monkeypatch,drift):
    accepted=start(client,create(client)).json();identity=accepted['id'];factory=application.state.session_factory
    with factory.begin() as session:
        run=lock_work_run(session,identity);advance_run(session,run)
        initial_version,initial_fence=run.version,run.execution_fence
    response=client.post(f'/api/runs/{identity}/cancel',json=command(expected_run_version=initial_version))
    assert response.status_code==200 and response.json()['status']=='cancel_requested',response.text
    with factory.begin() as session:
        run=session.get(Run,identity)
        assert (run.version,run.execution_fence)==(initial_version+1,initial_fence+1)
        stopped_version,stopped_fence=run.version,run.execution_fence
        epoch,generation=run.deployment_epoch,run.recovery_generation
        anchor=utcnow()+timedelta(seconds=30)
        run.active_seconds=7;run.active_started_at=anchor-timedelta(seconds=13)
        run.configuration={**run.configuration,'durability_pause':{'started_at':anchor.isoformat()}}
    now=anchor+timedelta(seconds=drift)
    monkeypatch.setattr('round_robin.orchestration.controller.utcnow',lambda:now)
    with factory.begin() as session:finalize_cancelled_safely(session,lock_work_run(session,identity))
    with factory() as session:
        run=session.get(Run,identity)
        # Stop owns fencing; regular finalization adds one version and retains that fence.
        assert (run.status,run.stop_reason,run.version,run.execution_fence)==('cancelled','user_cancellation',stopped_version+1,stopped_fence)
        assert (run.deployment_epoch,run.recovery_generation)==(epoch,generation)
        assert run.active_started_at is None
        if drift < -1:
            assert run.configuration.get('active_clock_invalid') is True
            assert run.active_seconds==7
        else:
            assert not run.configuration.get('active_clock_invalid')
            assert run.active_seconds==pytest.approx(20+drift,abs=.0000001)
        assert session.scalar(select(Attempt).where(Attempt.run_id==identity)) is None
        assert len(session.scalars(select(ReportVersion).where(ReportVersion.run_id==identity)).all())==1
