"""Offline regression for Anthropic cumulative streaming receipts."""

from dataclasses import replace
from decimal import Decimal
import json

import httpx
import pytest
from hypothesis import given, settings, strategies as st
from sqlalchemy import select

from backend.tests.test_orchestration import drain, factory as factory, seed
from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_reasoning_streaming import _adapter, _FragmentedSSE, _output, _request, _success_events
from backend.tests.test_reasoning_truncation_retry import SyntheticReasoningEndpoint
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, ReportVersion, Run, Step
from round_robin.database.services import lock_policies
from round_robin.orchestration import configuration as frozen_configuration
from round_robin.orchestration.budget import operations_exposure


@pytest.mark.parametrize("stop_with_first_receipt", [False, True], ids=["before-stop", "after-stop"])
@pytest.mark.parametrize("receipt", ["increasing", "decreasing", "recovered", "malformed_count", "malformed_receipt",
                                     "regressing_input", "regressing_cache_creation", "regressing_cache_read"])
@settings(max_examples=8, deadline=None)
@given(early=st.integers(2, 4000), increase=st.integers(1, 4000))
def test_anthropic_stream_settles_only_consistent_cumulative_usage(receipt, stop_with_first_receipt, early, increase):
    output = _output()
    events = _success_events("anthropic", output.model_dump_json())
    events[0]["message"]["usage"]["output_tokens"] = early + increase + 1
    first, final = [event for event in events if event["type"] == "message_delta"]
    if stop_with_first_receipt:
        first["delta"]["stop_reason"], final["delta"]["stop_reason"] = "end_turn", None
    first["usage"]["output_tokens"] = early
    final["usage"]["output_tokens"] = early + increase

    if receipt in {"decreasing", "recovered"}:
        final["usage"]["output_tokens"] = early - 1
        if receipt == "recovered":
            events.insert(-1, {"type": "message_delta", "delta": {}, "usage": {"output_tokens": early + increase}})
    elif receipt == "malformed_count":
        first["usage"]["output_tokens"] = str(early)
    elif receipt == "malformed_receipt":
        first["usage"] = [early]
    elif receipt.startswith("regressing_"):
        billing_field = {"regressing_input": "input_tokens", "regressing_cache_creation": "cache_creation_input_tokens",
                         "regressing_cache_read": "cache_read_input_tokens"}[receipt]
        first["usage"][billing_field] = 100 + early
        final["usage"][billing_field] = 100 if billing_field == "input_tokens" else 0

    calls = []
    result = _adapter("anthropic", events, calls).generate(_request())

    assert result.output == output
    assert result.provider_request_id == "offline_response"
    assert len(calls) == 1
    expected = Decimal(200 + 10 * (early + increase)) / 1_000_000 if receipt == "increasing" else None
    assert result.cost_usd == expected


class _AnthropicAuditReceipt(SyntheticReasoningEndpoint):
    def __init__(self, configuration):
        super().__init__("anthropic", configuration, target=None, budgets=[])
        self.wire_audits = []

    def respond(self, request):
        if self.stage != "audit":
            return super().respond(request)
        self.wire_audits.append(request)
        events = _success_events("anthropic", json.dumps(self.answer, ensure_ascii=False))
        first, final = [event for event in events if event["type"] == "message_delta"]
        first["usage"]["output_tokens"] = 5_000
        final["usage"]["output_tokens"] = 1
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_FragmentedSSE(events))


def test_worker_keeps_anthropic_audit_and_funded_exposure_after_regressing_receipt(factory, tmp_path, monkeypatch):
    config = synthetic_configuration()
    config["models"] = {"openai": "gpt-5-mini", "anthropic": "claude-opus-4-6", "google": "gemini-4-carbon"}
    config["fallbacks"]["audit"] = ["anthropic", "google", "openai"]
    for name, pricing in config["pricing"].items():
        pricing["billable_output_bound_tokens"] = 32_768
        config["capabilities"][name]["context_window_tokens"] = 400_000

    path = tmp_path / "operator.json"
    path.write_text(json.dumps(config))
    path.chmod(0o600)
    artifact_dir = tmp_path / "artifacts"
    operator = replace(Settings(), provider_config_file=path, paid_access_enabled=True, execution_mode="live", artifact_directory=artifact_dir)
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

    anthropic = _AnthropicAuditReceipt(configuration)
    adapters = {name: SyntheticReasoningEndpoint(name, configuration, target=None, budgets=[])
                for name in ("openai", "google")}
    drain(factory, {**adapters, "anthropic": anthropic})

    with factory() as session:
        audit = session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "audit")).one()
        assert audit.provider == "anthropic"
        assert audit.calls == len(anthropic.wire_audits) == 1
        assert audit.status == "succeeded" and audit.result_json["output"]["audit_passed"]
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == audit.id)).one()
        assert attempt.status == "succeeded" and attempt.usage_certainty == "unknown"
        ledger = session.get(BudgetOperation, attempt.id)
        assert ledger.status == "unknown" and ledger.settled_usd is None
        assert operations_exposure([ledger]) == Decimal(attempt.reserved_usd) > 0
        assert session.get(Run, run_id).status == "completed"
        report = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one()
        usage = report.content["usage"]
        assert usage["actual_cost"] is None and usage["unknown_operation_ids"] == [attempt.id]
        assert Decimal(usage["conservative_exposure_usd"]) >= Decimal(ledger.reserved_usd)
