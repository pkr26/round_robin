"""Independent offline provenance boundaries; synthetic wire responses only."""
from dataclasses import replace
from decimal import Decimal
import json
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.tests.test_orchestration import drain
from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_providers import configuration, output, packet, response_for
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, ReportVersion, Run, Step
from round_robin.database.services import lock_policies
from round_robin.fixtures import sample_brief
from round_robin.providers.base import ProviderFailure
from round_robin.providers.http import HTTPProvider
from round_robin.providers.simulated import SimulatedProvider
import round_robin.orchestration.configuration as dispatch_configuration

MODELS={'openai':'gpt-5-mini','anthropic':'claude-opus-4-6','google':'gemini-2.5-flash-lite'}

def envelope(provider, model='accepted-version', reasoning=8):
    raw=response_for(provider)
    raw['responseId' if provider=='google' else 'id']='accepted-response'
    raw['modelVersion' if provider=='google' else 'model']=model
    if provider=='google':raw['usageMetadata'].update(candidatesTokenCount=50-reasoning,thoughtsTokenCount=reasoning)
    else:raw['usage']['output_tokens_details']={'thinking_tokens' if provider=='anthropic' else 'reasoning_tokens':reasoning}
    return raw

def frames(events):return b''.join(b'data: '+json.dumps(e).encode()+b'\n\n' for e in events)
def terminal(provider,raw):return {'type':'response.completed','response':raw} if provider=='openai' else raw
def metadata(provider,model,identity='accepted-response'):
    return ({'type':'response.created','response':{'id':identity,'model':model}} if provider=='openai'
            else {'responseId':identity,'modelVersion':model})

def invoke(provider, raw, *, events=None, close_failure=False):
    cfg=configuration(provider);cfg['models'][provider]=MODELS[provider]
    cfg['pricing'][provider]['billable_output_bound_tokens']=16384
    request=replace(packet(),stage='synthesis',stream=events is not None,reasoning_effort='medium' if events is not None else None,timeout_seconds=150 if events is not None else 90)
    calls=[]
    class Body(httpx.SyncByteStream):
        def __iter__(self):
            data=frames(events) if events is not None else json.dumps(raw).encode()
            # Split every frame delimiter and UTF-8/JSON boundary across chunks.
            for index in range(0,len(data),7):yield data[index:index+7]
        def close(self):pass
    def send(wire):
        calls.append(wire)
        return httpx.Response(200,headers={'x-request-id':'accepted-http-request'},stream=Body())
    class Transport(httpx.MockTransport):
        def close(self):
            if close_failure:raise httpx.ReadError('synthetic client cleanup failure')
    result=HTTPProvider(provider,cfg,transport=Transport(send),api_key='synthetic-local-only').generate(request)
    assert len(calls)==1 and result.output.model_dump(mode='json')==output()
    return result

@pytest.mark.parametrize('provider',['openai','google'])
@pytest.mark.parametrize('invalid',[None,True,'not a model','x'*257])
def test_invalid_same_response_observation_cannot_be_repaired_by_later_model(provider,invalid):
    raw=envelope(provider)
    events=[metadata(provider,'earlier-version'),metadata(provider,invalid),terminal(provider,raw)]
    result=invoke(provider,raw,events=events)
    assert result.reported_model is None and result.actual_model is None
    assert result.requested_model==MODELS[provider]
    assert result.provider_response_id=='accepted-response' and result.provider_request_id=='accepted-http-request'
    assert result.reasoning_tokens==8 and result.cost_usd==Decimal('0.0007')

@pytest.mark.parametrize('provider',['openai','google'])
def test_interleaved_foreign_models_cannot_reset_a_same_response_conflict(provider):
    raw=envelope(provider)
    events=[metadata(provider,'first-version'),metadata(provider,'unrelated-version','foreign-response'),
            metadata(provider,'accepted-version'),terminal(provider,raw)]
    if provider=='google':events[1]['usageMetadata']={}
    result=invoke(provider,raw,events=events)
    assert result.reported_model is None and result.actual_model is None
    assert result.cost_usd==(None if provider=='google' else Decimal('0.0007')) and result.reasoning_tokens==8

@pytest.mark.parametrize('previous,foreign,expected',[(9,False,None),(7,False,8),(7,True,8)])
def test_google_reasoning_trust_tracks_its_own_response_even_when_cost_usage_is_untrusted(previous,foreign,expected):
    raw=envelope('google')
    secondary={'responseId':'foreign-response' if foreign else 'accepted-response',
               'usageMetadata':{'thoughtsTokenCount':previous}}
    result=invoke('google',raw,events=[secondary,raw])
    assert result.reported_model=='accepted-version' and result.reasoning_tokens==expected
    assert result.provider_response_id=='accepted-response'
    assert result.cost_usd==(None if foreign or previous>8 else Decimal('0.0007'))

@pytest.mark.parametrize('provider',['openai','anthropic','google'])
def test_completed_json_receipt_preserves_provenance_when_transport_close_fails(provider):
    raw=envelope(provider)
    result=invoke(provider,raw,close_failure=True)
    assert result.requested_model==MODELS[provider] and result.reported_model==result.actual_model=='accepted-version'
    assert result.provider_request_id_source=='x-request-id'
    assert result.provider_request_id=='accepted-http-request' and result.provider_response_id=='accepted-response'
    assert result.reasoning_tokens==8 and result.cost_usd==Decimal('0.0007')

