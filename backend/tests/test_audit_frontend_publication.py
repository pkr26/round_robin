from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import re
from types import SimpleNamespace
from uuid import uuid4

import pytest

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import application, client, command, create, preflight, start
from backend.tests.test_evidence_regressions import complete_brief
from backend.tests.test_orchestration import drain
from round_robin.orchestration.reporting import build_report
from round_robin.providers.base import validate_output
from round_robin.providers.simulated import SimulatedProvider
from round_robin.research.discussion import assessment_target
from round_robin.schemas.discussion import ScopedAssessment


BEFORE_DEADLINE = datetime(2027, 1, 30, 19, tzinfo=timezone.utc)
AFTER_DEADLINE = datetime(2027, 2, 1, 19, tzinfo=timezone.utc)
QUESTION = 'Can Supplier A complete installation before the end of January?'
ANSWER = 'Supplier A committed to finish installation by January 21.'


def _attested_comparison(*, deadline=None, rival_expiry=None, published_at=BEFORE_DEADLINE):
    brief = complete_brief().model_dump(mode='json')
    brief['options'] = brief['options'][:2]
    brief['deadline'] = deadline
    brief['hard_requirements'] = [{
        'id': 'requirement_delivery', 'description': 'Meets the committed installation deadline',
        'metric': 'manual', 'operator': 'manual', 'origin': 'user_supplied',
    }]
    first, rival = brief['options']
    first['label'], rival['label'] = 'Aster printers', 'Kestrel labels'
    for option, source in zip(brief['options'], ('quote_aster', 'quote_kestrel')):
        for part in option['cost_components']:
            part['source_ref'] = source
            if option is rival and part['status'] == 'included':
                part['quote_valid_until'] = rival_expiry

    run = SimpleNamespace(id='run_comparison', owner_id='owner_fixture', input_snapshot=brief,
                          created_at=BEFORE_DEADLINE, event_sequence=0,
                          configuration={'mode': 'live', 'resolved_brief': brief, 'evidence_prepared': True})
    output = {
        'summary': 'Choose Aster on the complete price and signed installation schedule.',
        'recommendation_option_id': first['id'], 'audit_passed': True, 'critical_defects': [], 'dissent': [],
        'constraints': [
            {'option_id': first['id'], 'requirement_id': 'requirement_delivery', 'result': 'pass',
             'reason': 'Aster confirms the deadline.', 'basis_refs': ['schedule_aster']},
            {'option_id': rival['id'], 'requirement_id': 'requirement_delivery', 'result': 'fail',
             'reason': 'Kestrel excludes installation.', 'basis_refs': ['schedule_kestrel']},
        ],
    }
    steps = [SimpleNamespace(id=f'step_{index}', status='succeeded', stage=stage, provider=provider,
                             error_code=None, result_json={'output': output})
             for index, (stage, provider) in enumerate([
                 ('proposal', 'openai'), ('proposal', 'anthropic'), ('proposal', 'google'),
                 ('synthesis', 'openai'), ('audit', 'anthropic'),
             ])]
    refs = ('quote_aster', 'quote_kestrel', 'schedule_aster', 'schedule_kestrel')
    hashes = {ref: hashlib.sha256(ref.encode()).hexdigest() for ref in refs}
    evidence = [{'id': ref, 'verification_status': 'user_supplied', 'sha256': hashes[ref]} for ref in refs]
    run.configuration['evidence_assessments'] = [
        ScopedAssessment(
            id=f'assessment_{index}', target_type=target, option_id=option, requirement_id=requirement,
            target_hash=assessment_target(run, target, option, requirement), reference_ids=[ref],
            evidence_hashes={ref: hashes[ref]}, result=result,
            attestation='I verified the exact scope against the supplied document.', actor_id=run.owner_id,
            run_id=run.id, recorded_at=BEFORE_DEADLINE, valid_until=None,
        ).model_dump(mode='json')
        for index, (target, option, requirement, ref, result) in enumerate([
            ('option_costs', first['id'], None, 'quote_aster', 'supported'),
            ('option_costs', rival['id'], None, 'quote_kestrel', 'supported'),
            ('requirement', first['id'], 'requirement_delivery', 'schedule_aster', 'pass'),
        ])
    ]
    return build_report(run, steps, status='completed', stop_reason='saved', report_id='report_comparison', version=1,
                        usage={'simulated': False, 'status': 'reported', 'actual_cost': '0',
                               'conservative_exposure_usd': '0', 'unknown_operation_ids': [], 'request_count': 5},
                        evidence=evidence, published_at=published_at)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason='prior-audit-recheck-a-1')
def test_prior_audit_recheck_a_1_report_cannot_stay_ready_after_undated_deadline_passes():
    deadline = '2027-01-31'
    initial = _attested_comparison(deadline=deadline)
    assert initial['readiness'] == 'ready_to_choose'
    assert initial['recommendation']['option_id'] == 'option_a'

    published = _attested_comparison(deadline=deadline, published_at=AFTER_DEADLINE)
    assert str(published['valuation_date']) == '2027-02-01'
    if published['readiness'] == 'ready_to_choose':
        raise AuditBehaviorFailure('prior-audit-recheck-a-1', 'The report is still ready after the stated work deadline')


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason='prior-audit-recheck-a-7')
def test_prior_audit_recheck_a_7_expiry_on_ineligible_rival_preserves_the_recommendation():
    initial = _attested_comparison()
    assert initial['recommendation']['option_id'] == 'option_a'
    assert 'option_b' in initial['decision_insights']['failed_option_ids']

    changed = _attested_comparison(rival_expiry='2027-01-28')
    original_choice = next(row for row in initial['comparison'] if row['option_id'] == 'option_a')
    refreshed_choice = next(row for row in changed['comparison'] if row['option_id'] == 'option_a')
    assert refreshed_choice['total'] == original_choice['total']
    if (changed['recommendation'] or {}).get('option_id') != 'option_a':
        raise AuditBehaviorFailure('prior-audit-recheck-a-7', 'Expiry on an ineligible rival withdraws the unaffected choice')


