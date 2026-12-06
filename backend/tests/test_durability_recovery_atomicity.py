"""Fresh tester7 boundaries: released marker-lock cleanup, final clear sync, accumulated clock."""
from datetime import timedelta
import errno,json,os
from pathlib import Path
import pytest
from sqlalchemy import select
import round_robin.app
from backend.tests.test_orchestration import factory,seed
from round_robin.database.models import Attempt,BudgetOperation,PolicyBucket,Run,Step,utcnow
from round_robin.operations import durability
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import aware
from round_robin.orchestration.controller import advance_run
from round_robin.dispatcher.service import dispatch_once

class Clock:
 def __init__(self):self.zero=utcnow();self.seconds=0
 def __call__(self):return self.zero+timedelta(seconds=self.seconds)

def setup(factory,tmp_path,monkeypatch):
 c=Clock()
 for name in ["orchestration.admission","orchestration.budget","orchestration.controller","database.services","dispatcher.service","operations.durability","worker.tasks","orchestration.circuits","api.events"]:monkeypatch.setattr("round_robin."+name+".utcnow",c)
 try:from round_robin.orchestration import pauses
 except ImportError:pass
 else:monkeypatch.setattr(pauses,"utcnow",c)
 artifacts,control=tmp_path/"artifacts",tmp_path/"control";factory.configure(info={"artifact_directory":artifacts,"durability_control_directory":control})
 rid=seed(factory)
 with factory.begin() as s:advance_run(s,lock_work_run(s,rid))
 return c,artifacts,control,rid

def policy(factory):
 with factory() as s:
  p=s.scalar(select(PolicyBucket).where(PolicyBucket.key=="deployment"));return {"version":p.version,"spending_locked":p.spending_locked,**p.metadata_json}

def snapshot(factory,rid):
 with factory() as s:
  r=s.get(Run,rid);return {"status":r.status,"reason":r.stop_reason,"seconds":r.active_seconds,"started":str(r.active_started_at),"invalid":r.configuration.get("active_clock_invalid",False),"pause":r.configuration.get("durability_pause"),"authority":[r.version,r.execution_fence,str(r.initial_admission_expires_at),r.deployment_epoch],"attempts":len(s.scalars(select(Attempt)).all()),"steps":[[x.id,x.status,x.calls] for x in s.scalars(select(Step).where(Step.run_id==rid))]}

def save(name,data):
 if not os.environ.get("T7_OUT"):return
 out=Path(os.environ["T7_OUT"])/"snapshots";out.mkdir(exist_ok=True);(out/(name+".json")).write_text(json.dumps(data,indent=2,default=str)+"\n")

def test_real_marker_lock_close_then_local_error_cannot_reclose_completed_clear(factory,tmp_path,monkeypatch):
 clock,artifacts,control,rid=setup(factory,tmp_path,monkeypatch);original=snapshot(factory,rid);progress=[];observations=[];real_close=os.close;injected=[]
 def close(fd):
  target=control/".lock"
  is_target=target.exists() and os.fstat(fd).st_ino==target.stat().st_ino
  if is_target and not injected:
   injected.append(True);real_close(fd);progress.append("real_lock_close_completed")
   try:
    progress.append("local_post_close_error_raised")
    raise OSError(errno.EMFILE,"local post-close descriptor cleanup fault")
   except OSError:
    progress.append("local_post_close_error_caught")
    observations.append({"before_clear":policy(factory)})
    progress.append("native_clear_started_after_error")
    result=durability.storage_check(factory,artifacts,clear=True,control_directory=control)
    observations.append({"clear_result":result,"after_clear":policy(factory),"marker_pending":durability.marker_pending(artifacts,control_directory=control)})
    progress.append("native_clear_completed_before_mark_unwinds")
    progress.append("local_post_close_error_reraised")
    raise
  return real_close(fd)
 clock.seconds=13
 with monkeypatch.context() as patch:
  patch.setattr(durability.os,"close",close)
  result=durability.mark_failure(factory,"artifact_storage_failed",artifact_directory=artifacts,control_directory=control)
 progress.append("native_mark_returned");final=policy(factory);state=snapshot(factory,rid);facts={"progress":progress,"observations":observations,"final_policy":final,"run":state,"original":original,"result":result};save("lock-close",facts)
 assert progress==["real_lock_close_completed","local_post_close_error_raised","local_post_close_error_caught","native_clear_started_after_error","native_clear_completed_before_mark_unwinds","local_post_close_error_reraised","native_mark_returned"],facts
 assert observations[1]["clear_result"]["durability_gate_cleared"] and observations[1]["after_clear"]["durability_compromised"] is False and observations[1]["marker_pending"] is False,facts
 assert state["authority"]==original["authority"] and state["attempts"]==0,facts
 assert not durability.marker_pending(artifacts,control_directory=control),facts
 assert final["durability_compromised"] is False and final["dispatch_locked"] is False,facts
 assert state["seconds"]==13,facts

