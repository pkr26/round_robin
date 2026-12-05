"""A complete error JSON value still requires complete transport evidence."""
from decimal import Decimal
import json

import httpx
from sqlalchemy import select

from backend.tests.test_finish_reserve_preflight import native_workflow
from round_robin.database.models import Attempt, BudgetOperation, Step
from round_robin.orchestration.budget import operations_exposure


class _DisconnectAfterCompleteError(httpx.SyncByteStream):
    def __iter__(self):
        yield b'{"type":"error","error":{"type":"rate_limit_error","message":"PRIVATE_TESTER3_COMPLETE_JSON"}}'
        raise httpx.ReadError("tester3 stream did not complete")


def test_complete_rejection_json_before_transport_failure_retains_liability(tmp_path, monkeypatch):
    with native_workflow(tmp_path, monkeypatch, cheap=True, flagged=False) as flow:
        assert flow.quote()["blockers"] == []
        assert flow.start().status_code == 202
        flow.until("proposal")
        with flow.factory() as session:
            step_id = session.scalar(select(Step.id).where(
                Step.run_id == flow.run_id, Step.stage == "proposal", Step.provider == "anthropic"))
        calls = []
        def reject(request):
            calls.append(request)
            return httpx.Response(429, stream=_DisconnectAfterCompleteError(), headers={
                "retry-after": "600", "content-type": "application/json",
                "x-request-id": "tester3-complete-json-interrupted"})
        flow.registry["anthropic"].http.transport = httpx.MockTransport(reject)
        flow.execute(step_id)
        with flow.factory() as session:
            attempt = session.scalars(select(Attempt).where(Attempt.step_id == step_id)).one()
            operation = session.get(BudgetOperation, attempt.id)
            assert session.get(Step, step_id).calls == len(calls) == 1
            assert attempt.provider_request_id == "tester3-complete-json-interrupted"
            assert operation.status == attempt.usage_certainty == "unknown"
            assert operation.settled_usd is None and attempt.settled_usd is None
            assert operations_exposure([operation]) == Decimal(operation.reserved_usd) > 0
            assert "PRIVATE_TESTER3_COMPLETE_JSON" not in json.dumps(attempt.response_json)
