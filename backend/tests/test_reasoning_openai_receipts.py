"""Offline accounting and terminal handling for profiled OpenAI responses."""

from dataclasses import replace
from decimal import Decimal
import json

import httpx
import pytest
from hypothesis import given, settings, strategies as st
from sqlalchemy import select

from backend.tests.test_orchestration import drain, factory as factory, seed
from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_providers import configuration, response_for
from backend.tests.test_reasoning_streaming import MODELS, _openai_event, _output, _request
from backend.tests.test_reasoning_truncation_retry import (
    SyntheticReasoningEndpoint, _wire_result, output_budget, token_limit_response,
)
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, ReportVersion, Run, Step
from round_robin.database.services import lock_policies
from round_robin.orchestration import configuration as frozen_configuration
from round_robin.orchestration.budget import operations_exposure
from round_robin.orchestration.policies import retryable_steps
from round_robin.providers.base import ProviderFailure
from round_robin.providers.http import HTTPProvider
from round_robin.providers.inference import INFERENCE_POLICY


@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
@pytest.mark.parametrize("visible,reasoning_delta,total_kind,known", [
    pytest.param(False, 1, "matching", False, id="thoughts-exceed-output"),
    pytest.param(False, 0, "absent", True, id="thoughts-equal-output"),
    pytest.param(False, -1, "matching", True, id="thoughts-below-output"),
    pytest.param(False, 0, "contradictory", False, id="thoughts-bad-total"),
    pytest.param(True, 1, "matching", False, id="visible-thoughts-exceed-output"),
    pytest.param(True, 0, "matching", False, id="visible-remainder-zero"),
    pytest.param(True, -1, "matching", True, id="visible-remainder-one"),
    pytest.param(True, -1, "contradictory", False, id="visible-bad-total"),
])
@settings(max_examples=8, deadline=None)
@given(input_tokens=st.integers(1, 4000), output_tokens=st.integers(1, 8192))
def test_profiled_openai_receipts_reconcile_reasoning_and_output(
    stream, visible, reasoning_delta, total_kind, known, input_tokens, output_tokens,
):
    usage = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "output_tokens_details": {"reasoning_tokens": output_tokens + reasoning_delta},
    }
    if total_kind != "absent":
        usage["total_tokens"] = input_tokens + output_tokens + (total_kind == "contradictory")
    output = _output()
    event = _openai_event("completed", usage, text=output.model_dump_json()) if visible else _openai_event(
        "incomplete", usage, reason="max_output_tokens",
    )
    config = configuration("openai")
    config["models"]["openai"] = MODELS["openai"]
    config["pricing"]["openai"]["billable_output_bound_tokens"] = 32_768
    config["inference_policy"] = INFERENCE_POLICY
    calls = []

    def send(request):
        calls.append(request)
        return _wire_result("openai", request, event["response"])

    adapter = HTTPProvider("openai", config, transport=httpx.MockTransport(send), api_key="synthetic")
    request = _request() if stream else replace(_request(), stream=False, timeout_seconds=90)
    expected_cost = Decimal(2 * input_tokens + 10 * output_tokens) / 1_000_000 if known else None
    if visible:
        result = adapter.generate(request)
        assert result.output == output and result.cost_usd == expected_cost
    else:
        with pytest.raises(ProviderFailure) as failure:
            adapter.generate(request)
        error = failure.value
        assert error.code == "truncated" and error.token_limit
        assert error.incomplete_reason == "max_output_tokens"
        assert error.cost_usd == expected_cost
        if known:
            assert error.usage == {
                "output_tokens": output_tokens,
                "reasoning_tokens": output_tokens + reasoning_delta,
            }
        else:
            assert error.usage == {}
    assert len(calls) == 1


class _SynthesisReceipt(SyntheticReasoningEndpoint):
    def __init__(self, provider, config, receipt, sends):
        super().__init__(provider, config, target=None, budgets=[])
        self.receipt = receipt
        self.sends = sends

    def respond(self, request):
        if self.stage != "synthesis":
            return super().respond(request)
        cap, effort = output_budget(self.provider, json.loads(request.content))
        self.sends.append((self.provider, cap, effort))
        if self.provider != "openai" or (len(self.sends) > 1 and self.receipt != "filter"):
            return super().respond(request)
        raw = token_limit_response("openai", cap)
        if self.receipt == "filter":
            raw["incomplete_details"]["reason"] = "content_filter"
        elif self.receipt == "contradictory":
            raw["usage"]["output_tokens"] = 0
        return _wire_result("openai", request, raw)


@pytest.mark.parametrize("receipt", ["consistent", "contradictory", "filter"])
def test_worker_keeps_openai_receipt_exposure_and_honors_terminal_filter(factory, tmp_path, monkeypatch, receipt):
    operator = synthetic_configuration()
    operator["models"] = {"openai": "gpt-5-mini", "anthropic": "claude-opus-4-6", "google": "gemini-4-carbon"}
    operator["fallbacks"]["synthesis"] = ["openai", "anthropic", "google"]
    operator["finish_policy"]["reserved_usd"] = "0.8"
    operator["limits"]["per_run_usd"] = "3"
    for name, pricing in operator["pricing"].items():
        pricing.update(input_usd_per_million="1", output_usd_per_million="10", billable_output_bound_tokens=24_576)
        operator["capabilities"][name]["context_window_tokens"] = 400_000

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

    sends = []
    drain(factory, {name: _SynthesisReceipt(name, config, receipt, sends) for name in operator["models"]})

    with factory() as session:
        run = session.get(Run, run_id)
        step = session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "synthesis")).one()
        attempts = list(session.scalars(select(Attempt).where(Attempt.step_id == step.id).order_by(Attempt.authorized_at)))
        assert sends[0] == ("openai", 16_384, "medium")
        first = attempts[0]
        ledger = session.get(BudgetOperation, first.id)
        known_cost = Decimal("0.16394")
        if receipt == "filter":
            assert step.calls == len(sends) == len(attempts) == 1
            assert step.status == "failed" and step.error_code == "refusal"
            assert first.response_json == {
                "error_code": "refusal", "incomplete_reason": "content_filter",
                "requested_model": "gpt-5-mini", "reported_model": None,
                "reasoning_tokens": 16_384, "provider_request_id": None,
                "provider_response_id": None, "provider_request_id_source": None,
            }
            assert first.usage_certainty == "reported"
            assert ledger.status == "settled" and Decimal(ledger.settled_usd) == known_cost
            assert run.status == "completed_with_limitations" and run.stop_reason == "synthesis_unavailable"
            assert not retryable_steps(session, run)
        else:
            assert step.calls == len(sends) == len(attempts) == 2
            assert step.status == "succeeded" and run.status == "completed"
            assert first.response_json["incomplete_reason"] == "max_output_tokens"
            assert first.response_json["token_limit"] is True
            if receipt == "contradictory":
                assert sends[1] == ("openai", 24_576, "medium")
                assert first.usage_certainty == "unknown" and first.response_json["usage"] == {}
                assert ledger.status == "unknown" and ledger.settled_usd is None
                assert operations_exposure([ledger]) == Decimal(ledger.reserved_usd) > known_cost
                report = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one()
                assert report.content["usage"]["unknown_operation_ids"] == [first.id]
            else:
                assert sends[1] == ("openai", 16_384, "low")
                assert first.usage_certainty == "reported"
                assert ledger.status == "settled" and Decimal(ledger.settled_usd) == known_cost
