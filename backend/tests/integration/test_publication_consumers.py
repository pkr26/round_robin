"""Competing PostgreSQL progress consumers preserve one paid receipt."""

from concurrent.futures import ThreadPoolExecutor
import threading

import pytest
from sqlalchemy import select

from backend.tests.integration.test_postgres_api import postgres_app
from backend.tests.test_audit_backlog_initial import _pending_audit
from backend.tests.test_orchestration import seed
from round_robin.database.models import Attempt, BudgetOperation, Event, ReportVersion, Run, Step
from round_robin.dispatcher import service
from round_robin.fixtures import sample_brief
from round_robin.orchestration import controller
from round_robin.worker import tasks


@pytest.mark.parametrize('reject_publication',[True,False])
def test_competing_postgres_progress_consumers_preserve_one_receipt_and_publication(postgres_app,monkeypatch,reject_publication):
    factory=postgres_app.state.session_factory
    run_id=seed(factory,suffix='pg_parallel',brief=sample_brief(horizon=47))
    audit_id=_pending_audit(factory,run_id)
    with monkeypatch.context() as paused:
        paused.setattr(tasks,'_progress_committed_run',lambda *a,**kw:None)
        assert tasks.execute_step(audit_id,session_factory=factory)['status']=='persisted'
    monkeypatch.setattr(tasks,'SessionLocal',factory)
    # Materialize Celery's lazy task proxies before sharing task bodies across
    # threads; this test targets database concurrency, not proxy initialization.
    finalize=tasks.finalize_task.run
    advance=tasks.advance_task.run
    with factory() as session:
        run=session.get(Run,run_id)
        payload={'run_id':run_id,'execution_fence':run.execution_fence,'recovery_generation':run.recovery_generation}
        attempt=session.scalars(select(Attempt).where(Attempt.step_id==audit_id)).one()
        receipt=(attempt.id,attempt.response_json,attempt.completed_at)
    original=controller.build_report
    builds=[]
    def publication(run,*a,**kw):
        builds.append(run.id)
        if reject_publication:
            raise ZeroDivisionError('independent concurrent publication rejection')
        return original(run,*a,**kw)
    monkeypatch.setattr(controller,'build_report',publication)
    barrier=threading.Barrier(4)
    def consume(index):
        barrier.wait(timeout=10)
        if index%3==0:return finalize(dict(payload))
        if index%3==1:return advance(run_id)
        return service.reconcile_once(session_factory=factory)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results=list(pool.map(consume,range(8)))
    assert len(results)==8 and builds==[run_id]
    with factory() as session:
        run=session.get(Run,run_id)
        attempt=session.get(Attempt,receipt[0])
        assert (attempt.id,attempt.response_json,attempt.completed_at)==receipt
        assert attempt.status=='succeeded' and session.get(BudgetOperation,attempt.id).status=='settled'
        assert session.get(Step,audit_id).status=='succeeded'
        reports=list(session.scalars(select(ReportVersion).where(ReportVersion.run_id==run_id)))
        events=list(session.scalars(select(Event).where(Event.run_id==run_id).order_by(Event.sequence)))
        assert [e.sequence for e in events]==list(range(1,run.event_sequence+1))
        if reject_publication:
            assert (run.status,run.stop_reason,run.report_version)==('failed','report_publication_blocked',0)
            assert reports==[]
            assert sum(e.event_type=='run.report_publication_blocked' for e in events)==1
        else:
            assert len(reports)==1 and run.report_version==1
            assert sum(e.event_type=='report.published' for e in events)==1
    assert tasks.execute_step(audit_id,session_factory=factory)['status']=='settled'
