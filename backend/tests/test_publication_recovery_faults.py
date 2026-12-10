"""Publication recovery retains paid receipts and safely redacts corrupt evidence."""

from copy import deepcopy
from dataclasses import replace
import json

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from backend.tests.test_orchestration import factory, seed
from round_robin.database.models import Attempt, BudgetOperation, Event, EvidenceRecord, ReportVersion, Run, Step
from round_robin.dispatcher import service
from round_robin.fixtures import sample_brief
from round_robin.orchestration import controller
from round_robin.providers.base import validate_output
from round_robin.providers.simulated import SimulatedProvider
from round_robin.reports.read_adapters import read_runtime_report
from round_robin.schemas.contributions import DiscussionObjection
from round_robin.worker import tasks


PRIVATE = 'Independent round-three private publication fragment 73981'


@pytest.fixture(autouse=True)
def use_test_session_factory(factory, monkeypatch):
    monkeypatch.setattr(tasks, 'SessionLocal', factory)


def audit_ready(factory, run_id, registry=None):
    """Advance through real task bodies, choosing providers in reverse order."""
    for _ in range(15):
        tasks.advance_task(run_id)
        with factory() as session:
            pending = list(session.scalars(select(Step).where(Step.run_id == run_id, Step.status == 'pending')
                                          .order_by(Step.provider.desc(), Step.id.desc())))
        if pending and all(step.stage == 'audit' for step in pending):
            assert len(pending) == 1
            return pending[0].id
        for step in pending:
            assert tasks.execute_step(step.id, session_factory=factory, adapter_registry=registry)['status'] == 'persisted'
    pytest.fail('Independent driver did not reach audit')


def receipt(session, audit_id):
    step = session.get(Step, audit_id)
    attempt = session.scalars(select(Attempt).where(Attempt.step_id == audit_id)).one()
    ledger = session.get(BudgetOperation, attempt.id)
    assert step.status == 'succeeded' and step.result_json
    assert attempt.status == 'succeeded' and attempt.completed_at and attempt.response_json
    assert ledger.status == 'settled'
    return (attempt.id, deepcopy(attempt.response_json), attempt.completed_at, ledger.settled_usd)


def contiguous_events(session, run_id):
    events = list(session.scalars(select(Event).where(Event.run_id == run_id).order_by(Event.sequence)))
    assert [row.sequence for row in events] == list(range(1, session.get(Run, run_id).event_sequence + 1))
    assert PRIVATE not in json.dumps([row.payload for row in events])
    return events


def test_quarantine_event_write_outage_retries_progress_without_losing_receipt(factory, monkeypatch, caplog):
    broken = seed(factory, suffix='quarantine_write_outage', brief=sample_brief(horizon=31))
    audit_id = audit_ready(factory, broken)
    real_builder, real_event = controller.build_report, controller.append_event
    attempts = []

    def reject_publication(run, *args, **kwargs):
        if run.id == broken:
            raise UnicodeError(PRIVATE)
        return real_builder(run, *args, **kwargs)

    def quarantine_write(session, run, kind, payload):
        if run.id == broken and kind == 'run.report_publication_blocked':
            attempts.append(kind)
            if len(attempts) == 1:
                raise OperationalError('Independent quarantine journal unavailable', {}, Exception(PRIVATE))
        return real_event(session, run, kind, payload)

    monkeypatch.setattr(controller, 'build_report', reject_publication)
    monkeypatch.setattr(controller, 'append_event', quarantine_write)
    assert tasks.execute_step(audit_id, session_factory=factory)['status'] == 'persisted'
    with factory() as session:
        stable = receipt(session, audit_id)
        assert session.get(Run, broken).status == 'running'
        assert session.get(Run, broken).report_version == 0
    healthy = seed(factory, suffix='during_quarantine_outage', brief=sample_brief(horizon=9))
    assert service.reconcile_once(session_factory=factory) >= 1
    healthy_audit = audit_ready(factory, healthy)
    assert tasks.execute_step(healthy_audit, session_factory=factory)['status'] == 'persisted'
    with factory() as session:
        assert receipt(session, audit_id) == stable
        assert session.get(Run, broken).stop_reason == 'report_publication_blocked'
        assert session.get(Run, healthy).status == 'completed'
        assert len(attempts) == 2
        assert not list(session.scalars(select(ReportVersion).where(ReportVersion.run_id == broken)))
        contiguous_events(session, broken)
    assert tasks.execute_step(audit_id, session_factory=factory)['status'] == 'settled'
    assert PRIVATE not in caplog.text


@pytest.mark.parametrize('mutation', ['owner_scope', 'json_identity', 'text_hash'])
def test_multiply_scoped_admitted_objections_survive_unrelated_evidence_corruption(factory, mutation):
    run_id = seed(factory, suffix='evidence_' + mutation, brief=sample_brief(horizon=53))
    cited, corrupted = set(), []

    class MultipleObjections(SimulatedProvider):
        def generate(self, request):
            result = super().generate(request)
            if request.stage == 'proposal' and self.provider in {'openai', 'anthropic'}:
                chosen = request.evidence[-1]['id']
                cited.add(chosen)
                issue = DiscussionObjection(alias='new_objection_27', severity='minor',
                    concern='Confirm the option against its frozen requirement.',
                    option_id=request.brief['options'][-1]['id'],
                    requirement_id=request.brief['hard_requirements'][-1]['id'],
                    target_reference_id=chosen, reference_ids=[chosen])
                output = result.output.model_copy(update={'objections': [issue],
                    'summary': 'Confirm this requirement.', 'constraints': result.output.constraints[:1]})
                validate_output(output, request)
                result = replace(result, output=output)
            if request.stage == 'audit':
                with factory.begin() as session:
                    row = next(row for row in session.scalars(select(EvidenceRecord).where(EvidenceRecord.run_id == run_id)) if row.id not in cited)
                    corrupted.append(row.id)
                    if mutation == 'owner_scope':
                        row.content = {**row.content, 'owner_id': 'owner_outside_scope'}
                    elif mutation == 'json_identity':
                        row.content = {**row.content, 'id': 'evidence_foreign_identity'}
                    else:
                        row.content = {**row.content, 'text': 'Different but still JSON-valid source bytes.'}
            return result

    registry = {name: MultipleObjections(name) for name in ('anthropic', 'google', 'openai')}
    audit_id = audit_ready(factory, run_id, registry)
    with factory() as session:
        issues = session.get(Run, run_id).configuration['discussion_issues']
        assert len(issues) >= 2 and len([issue for issue in issues if issue.get('requirement_id') and issue.get('option_id') and issue.get('target_reference_id')]) == 2
    assert tasks.execute_step(audit_id, session_factory=factory, adapter_registry=registry)['status'] == 'persisted'
    with factory() as session:
        row = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one()
        content = read_runtime_report(session, row)
        assert corrupted and not cited.intersection(corrupted)
        assert content['stop_reason'] == 'evidence_integrity_failed'
        assert content['comparison'] == [] and content['issues'] == [] and content['evidence_ids'] == []
        assert content['recommendation'] is None and content['readiness'] is None
        assert audit_id in content['contribution_ids']
        receipt(session, audit_id)
        contiguous_events(session, run_id)
