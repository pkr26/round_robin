"""Offline Gemini receipts must agree with visible content before settling cost."""

from dataclasses import replace
from decimal import Decimal
import json

import httpx
import pytest
from hypothesis import given, settings, strategies as st
from sqlalchemy import select

from backend.tests.test_orchestration import drain, factory as factory, seed
from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_reasoning_streaming import _output, _request
from backend.tests.test_reasoning_truncation_retry import SyntheticReasoningEndpoint
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, ReportVersion, Run, Step
from round_robin.database.services import lock_policies
from round_robin.orchestration import configuration as frozen_configuration
from round_robin.orchestration.budget import operations_exposure
from round_robin.providers.base import ProviderFailure
from round_robin.providers.http import HTTPProvider
from round_robin.providers.inference import INFERENCE_POLICY


_PRICES = {
    "version": "offline-receipt-prices", "input_usd_per_million": "2",
    "output_usd_per_million": "10", "billable_output_bound_tokens": 32_768,
    "reasoning_exposure_bounded": True,
}
_THOUGHT = "synthetic-thought-must-stay-private"
_MALFORMED_TRAILER = b'data: {"usageMetadata":{"synthetic-private-trailer":}}\n\n'


def _receipt(prompt, thoughts, visible):
    counts = {"promptTokenCount": prompt, "thoughtsTokenCount": thoughts,
              "totalTokenCount": prompt + thoughts + (visible or 0)}
    if visible is not None:
        counts["candidatesTokenCount"] = visible
    return counts


def _complete(text, counts):
    return {
        "responseId": "offline-receipt",
        "candidates": [{"finishReason": "STOP", "content": {"parts": [
            {"thought": True, "text": _THOUGHT}, {"text": text},
        ]}}],
        "usageMetadata": counts,
    }


def _frame(envelope):
    return b"data: " + json.dumps(envelope, ensure_ascii=False).encode() + b"\n\n"


def _sse(content):
    return httpx.Response(200, content=content, headers={"content-type": "text/event-stream"})


def _offline_adapter(response, calls):
    def send(request):
        calls.append(request.url.path)
        return response

    return HTTPProvider(
        "google", {
            "mode": "live", "funded": True, "inference_policy": INFERENCE_POLICY,
            "models": {"google": "gemini-4-carbon"},
            "capabilities": {"google": {"structured_text": True}},
            "pricing": {"google": _PRICES},
        },
        transport=httpx.MockTransport(send), api_key="synthetic-receipt-key",
    )


def _generate(envelope, stream, calls):
    response = _sse(_frame(envelope)) if stream else httpx.Response(200, json=envelope)
    request = _request() if stream else replace(_request(), stream=False, timeout_seconds=90)
    return _offline_adapter(response, calls).generate(request)


@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
@pytest.mark.parametrize("candidate_count", ["complete", "zero", "omitted"])
@settings(max_examples=12, deadline=None)
@given(prompt=st.integers(1, 1_000), thoughts=st.integers(0, 1_000), visible=st.integers(1, 1_000))
def test_nonempty_gemini_output_requires_a_positive_visible_token_receipt(stream, candidate_count, prompt, thoughts, visible):
    count = {"complete": visible, "zero": 0, "omitted": None}[candidate_count]
    output = _output()
    text = output.model_dump_json()
    calls = []
    result = _generate(_complete(text, _receipt(prompt, thoughts, count)), stream, calls)

    expected = Decimal(2 * prompt + 10 * (visible + thoughts)) / 1_000_000 if candidate_count == "complete" else None
    assert result.cost_usd == expected
    assert result.output == output and result.raw_text == text
    assert result.provider_request_id == "offline-receipt"
    assert len(calls) == 1


@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
def test_thought_only_gemini_truncation_can_settle_without_visible_tokens(stream):
    response = _complete("", _receipt(130, 315, None))
    response["candidates"][0]["finishReason"] = "MAX_TOKENS"
    calls = []

    with pytest.raises(ProviderFailure) as failure:
        _generate(response, stream, calls)

    assert failure.value.token_limit
    assert failure.value.cost_usd == Decimal("0.00341")
    assert failure.value.usage == {"output_tokens": 315, "reasoning_tokens": 315}
    assert len(calls) == 1


