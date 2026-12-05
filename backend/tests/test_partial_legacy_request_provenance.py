"""Native partial legacy receipt enrichment must preserve ID/source association."""
import json
from decimal import Decimal
from uuid import uuid4
import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from backend.tests.test_native_stream_provenance_receipts import native_stream_operator
from backend.tests.test_providers import response_for
from round_robin.api.preflight import run_configuration
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Attempt,BudgetOperation,Run,Step,utcnow
from round_robin.database.services import lock_policies
from round_robin.fixtures import sample_brief
from round_robin.orchestration.budget import reconcile_operation
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.http import HTTPProvider
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker.tasks import execute_step

@pytest.mark.parametrize("same_id",[False,True],ids=["different-later-id","same-later-id"])
def test_late_enrichment_never_labels_a_legacy_request_id_with_another_ids_source(tmp_path,native_stream_operator,same_id):
    settings=Settings();cfg=run_configuration(settings,"live")
    assert cfg["funded"] and cfg["operator_configuration_hash"]
    app=create_app(f"sqlite:///{tmp_path/'partial.sqlite'}",settings=settings,initialize=True)
    prior_id="r08-legacy-request";later_id=prior_id if same_id else "r08-different-later-request";sends=[]
    try:
        with TestClient(app) as client:
            meeting=client.post("/api/meetings",json={"command_id":str(uuid4()),"brief":sample_brief().model_dump(mode="json")}).json()
            factory=app.state.session_factory
            with factory.begin() as session:
                for policy in lock_policies(session,"owner_local"):
                    policy.spending_locked=False;policy.limit_usd="10";policy.metadata_json={**policy.metadata_json,"daily_usd":"10","monthly_usd":"50"}
            quote=client.post(f"/api/meetings/{meeting['id']}/preflight",json={"command_id":str(uuid4()),"expected_draft_revision":1,"mode":"live"})
            assert quote.status_code==200 and quote.json()["blockers"]==[] and quote.json()["paid_access_enabled"]
            start=client.post(f"/api/meetings/{meeting['id']}/runs",json={"command_id":str(uuid4()),"preflight_id":quote.json()["id"],"expected_draft_revision":1})
            assert start.status_code<300,start.text
            run_id=start.json()["id"]
            with factory.begin() as session:
                advance_run(session,lock_work_run(session,run_id))
            with factory() as session:
                step=session.scalars(select(Step).where(Step.run_id==run_id,Step.stage=="intake")).one();step_id,provider=step.id,step.provider
            class Adapter(HTTPProvider):
                def __init__(self):
                    super().__init__(provider,cfg,transport=httpx.MockTransport(self.respond),api_key="synthetic-r08-legacy")
                    self.sim=SimulatedProvider(provider)
                def respond(self,wire):
                    sends.append(wire)
                    with factory() as session:
                        a=session.scalar(select(Attempt).where(Attempt.step_id==step_id));operation=session.get(BudgetOperation,a.id)
                        assert a.status=="authorized" and operation.status=="reserved"
                    raw=response_for(provider,self.answer);raw["modelVersion" if provider=="google" else "model"]="r08-late-served";raw["responseId" if provider=="google" else "id"]="r08-late-response"
                    return httpx.Response(200,headers={"x-request-id":later_id},json=raw)
                def generate(self,request):
                    self.answer=self.sim.generate(request).output.model_dump(mode="json")
                    result=super().generate(request)
                    assert result.provider_request_id==later_id and result.provider_request_id_source=="x-request-id" and result.cost_usd is not None
                    # A valid historical non-content receipt won the commit race.
                    # Its request ID predates source attribution; no source was known.
                    with factory.begin() as session:
                        a=session.scalar(select(Attempt).where(Attempt.step_id==step_id))
                        a.completed_at=utcnow();a.status=a.usage_certainty="unknown";a.provider_request_id=prior_id
                        a.response_json={"content_discarded":True,"provider_request_id":prior_id,"provider_request_id_source":None}
                        reconcile_operation(session,a.id,None,"unknown")
                    return result
            result=execute_step(step_id,session_factory=factory,adapter_registry={provider:Adapter()})
            assert result=={"status":"late_usage_reconciled"} and len(sends)==1
            with factory() as session:
                a=session.scalar(select(Attempt).where(Attempt.step_id==step_id));operation=session.get(BudgetOperation,a.id)
                assert a.response_json["provider_request_id"]==a.provider_request_id==prior_id
                assert a.usage_certainty=="reported" and operation.status=="settled" and Decimal(operation.settled_usd)>0
                assert session.get(Step,step_id).result_json is None
                expected="x-request-id" if same_id else None
                print("native legacy enrichment",json.dumps({"same_id":same_id,"saved_id":a.response_json["provider_request_id"],"saved_source":a.response_json["provider_request_id_source"],"later_id":later_id,"later_source":"x-request-id"}))
                assert a.response_json["provider_request_id_source"]==expected
    finally:app.state.engine.dispose()
