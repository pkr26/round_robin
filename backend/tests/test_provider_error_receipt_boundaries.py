"""Independent rejection-receipt ambiguity and exact byte-limit boundaries."""
from decimal import Decimal
import json

import httpx
import pytest
from sqlalchemy import select

from backend.tests.test_finish_reserve_preflight import native_workflow
from round_robin.database.models import Attempt, BudgetOperation, Step
from round_robin.orchestration.budget import operations_exposure


def _body(case):
    raw = {'error': {'type': 'rate_limit_error', 'message': 'PRIVATE_TESTER_REJECTION'}}
    if case == 'words-are-text':
        raw['error']['message'] = 'A message mentioning "usage", "output_tokens", and "content".'
    if case == 'duplicate-root':
        return b'{"error":{"type":"rate_limit_error","message":"first"},"error":{"type":"rate_limit_error","message":"second"}}'
    if case == 'duplicate-nested':
        return b'{"error":{"type":"api_error","type":"rate_limit_error","message":"PRIVATE_TESTER_REJECTION"}}'
    if case in {'exact-byte-limit', 'over-byte-limit'}:
        raw['error']['message'] = ''
        target = 65536 + (case == 'over-byte-limit')
        raw['error']['message'] = 'x' * (target - len(json.dumps(raw, separators=(',', ':')).encode()))
        result = json.dumps(raw, separators=(',', ':')).encode()
        assert len(result) == target
        return result
    if case == 'billing-evidence':
        # Google details permit typed objects. This envelope otherwise meets
        # the complete-error schema, so nested billing data must prevent zero.
        raw = {'error': {'code': 429, 'status': 'RESOURCE_EXHAUSTED',
                        'message': 'PRIVATE_TESTER_REJECTION',
                        'details': [{'@type': 'type.googleapis.com/Receipt',
                                     'usage': {'input_tokens': 100}}]}}
    return json.dumps(raw).encode()


@pytest.mark.parametrize('case,known_zero', [
    ('canonical', True), ('words-are-text', True),
    ('duplicate-root', False), ('duplicate-nested', False),
    ('exact-byte-limit', True), ('over-byte-limit', False),
    ('billing-evidence', False),
])
def test_rejection_receipt_ambiguity_and_byte_boundaries(tmp_path, monkeypatch, case, known_zero):
    provider = 'google' if case == 'billing-evidence' else 'openai'
    with native_workflow(tmp_path, monkeypatch, flagged=False, cheap=True) as flow:
        assert flow.quote()['blockers'] == []
        assert flow.start().status_code == 202
        flow.until('proposal')
        with flow.factory() as session:
            step_id = session.scalar(select(Step.id).where(
                Step.run_id == flow.run_id, Step.stage == 'proposal', Step.provider == provider))
        seen = []
        body = _body(case)
        def respond(wire):
            seen.append(wire)
            return httpx.Response(429, content=body, headers={
                'content-type': 'application/json', 'retry-after': '600',
                'x-request-id': 'tester-owned-rejection-'+case})
        flow.registry[provider].http.transport = httpx.MockTransport(respond)
        flow.execute(step_id)
        with flow.factory() as session:
            attempts = list(session.scalars(select(Attempt).where(Attempt.step_id == step_id)))
            assert len(attempts) == 1
            attempt = attempts[0]
            operation = session.get(BudgetOperation, attempt.id)
            assert len(seen) == session.get(Step, step_id).calls == 1
            assert attempt.provider_request_id == 'tester-owned-rejection-'+case
            assert Decimal(operation.reserved_usd) > 0
            if known_zero:
                assert operation.status == 'settled'
                assert Decimal(operation.settled_usd) == Decimal(attempt.settled_usd) == 0
                assert operations_exposure([operation]) == 0
            else:
                assert operation.status == attempt.usage_certainty == 'unknown'
                assert operation.settled_usd is None and attempt.settled_usd is None
                assert operations_exposure([operation]) == Decimal(operation.reserved_usd)
            assert 'PRIVATE_TESTER_REJECTION' not in json.dumps(attempt.response_json)