@pytest.mark.parametrize("candidate_state", ["missing_terminal", "conflicting_terminal", "invalid_output"])
def test_gemini_stream_requires_a_valid_uncontradicted_terminal(candidate_state):
    response = _complete(_output().model_dump_json(), _receipt(130, 315, 85))
    candidate = response["candidates"][0]
    expected_failure = "malformed_response"
    suffix = b""
    if candidate_state == "missing_terminal":
        candidate.pop("finishReason")
        suffix = _MALFORMED_TRAILER
    elif candidate_state == "conflicting_terminal":
        suffix = _frame({"candidates": [{"finishReason": "SAFETY"}]})
    else:
        candidate["content"]["parts"][-1]["text"] = "This is not the structured report."
        expected_failure = "schema_invalid"

    calls = []
    adapter = _offline_adapter(_sse(_frame(response) + suffix), calls)
    with pytest.raises(ProviderFailure, match=expected_failure):
        adapter.generate(_request())
    assert len(calls) == 1


class _GeminiAuditReceipt(SyntheticReasoningEndpoint):
    def __init__(self, configuration, receipt_problem):
        super().__init__("google", configuration, target=None, budgets=[])
        self.receipt_problem = receipt_problem
        self.wire_audits = []

    def respond(self, request):
        if self.stage != "audit":
            return super().respond(request)
        self.wire_audits.append(request.url.path)
        visible_count = 0 if self.receipt_problem == "zero_visible" else 85
        envelope = _complete(json.dumps(self.answer, ensure_ascii=False), _receipt(130, 315, visible_count))
        suffix = _MALFORMED_TRAILER if self.receipt_problem == "malformed_trailer" else b""
        return _sse(_frame(envelope) + suffix)


@pytest.mark.parametrize("receipt_problem", ["zero_visible", "malformed_trailer"])
def test_worker_keeps_gemini_audit_and_conservative_exposure_after_untrusted_receipt(
    factory, tmp_path, monkeypatch, receipt_problem,
):
    config = synthetic_configuration()
    config["models"] = {"openai": "gpt-5-mini", "anthropic": "claude-opus-4-6", "google": "gemini-4-carbon"}
    config["fallbacks"]["audit"] = ["google", "openai"]
    config["finish_policy"]["reserved_usd"] = "1"
    config["limits"]["per_run_usd"] = "5"
    for name, pricing in config["pricing"].items():
        pricing.update(_PRICES)
        config["capabilities"][name]["context_window_tokens"] = 400_000

    config_path = tmp_path / "operator.json"
    config_path.write_text(json.dumps(config))
    config_path.chmod(0o600)
    artifact_dir = tmp_path / "artifacts"
    operator = replace(Settings(), provider_config_file=config_path, paid_access_enabled=True, execution_mode="live", artifact_directory=artifact_dir)
    monkeypatch.setattr(frozen_configuration, "settings", operator)
    monkeypatch.setenv("ROUND_ROBIN_DURABILITY_CONTROL_DIRECTORY", str(tmp_path / "durability"))
    factory.configure(info={"artifact_directory": artifact_dir})
    configuration = run_configuration(operator, "live")
    run_id = seed(factory, config=configuration)
    with factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked = False
            policy.limit_usd = "10"
            policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}

    gemini = _GeminiAuditReceipt(configuration, receipt_problem)
    adapters = {name: SyntheticReasoningEndpoint(name, configuration, target=None, budgets=[])
                for name in ("openai", "anthropic")}
    drain(factory, {**adapters, "google": gemini})

    with factory() as session:
        (audit,) = session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "audit"))
        assert audit.provider == "google"
        assert audit.calls == len(gemini.wire_audits) == 1
        assert audit.status == "succeeded" and audit.result_json["output"]["audit_passed"]
        (attempt,) = session.scalars(select(Attempt).where(Attempt.step_id == audit.id))
        assert attempt.status == "succeeded" and attempt.usage_certainty == "unknown"
        ledger = session.get(BudgetOperation, attempt.id)
        assert ledger.status == "unknown" and ledger.settled_usd is None
        assert operations_exposure([ledger]) == Decimal(attempt.reserved_usd) > 0

        assert session.get(Run, run_id).status == "completed"
        (report,) = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id))
        usage = report.content["usage"]
        assert usage["status"] == "unknown" and usage["actual_cost"] is None
        assert usage["unknown_operation_ids"] == [attempt.id]
        assert Decimal(usage["conservative_exposure_usd"]) >= Decimal(ledger.reserved_usd)
        persisted = json.dumps([audit.result_json, attempt.response_json, report.content])
        assert _THOUGHT not in persisted and "synthetic-private-trailer" not in persisted
