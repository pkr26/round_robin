"""Offline Gemini receipts must stay cumulative and tied to their response."""

from dataclasses import replace
from decimal import Decimal
import json

import pytest
from hypothesis import given, settings, strategies as st
from sqlalchemy import select

from backend.tests.test_orchestration import drain, factory as factory, seed
from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_reasoning_gemini_receipts import (
    _complete, _frame, _offline_adapter, _PRICES, _receipt, _sse,
)
from backend.tests.test_reasoning_streaming import _output, _request
from backend.tests.test_reasoning_truncation_retry import SyntheticReasoningEndpoint
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, ReportVersion, Run, Step
from round_robin.database.services import lock_policies
from round_robin.orchestration import configuration as frozen_configuration
from round_robin.orchestration.budget import operations_exposure
from round_robin.providers.base import ProviderFailure


def _stream_response(events):
    return _sse(b"".join(_frame(event) for event in events))


def _cumulative_stream(text, prompt, thoughts, visible):
    first, middle, final = thoughts
    return _stream_response([
        {"usageMetadata": _receipt(prompt, first, 1)},
        {"usageMetadata": _receipt(prompt, middle, 1)},
        _complete(text, _receipt(prompt, final, visible)),
    ])


def _trailing_receipt(text, prompt, thoughts, visible, trailer_id):
    terminal = _complete(text, None)
    del terminal["usageMetadata"]
    trailer = {"usageMetadata": _receipt(prompt, thoughts, visible)}
    if trailer_id is not None:
        trailer["responseId"] = trailer_id
    return _stream_response([terminal, trailer])


@pytest.mark.parametrize("rebounded", [False, True], ids=["increasing", "regressed-then-rebounded"])
@settings(max_examples=12, deadline=None)
@given(prompt=st.integers(1, 800), lower=st.integers(1, 400), increase=st.integers(1, 400),
       visible=st.integers(2, 400))
def test_gemini_cumulative_receipt_must_never_regress(rebounded, prompt, lower, increase, visible):
    higher = lower + increase
    thoughts = (higher, lower, higher) if rebounded else (lower, higher, higher)
    output = _output()
    response = _cumulative_stream(output.model_dump_json(), prompt, thoughts, visible)
    calls = []
    result = _offline_adapter(response, calls).generate(_request())

    expected = None if rebounded else Decimal(2 * prompt + 10 * (higher + visible)) / 1_000_000
    assert result.cost_usd == expected
    assert result.output == output and result.provider_request_id == "offline-receipt"
    assert len(calls) == 1


@pytest.mark.parametrize("trailer_id", ["offline-receipt", None, "different-response"],
                         ids=["matching-id", "omitted-id", "conflicting-id"])
@settings(max_examples=12, deadline=None)
@given(prompt=st.integers(1, 800), thoughts=st.integers(0, 800), visible=st.integers(1, 400))
def test_gemini_usage_trailer_must_belong_to_the_completed_response(trailer_id, prompt, thoughts, visible):
    output = _output()
    response = _trailing_receipt(output.model_dump_json(), prompt, thoughts, visible, trailer_id)
    calls = []
    result = _offline_adapter(response, calls).generate(_request())

    expected = Decimal(2 * prompt + 10 * (thoughts + visible)) / 1_000_000
    assert result.cost_usd == (None if trailer_id == "different-response" else expected)
    assert result.output == output and result.provider_request_id == "offline-receipt"
    assert len(calls) == 1


def test_gemini_still_rejects_conflicting_content_after_terminal():
    terminal = _complete(_output().model_dump_json(), _receipt(130, 400, 85))
    conflicting = {"responseId": "different-response", "candidates": [{"finishReason": "SAFETY"}]}
    calls = []
    adapter = _offline_adapter(_stream_response([terminal, conflicting]), calls)

    with pytest.raises(ProviderFailure, match="malformed_response"):
        adapter.generate(_request())

    assert len(calls) == 1


class _GeminiAuditWithContradictoryReceipt(SyntheticReasoningEndpoint):
    def __init__(self, configuration, receipt_problem):
        super().__init__("google", configuration, target=None, budgets=[])
        self.receipt_problem = receipt_problem
        self.audit_sends = []

    def respond(self, request):
        if self.stage != "audit":
            return super().respond(request)
        self.audit_sends.append(request.url.path)
        content = json.dumps(self.answer, ensure_ascii=False)
        if self.receipt_problem == "rebounded":
            return _cumulative_stream(content, 130, (400, 10, 400), 85)
        return _trailing_receipt(content, 130, 2, 85, "different-response")


@pytest.mark.parametrize("receipt_problem", ["rebounded", "foreign_trailer"])
def test_worker_keeps_gemini_audit_and_exposure_when_stream_accounting_conflicts(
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

    path = tmp_path / "operator.json"
    path.write_text(json.dumps(config))
    path.chmod(0o600)
    artifacts = tmp_path / "artifacts"
    durability = tmp_path / "durability"
    settings = replace(Settings(), paid_access_enabled=True, execution_mode="live", provider_config_file=path,
                       artifact_directory=artifacts, durability_control_directory=durability)
    monkeypatch.setattr(frozen_configuration, "settings", settings)
    monkeypatch.setenv("ROUND_ROBIN_DURABILITY_CONTROL_DIRECTORY", str(durability))
    factory.configure(info={"artifact_directory": artifacts, "durability_control_directory": durability})
    configuration = run_configuration(settings, "live")
    run_id = seed(factory, config=configuration)
    with factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked = False
            policy.limit_usd = "10"
            policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}

    gemini = _GeminiAuditWithContradictoryReceipt(configuration, receipt_problem)
    adapters = {name: SyntheticReasoningEndpoint(name, configuration, target=None, budgets=[])
                for name in ("openai", "anthropic")}
    drain(factory, {**adapters, "google": gemini})

    with factory() as session:
        audit = session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "audit")).one()
        assert audit.provider == "google" and audit.calls == len(gemini.audit_sends) == 1
        assert gemini.audit_sends[0].endswith(":streamGenerateContent")
        assert audit.status == "succeeded" and audit.result_json["output"]["audit_passed"]
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == audit.id)).one()
        assert attempt.provider_request_id == "offline-receipt"
        assert attempt.status == "succeeded" and attempt.usage_certainty == "unknown"
        ledger = session.get(BudgetOperation, attempt.id)
        assert ledger.status == "unknown" and ledger.settled_usd is None
        assert operations_exposure([ledger]) == Decimal(attempt.reserved_usd) > 0

        assert session.get(Run, run_id).status == "completed"
        report = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one()
        usage = report.content["usage"]
        assert usage["status"] == "unknown" and usage["actual_cost"] is None
        assert usage["unknown_operation_ids"] == [attempt.id]
        assert Decimal(usage["conservative_exposure_usd"]) >= Decimal(ledger.reserved_usd)