@pytest.mark.parametrize('provider',['openai','anthropic','google'])
def test_pre_body_http_failure_records_authorized_request_without_borrowing_error_body_identity(provider):
    cfg=configuration(provider);cfg['models'][provider]=MODELS[provider]
    sent=[]
    def send(wire):
        sent.append(wire)
        return httpx.Response(503,headers={'request-id':'failure-receipt'},json={'model':'unaccepted-error-model','id':'error-body-id'})
    with pytest.raises(ProviderFailure) as caught:
        HTTPProvider(provider,cfg,transport=httpx.MockTransport(send),api_key='synthetic-local-only').generate(packet())
    failure=caught.value
    assert len(sent)==1 and failure.requested_model==MODELS[provider]
    assert failure.reported_model is None and failure.provider_response_id is None and failure.reasoning_tokens is None
    assert failure.provider_request_id=='failure-receipt' and failure.provider_request_id_source=='request-id'
    assert failure.cost_usd is None

@pytest.mark.parametrize('missing',[False,True])
def test_native_api_authorized_worker_retains_original_probe_identity_without_configuration_bypass(tmp_path,monkeypatch,missing):
    operator=synthetic_configuration()
    # Declare enough synthetic context in the operator file before preflight.
    for capability in operator['capabilities'].values():capability['context_window_tokens']=128000
    path=tmp_path/'operator.json';path.write_text(json.dumps(operator))
    settings=replace(Settings(),provider_config_file=path,paid_access_enabled=True, execution_mode="live",artifact_directory=tmp_path/'artifacts')
    # Supply the same real operator settings to API and dispatch verification.
    # The verifier itself is left intact and executes on every authorization.
    monkeypatch.setattr(dispatch_configuration,'settings',settings)
    app=create_app(f"sqlite:///{tmp_path/'native.db'}",settings=settings,initialize=True)
    sends=[]
    class Adapter:
        def __init__(self,provider):
            self.provider=provider;self.model=operator['models'][provider]
            self.simulator=SimulatedProvider(provider)
            self.config={**operator,'mode':'live'}
        def conservative_bound(self,request):return HTTPProvider(self.provider,self.config,api_key='synthetic').conservative_bound(request)
        def generate(self,request):
            def send(wire):
                sends.append((self.provider,request.stage))
                raw=response_for(self.provider,self.simulator.generate(request).output.model_dump(mode='json'))
                if not missing:raw['modelVersion' if self.provider=='google' else 'model']=self.provider+'-served-native'
                raw['responseId' if self.provider=='google' else 'id']='native-response-'+self.provider
                return httpx.Response(200,headers={'x-request-id':'native-request-'+self.provider},json=raw)
            return HTTPProvider(self.provider,self.config,transport=httpx.MockTransport(send),api_key='synthetic-local-only').generate(request)
    registry={p:Adapter(p) for p in MODELS}
    try:
        with TestClient(app) as client:
            meeting=client.post('/api/meetings',json={'command_id':str(uuid4()),'brief':sample_brief().model_dump(mode='json')}).json()
            with app.state.session_factory.begin() as session:
                for policy in lock_policies(session,'owner_local'):
                    policy.spending_locked=False;policy.limit_usd='10'
                    policy.metadata_json={**policy.metadata_json,'daily_usd':'10','monthly_usd':'50'}
            quote=client.post(f"/api/meetings/{meeting['id']}/preflight",json={'command_id':str(uuid4()),'expected_draft_revision':1,'mode':'live'}).json()
            assert quote['blockers']==[] and set(quote['recipients'])==set(MODELS) and quote['paid_access_enabled']
            started=client.post(f"/api/meetings/{meeting['id']}/runs",json={'command_id':str(uuid4()),'preflight_id':quote['id'],'expected_draft_revision':1})
            assert started.status_code<300,started.text
            run_id=started.json()['id']
            drain(app.state.session_factory,registry,ceiling=30)
            with app.state.session_factory() as session:
                run=session.get(Run,run_id)
                assert run.status in {'completed','completed_with_limitations'} and run.configuration['mode']=='live' and run.configuration['funded']
                print('native worker outcome',run.status,run.stop_reason)
                attempts=list(session.scalars(select(Attempt).where(Attempt.run_id==run_id)))
                steps=list(session.scalars(select(Step).where(Step.run_id==run_id)))
                print('native sends',sends,'steps',[(s.stage,s.provider,s.status,s.error_code) for s in steps])
                assert len(attempts)==len(steps)==len(sends)==6
                for attempt in attempts:
                    saved=attempt.response_json
                    expected=None if missing else attempt.provider+'-served-native'
                    assert saved['reported_model']==saved['actual_model']==expected
                    assert saved['requested_model']==attempt.configuration['model']==operator['models'][attempt.provider]
                    assert saved['provider_response_id']=='native-response-'+attempt.provider
                    assert saved['provider_request_id']==attempt.provider_request_id=='native-request-'+attempt.provider
                    assert saved['provider_request_id_source']=='x-request-id'
                    assert attempt.configuration['operator_configuration_hash']==run.configuration['operator_configuration_hash']
                    assert session.get(BudgetOperation,attempt.id).status=='settled'
                report=session.scalar(select(ReportVersion).where(ReportVersion.run_id==run_id)).content
                assert len(report['coverage'])==6
                assert all(row['provenance']['reported_model']==(None if missing else row['provider']+'-served-native') for row in report['coverage'])
    finally:app.state.engine.dispose()
