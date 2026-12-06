"""A lost publication commit acknowledgment cannot replay a paid receipt."""

import pytest
from sqlalchemy import select

from backend.tests.test_audit_backlog_initial import _pending_audit
from backend.tests.test_orchestration import factory, seed
from round_robin.database.models import Attempt, BudgetOperation, Event, ReportVersion, Run
from round_robin.dispatcher import service
from round_robin.fixtures import sample_brief
from round_robin.orchestration import controller
from round_robin.worker import tasks


PRIVATE = "independent nested exception private content 4189"


@pytest.mark.parametrize('consumer', ['eager', 'delivered_finalize'])
def test_publication_commit_ack_loss_preserves_exact_report_and_receipt(factory, monkeypatch, consumer):
    from sqlalchemy import event
    from sqlalchemy.exc import OperationalError
    run_id=seed(factory,suffix='publication_ack_'+consumer,brief=sample_brief(horizon=17))
    audit_id=_pending_audit(factory,run_id)
    monkeypatch.setattr(tasks,'SessionLocal',factory)
    if consumer=='delivered_finalize':
        with monkeypatch.context() as paused:
            paused.setattr(tasks,'_progress_committed_run',lambda *a,**kw:None)
            assert tasks.execute_step(audit_id,session_factory=factory)['status']=='persisted'
    original=controller.build_report
    built=[]; lost=[]
    def mark_publication(run,*args,**kwargs):
        result=original(run,*args,**kwargs)
        built.append(result['id'])
        return result
    def after_physical_commit(session):
        if built and not session.in_nested_transaction() and not lost:
            lost.append(True)
            raise OperationalError('independent publication acknowledgment lost',{},Exception(PRIVATE))
    monkeypatch.setattr(controller,'build_report',mark_publication)
    event.listen(factory.class_,'after_commit',after_physical_commit)
    try:
        if consumer=='eager':
            result=tasks.execute_step(audit_id,session_factory=factory)
            assert result['status']=='persisted'
        else:
            with factory() as session:
                run=session.get(Run,run_id)
                payload={'run_id':run_id,'execution_fence':run.execution_fence,'recovery_generation':run.recovery_generation}
            assert tasks.finalize_task(payload)['status']=='database_outcome_unconfirmed'
    finally:
        event.remove(factory.class_,'after_commit',after_physical_commit)
    assert lost==[True] and len(built)==1
    with factory() as session:
        report=session.scalars(select(ReportVersion).where(ReportVersion.run_id==run_id)).one()
        before=(report.id,report.content,report.event_cutoff)
        attempt=session.scalars(select(Attempt).where(Attempt.step_id==audit_id)).one()
        assert attempt.status=='succeeded' and attempt.completed_at and session.get(BudgetOperation,attempt.id).status=='settled'
    for _ in range(3):
        tasks.advance_task(run_id)
        tasks.finalize_task(run_id)
        service.reconcile_once(session_factory=factory)
    assert tasks.execute_step(audit_id,session_factory=factory)['status']=='settled'
    with factory() as session:
        report=session.scalars(select(ReportVersion).where(ReportVersion.run_id==run_id)).one()
        assert (report.id,report.content,report.event_cutoff)==before
        assert session.get(Run,run_id).report_version==1
        assert len(list(session.scalars(select(Event.id).where(Event.run_id==run_id,Event.event_type=='report.published'))))==1
    assert len(built)==1