def _preflight_with_supplier_terms(client, size):
    meeting = create(client)
    line = b'The supplier will deliver the equipment within ten business days and include twelve months of support. '
    body = (line * (size // len(line) + 1))[:size]
    response = client.post(f"/api/meetings/{meeting['id']}/uploads", content=body, headers={
        'Content-Type': 'text/plain', 'X-Command-Id': str(uuid4()), 'X-Expected-Revision': '1',
        'X-Filename': 'supplier-terms.txt', 'X-Content-Sha256': hashlib.sha256(body).hexdigest(),
    })
    assert response.status_code == 201, response.text
    upload = response.json()
    assert upload['status'] == 'ready' and upload['byte_size'] == size
    brief = {**meeting['draft'], 'selected_attachment_ids': [upload['id']]}
    saved = client.patch(f"/api/meetings/{meeting['id']}/draft", json=command(expected_revision=1, brief=brief))
    assert saved.status_code == 200, saved.text
    meeting['draft_revision'] = saved.json()['revision']
    frozen = preflight(client, meeting)
    assert [part['id'] for part in frozen['input_manifest']] == [upload['id']]
    return meeting, frozen


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason='prior-audit-recheck-a-2')
def test_prior_audit_recheck_a_2_accepted_ordinary_terms_remain_eligible_for_preflight(client):
    _, small = _preflight_with_supplier_terms(client, 4_096)
    assert not small['blockers']
    meeting, large = _preflight_with_supplier_terms(client, 51_200)
    result = start(client, meeting, large)
    if large['blockers']:
        assert all('evidence' in message.lower() and 'shorter' in message.lower() for message in large['blockers'])
        assert result.status_code == 409, result.text
        raise AuditBehaviorFailure('prior-audit-recheck-a-2', 'A selected 50 KiB ready text upload prevents the meeting from starting')
    assert result.status_code == 202, result.text


class IntakeAsksForSchedule(SimulatedProvider):
    def generate(self, request):
        result = super().generate(request)
        if request.stage != 'intake':
            return result
        output = result.output.model_copy(update={'questions': [QUESTION]})
        validate_output(output, request)
        return replace(result, output=output)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason='gap-owner-participation-1')
def test_gap_owner_participation_1_carries_the_answered_intake_question_into_saved_evidence(client, application):
    brief = complete_brief().model_dump(mode='json')
    meeting = create(client, brief)
    started = start(client, meeting)
    assert started.status_code == 202, started.text
    run_id = started.json()['id']
    registry = {provider: IntakeAsksForSchedule(provider) for provider in ('openai', 'anthropic', 'google')}
    drain(application.state.session_factory, registry=registry)
    endpoint = f'/api/runs/{run_id}'
    waiting = client.get(f'{endpoint}/snapshot').json()
    assert waiting['run']['status'] == 'awaiting_input'
    assert waiting['questions'] == [QUESTION]

    answer_brief = {**brief, 'background': f"{brief['background']}\n{ANSWER}"}
    confirmed = client.post(f'{endpoint}/clarifications',
                            json=command(expected_run_version=waiting['run']['version'], brief=answer_brief))
    assert confirmed.status_code == 200, confirmed.text
    drain(application.state.session_factory, registry=registry)
    snapshot = client.get(f'{endpoint}/snapshot').json()
    assert snapshot['report'] is not None and snapshot['report']['simulated']
    assert ANSWER in snapshot['brief']['background']
    export = client.post(f'{endpoint}/exports', json=command(report_id=snapshot['report']['id'], format='json'))
    assert export.status_code == 200, export.text
    exported = client.get(export.json()['download_url'])
    assert exported.status_code == 200, exported.text
    published = json.dumps(exported.json())
    if QUESTION not in published or ANSWER not in published:
        raise AuditBehaviorFailure('gap-owner-participation-1', 'The saved decision evidence omits the answered intake question and its answer')


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason='prior-audit-recheck-a-12')
def test_prior_audit_recheck_a_12_exact_tie_guidance_uses_the_confirmed_horizon(client, application):
    brief = complete_brief().model_dump(mode='json')
    brief.update(deadline=None, user_facts=[])
    brief['options'] = brief['options'][:2]
    brief['hard_requirements'] = [requirement for requirement in brief['hard_requirements'] if requirement['metric'] == 'total_cost']
    first, second = brief['options']
    amounts = {part['kind']: part['amount'] for part in first['cost_components']}
    for part in second['cost_components']:
        part['amount'] = amounts[part['kind']]
    meeting = create(client, brief)
    started = start(client, meeting)
    assert started.status_code == 202, started.text
    drain(application.state.session_factory)
    run_id = started.json()['id']
    response = client.get(f'/api/runs/{run_id}/report')
    assert response.status_code == 200, response.text
    report = response.json()
    by_option = {row['option_id']: row for row in report['comparison']}
    assert {row['horizon_months'] for row in by_option.values()} == {12}
    assert {Decimal(row['total']) for row in by_option.values()} == {Decimal('1600')}
    assert report['recommendation'] is None
    action = report['next_action']
    months = {int(value) for value in re.findall(r'\bmonth (\d+)', action.lower())}
    if 'confirm whether your planned term' in action.lower() and months - {12}:
        raise AuditBehaviorFailure('prior-audit-recheck-a-12', f'Tie guidance asks about off-plan months {sorted(months)}')
