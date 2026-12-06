"""Offline postterminal reasoning trust and fallback regression."""

from dataclasses import replace

import json

import httpx

import pytest

from backend.tests.test_providers import configuration, output, packet, response_for

from round_robin.providers.base import ProviderFailure

from round_robin.providers.http import HTTPProvider

def frames(rows):
    # CR-only framing, BOM and multi-byte segmentation exercise a different boundary.
    return b'\xef\xbb\xbf' + b''.join(b'data: ' + json.dumps(row).encode() + b'\r\r' for row in rows)

def invoke(rows, loss, *, provider='google'):
    events = []
    class Body(httpx.SyncByteStream):
        def __iter__(self):
            data=frames(rows)
            for offset in range(0,len(data),5):
                yield data[offset:offset+5]
            events.append('loss-injected')
            if loss=='read':
                raise httpx.ReadError('owned synthetic postterminal disconnect')
            if loss=='limit':
                yield b' ' * (2 * 1024 * 1024 + 1)
            if loss=='eof':
                yield b'data: {"unfinished":'
        def close(self): events.append('body-closed')
    def send(wire):
        events.append('send')
        return httpx.Response(200,headers={'request-id':'owned-http-request'},stream=Body())
    cfg=configuration(provider)
    cfg['models'][provider]={'google':'gemini-2.5-flash-lite','openai':'gpt-5-mini'}[provider]
    cfg['pricing'][provider]['billable_output_bound_tokens']=16384
    req=replace(packet(),stage='synthesis',stream=True,reasoning_effort='medium',timeout_seconds=150)
    adapter=HTTPProvider(provider,cfg,transport=httpx.MockTransport(send),api_key='owned-offline-sentinel')
    try:
        result=adapter.generate(req)
    except ProviderFailure as failure:
        failure.owned_events=events
        raise
    return result,events

def _exercise(loss,identity,count,expected):
    body=response_for('google')
    body.update(responseId='owned-response',modelVersion='owned-served-model')
    body['usageMetadata'].update(candidatesTokenCount=43,thoughtsTokenCount=7)
    trailer={'responseId':'owned-response' if identity=='same' else 'owned-foreign',
             'modelVersion':'owned-served-model' if identity=='same' else 'foreign-model',
             'usageMetadata':{'thoughtsTokenCount':count}}
    healing={'responseId':'owned-response','modelVersion':'owned-served-model',
             'usageMetadata':{'thoughtsTokenCount':7}}
    result,events=invoke([body,trailer,healing],loss)
    assert result.output.model_dump(mode='json')==output()
    assert result.requested_model=='gemini-2.5-flash-lite'
    assert result.reported_model==result.actual_model=='owned-served-model'
    assert result.reasoning_tokens==expected
    assert result.provider_response_id=='owned-response'
    assert result.provider_request_id=='owned-http-request' and result.provider_request_id_source=='request-id'
    assert result.cost_usd is None and result.usage=={}
    assert events==['send','loss-injected','body-closed']

@pytest.mark.parametrize('identity,count,expected',[
    ('same',6,None), ('same',True,None), ('foreign',6,7),
],ids=['same-decrease','same-invalid','foreign-decrease'])
def test_google_postterminal_reasoning_trust_survives_healing_then_disconnect(identity,count,expected):
    _exercise('read',identity,count,expected)
