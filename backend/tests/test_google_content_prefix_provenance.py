"""Portable additional coverage for provenance from an earlier content chunk."""
import pytest
from backend.tests.test_provenance_receipt_edges import (
    REQUESTED, execute, observed_body, output, sse_bytes,
)


@pytest.mark.parametrize('taint,expected_model,expected_reasoning', [
    ('none', 'edge-served-v3', 7),
    ('model', None, 7),
    ('reasoning', 'edge-served-v3', None),
])
def test_identified_prefix_binds_metadata_across_unidentified_terminal_and_loss(
    taint, expected_model, expected_reasoning,
):
    body=observed_body('google', count=7)
    text=body['candidates'][0]['content']['parts'][0]['text']
    prefix={
        'responseId':'edge-response-v3', 'modelVersion':'edge-served-v3',
        'usageMetadata':{'thoughtsTokenCount':7},
        'candidates':[{'content':{'parts':[{'text':text[:47]}]}}],
    }
    terminal={'candidates':[{'finishReason':'STOP',
        'content':{'parts':[{'text':text[47:]}]}}]}
    rows=[prefix]
    if taint=='model':
        rows.append({'responseId':'edge-response-v3','modelVersion':'contradictory-version'})
    elif taint=='reasoning':
        rows.append({'responseId':'edge-response-v3','usageMetadata':{'thoughtsTokenCount':6}})
    rows.extend([terminal,{'responseId':'edge-response-v3','modelVersion':'edge-served-v3',
                           'usageMetadata':{'thoughtsTokenCount':7}}])
    data=sse_bytes(rows)+b'data: {broken}\r\n\r\n'
    result,sent=execute('google',stream=True,data=data,stride=11,
                        headers={'request-id':'prefix-http-request'})
    assert result.output.model_dump(mode='json')==output() and len(sent)==1
    assert result.reported_model==result.actual_model==expected_model
    assert result.reasoning_tokens==expected_reasoning
    assert result.provider_response_id=='edge-response-v3'
    assert result.provider_request_id=='prefix-http-request' and result.provider_request_id_source=='request-id'
    assert result.requested_model==REQUESTED['google'] and result.usage=={} and result.cost_usd is None
