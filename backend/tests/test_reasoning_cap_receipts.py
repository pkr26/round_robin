"""A confirmed output cap needs billable output to settle a profiled request."""

from dataclasses import replace
from decimal import Decimal
import json

import httpx
import pytest
from hypothesis import given, settings, strategies as st
from sqlalchemy import select

from backend.tests.test_orchestration import drain, factory, seed
from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_providers import configuration
from backend.tests.test_reasoning_streaming import MODELS, _request
from backend.tests.test_reasoning_truncation_retry import (
    SyntheticReasoningEndpoint, _wire_result, output_budget, token_limit_response,
)
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, ReportVersion, Run, Step
from round_robin.database.services import lock_policies
from round_robin.orchestration import configuration as frozen_configuration
from round_robin.orchestration.budget import operations_exposure
from round_robin.providers.base import ProviderFailure
from round_robin.providers.http import HTTPProvider
from round_robin.providers.inference import INFERENCE_POLICY


def _cap_reply(provider, request, output_tokens, input_tokens):
    raw = token_limit_response(provider, output_tokens or 0)
    if provider == "google":
        usage = raw["usageMetadata"]
        usage.update(promptTokenCount=input_tokens, totalTokenCount=input_tokens + (output_tokens or 0))
        if output_tokens is None:
            raw.pop("usageMetadata")
            if request.url.path.endswith(":streamGenerateContent"):
                return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                      content=f"data: {json.dumps(raw)}\n\n")
            return httpx.Response(200, json=raw)
    else:
        usage = raw["usage"]
        usage["input_tokens"] = input_tokens
        if output_tokens is None:
            usage.pop("output_tokens")
            usage.pop("output_tokens_details", None)
        elif provider == "openai":
            usage["total_tokens"] = input_tokens + output_tokens
    return _wire_result(provider, request, raw)


@pytest.mark.parametrize("provider", MODELS)
@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
@pytest.mark.parametrize("receipt", ["zero", "missing", "positive"])
@settings(max_examples=6, deadline=None)
@given(input_tokens=st.integers(1, 4_096), produced=st.integers(1, 16_384))
def test_profiled_cap_receipt_requires_positive_billable_output(provider, stream, receipt, input_tokens, produced):
    output_tokens = {"zero": 0, "missing": None, "positive": produced}[receipt]
    config = configuration(provider)
    config["models"][provider] = MODELS[provider]
    config["pricing"][provider]["billable_output_bound_tokens"] = 32_768
    config["inference_policy"] = INFERENCE_POLICY
    sent = []

    def respond(request):
        sent.append(request)
        return _cap_reply(provider, request, output_tokens, input_tokens)

    adapter = HTTPProvider(provider, config, transport=httpx.MockTransport(respond), api_key="synthetic")
    request = replace(_request(), stream=stream, timeout_seconds=150 if stream else 90)
    with pytest.raises(ProviderFailure) as caught:
        adapter.generate(request)

    failure = caught.value
    assert len(sent) == 1
    assert failure.code == "truncated" and failure.token_limit and failure.retryable
    if provider == "openai":
        assert failure.incomplete_reason == "max_output_tokens"
    if receipt == "positive":
        assert failure.cost_usd == Decimal(2 * input_tokens + 10 * produced) / 1_000_000
        assert failure.usage["output_tokens"] == produced
        if provider != "anthropic":
            assert failure.usage["reasoning_tokens"] == produced
    else:
        assert failure.cost_usd is None
        assert failure.usage.get("output_tokens", 0) == failure.usage.get("reasoning_tokens", 0) == 0


class _CapSynthesisEndpoint(SyntheticReasoningEndpoint):
    def __init__(self, config, receipt):
        super().__init__("openai", config, target=None, budgets=[])
        self.receipt = receipt

    def respond(self, request):
        if self.stage == "synthesis":
            cap, effort = output_budget("openai", json.loads(request.content))
            self.budgets.append((cap, effort))
            if len(self.budgets) == 1:
                return _cap_reply("openai", request, cap if self.receipt == "positive" else 0, 100)
        return super().respond(request)


@pytest.mark.parametrize("receipt", ["zero", "positive"])
def test_worker_keeps_cap_receipt_exposure_in_completed_report(factory, tmp_path, monkeypatch, receipt):
    operator = synthetic_configuration()
    operator["models"] = MODELS.copy()
    operator["fallbacks"]["synthesis"] = list(MODELS)
    operator["finish_policy"]["reserved_usd"] = "0.8"
    operator["limits"]["per_run_usd"] = "3"
    for provider, pricing in operator["pricing"].items():
        pricing.update(input_usd_per_million="1", output_usd_per_million="10", billable_output_bound_tokens=24_576)
        operator["capabilities"][provider]["context_window_tokens"] = 400_000

    path = tmp_path / "operator.json"
    path.write_text(json.dumps(operator))
    path.chmod(0o600)
    artifacts = tmp_path / "artifacts"
    durability = tmp_path / "durability"
    local_settings = replace(Settings(), provider_config_file=path, paid_access_enabled=True, execution_mode="live",
                             artifact_directory=artifacts, durability_control_directory=durability)
    monkeypatch.setattr(frozen_configuration, "settings", local_settings)
    monkeypatch.setenv("ROUND_ROBIN_DURABILITY_CONTROL_DIRECTORY", str(durability))
    factory.configure(info={"artifact_directory": artifacts, "durability_control_directory": durability})
    config = run_configuration(local_settings, "live")
    assert config["funded"] and config["inference_policy"] == INFERENCE_POLICY
    run_id = seed(factory, config=config)
    with factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked = False
            policy.limit_usd = "10"
            policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}

    endpoint = _CapSynthesisEndpoint(config, receipt)
    drain(factory, {"openai": endpoint, **{
        provider: SyntheticReasoningEndpoint(provider, config, target=None, budgets=[])
        for provider in ("anthropic", "google")
    }})

    with factory() as session:
        run = session.get(Run, run_id)
        step = session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "synthesis")).one()
        first, second = session.scalars(
            select(Attempt).where(Attempt.step_id == step.id).order_by(Attempt.authorized_at)
        ).all()
        report = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one()
        operations = list(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id)))
        ledger = session.get(BudgetOperation, first.id)

        assert step.calls == 2 and step.status == "succeeded" and run.status == "completed"
        assert first.response_json["incomplete_reason"] == "max_output_tokens"
        assert first.response_json["token_limit"] is True
        assert second.status == "succeeded" and second.usage_certainty == "reported"
        assert Decimal(report.content["usage"]["conservative_exposure_usd"]) == operations_exposure(operations)
        if receipt == "zero":
            assert endpoint.budgets == [(16_384, "medium"), (24_576, "medium")]
            assert first.usage_certainty == "unknown"
            assert ledger.status == "unknown" and ledger.settled_usd is None
            assert operations_exposure([ledger]) == Decimal(ledger.reserved_usd) > Decimal("0.0001")
            assert report.content["usage"]["status"] == "unknown"
            assert report.content["usage"]["actual_cost"] is None
            assert report.content["usage"]["unknown_operation_ids"] == [first.id]
        else:
            assert endpoint.budgets == [(16_384, "medium"), (16_384, "low")]
            assert first.usage_certainty == "reported"
            assert ledger.status == "settled" and Decimal(ledger.settled_usd) == Decimal("0.16394")
            assert report.content["usage"]["status"] == "reported"
            assert report.content["usage"]["unknown_operation_ids"] == []