def test_final_control_directory_fsync_error_cannot_leave_failed_clear_open(factory,tmp_path,monkeypatch):
 clock,artifacts,control,rid=setup(factory,tmp_path,monkeypatch);clock.seconds=13
 assert durability.mark_failure(factory,"artifact_storage_failed",artifact_directory=artifacts,control_directory=control)
 progress=[];real_sync=durability._sync_directory
 def sync(path):
  if Path(path)==control and not list(control.glob("failure_*.json")):
   observed={"phase":"after_all_marker_deletions_before_sync_proof","policy":policy(factory),"marker_pending":durability.marker_pending(artifacts,control_directory=control),"published_during_proof":[]}
   dispatch_once(session_factory=factory,sender=lambda *args:observed["published_during_proof"].append(args))
   progress.append(observed)
   raise OSError(errno.EIO,"final control-directory persistence unavailable")
  return real_sync(path)
 clock.seconds=613
 with monkeypatch.context() as patch:
  patch.setattr(durability,"_sync_directory",sync)
  with pytest.raises(OSError) as exc:durability.storage_check(factory,artifacts,clear=True,control_directory=control)
 final=policy(factory);published=[]
 dispatch_once(session_factory=factory,sender=lambda *args:published.append(args))
 facts={"progress":progress,"errno":exc.value.errno,"policy":final,"marker_pending":durability.marker_pending(artifacts,control_directory=control),"published_after_failed_clear":published,"run":snapshot(factory,rid)};save("clear-final-sync",facts)
 assert len(progress)==1 and exc.value.errno==errno.EIO,facts
 assert progress[0]["marker_pending"] or progress[0]["policy"]["durability_compromised"],facts
 assert progress[0]["published_during_proof"]==[],facts
 assert facts["marker_pending"] or final["durability_compromised"],facts
 assert published==[],facts

@pytest.mark.parametrize("observed,invalid,expected",[(622,False,23),(621.999999,True,13)])
def test_second_outage_reversal_preserves_prior_accumulated_time(factory,tmp_path,monkeypatch,observed,invalid,expected):
 clock,artifacts,control,rid=setup(factory,tmp_path,monkeypatch);original=snapshot(factory,rid);clock.seconds=13
 assert durability.mark_failure(factory,"artifact_storage_failed",artifact_directory=artifacts,control_directory=control)
 clock.seconds=613;assert durability.storage_check(factory,artifacts,clear=True,control_directory=control)["durability_gate_cleared"]
 with factory.begin() as s:advance_run(s,lock_work_run(s,rid))
 recovered=snapshot(factory,rid)
 assert recovered["seconds"]==13 and recovered["status"]=="running",recovered
 clock.seconds=623;real_sync=durability._sync_directory;progress=[]
 def sync(path):
  result=real_sync(path)
  if Path(path)==control.parent and not progress:progress.append("real_parent_fsync_completed");clock.seconds=observed
  return result
 with monkeypatch.context() as patch:
  patch.setattr(durability,"_sync_directory",sync)
  assert durability.mark_failure(factory,"artifact_storage_failed",artifact_directory=artifacts,control_directory=control)
 before=snapshot(factory,rid)
 with factory.begin() as s:advance_run(s,lock_work_run(s,rid))
 after=snapshot(factory,rid);facts={"progress":progress,"observed":observed,"recovered":recovered,"before":before,"after":after};save("second-"+str(observed),facts)
 assert progress==["real_parent_fsync_completed"],facts
 assert before["seconds"]==after["seconds"]==expected and before["invalid"] is after["invalid"] is invalid,facts
 assert before["authority"]==original["authority"] and before["attempts"]==0,facts
 assert after["reason"]==("clock_regression" if invalid else None),facts
