"""Offline Anthropic receipts keep unpriced TTL cache usage reserved."""

from dataclasses import replace
from decimal import Decimal
import json

import httpx
import pytest
from hypothesis import given, settings, strategies as st
from sqlalchemy import select

from backend.tests.test_orchestration import drain, factory as factory, seed
from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_providers import response_for
from backend.tests.test_reasoning_streaming import _adapter, _FragmentedSSE, _output, _request, _success_events
from backend.tests.test_reasoning_truncation_retry import SyntheticReasoningEndpoint
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, ReportVersion, Run, Step
from round_robin.database.services import lock_policies
from round_robin.orchestration import configuration as frozen_configuration
from round_robin.orchestration.budget import operations_exposure


def _cache_usage(*, short=0, long=0, flat=0):
    return {
        "cache_creation_input_tokens": flat,
        "cache_creation": {"ephemeral_5m_input_tokens": short, "ephemeral_1h_input_tokens": long},
    }


@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
@pytest.mark.parametrize("receipt", ["contradictory", "positive", "zero", "empty", "null", "shape", "count", "read"])
@settings(max_examples=8, deadline=None)
@given(tokens=st.integers(1, 4_000), long_ttl=st.booleans())
def test_anthropic_cache_ttl_breakdown_controls_receipt_settlement(stream, receipt, tokens, long_ttl):
    billed = Decimal("0.0007")
    zero = _cache_usage()
    cache = {
        "zero": zero,
        "empty": {"cache_creation_input_tokens": 0, "cache_creation": {}},
        "null": {"cache_creation_input_tokens": 0, "cache_creation": None},
        "shape": {"cache_creation_input_tokens": 0, "cache_creation": []},
        "count": _cache_usage(long=str(tokens)),
        "positive": _cache_usage(short=0 if long_ttl else tokens, long=tokens if long_ttl else 0, flat=tokens),
        "contradictory": _cache_usage(short=0 if long_ttl else tokens, long=tokens if long_ttl else 0),
        "read": {**zero, "cache_read_input_tokens": tokens},
    }[receipt]
    output = _output()
    events = _success_events("anthropic", output.model_dump_json())
    events[0]["message"]["usage"].update(cache)
    calls = []
    adapter = _adapter("anthropic", events, calls)
    request = _request()
    if not stream:
        raw = response_for("anthropic", output.model_dump(mode="json"))
        raw["id"] = "offline_response"
        raw["usage"].update(cache)

        def send(message):
            calls.append(message)
            return httpx.Response(200, json=raw)

        adapter.transport = httpx.MockTransport(send)
        request = replace(request, stream=False, timeout_seconds=90)

    result = adapter.generate(request)

    assert result.output == output and result.provider_request_id == "offline_response"
    assert len(calls) == 1
    expected = (billed + Decimal(2 * tokens) / 1_000_000 if receipt == "read"
                else billed if receipt in {"zero", "empty", "null"} else None)
    assert result.cost_usd == expected


class _AnthropicCacheAudit(SyntheticReasoningEndpoint):
    def __init__(self, configuration):
        super().__init__("anthropic", configuration, target=None, budgets=[])
        self.wire_audits = []

    def respond(self, request):
        if self.stage != "audit":
            return super().respond(request)
        self.wire_audits.append(request)
        events = _success_events("anthropic", json.dumps(self.answer, ensure_ascii=False))
        events[0]["message"]["usage"].update(_cache_usage(long=3_000))
        final = next(event for event in events if event.get("delta", {}).get("stop_reason") == "end_turn")
        final["usage"].update(_cache_usage())
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_FragmentedSSE(events))


def test_worker_keeps_anthropic_audit_and_exposure_after_contradictory_cache_snapshot(factory, tmp_path, monkeypatch):
    operator_config = synthetic_configuration()
    operator_config["models"] = {"openai": "gpt-5-mini", "anthropic": "claude-opus-4-6", "google": "gemini-4-carbon"}
    operator_config["fallbacks"]["audit"] = ["anthropic", "google", "openai"]
    operator_config["finish_policy"]["reserved_usd"] = "1"
    operator_config["limits"]["per_run_usd"] = "5"
    for name, pricing in operator_config["pricing"].items():
        pricing.update(input_usd_per_million="2", output_usd_per_million="10", billable_output_bound_tokens=32_768)
        operator_config["capabilities"][name]["context_window_tokens"] = 400_000

    path = tmp_path / "operator.json"
    path.write_text(json.dumps(operator_config))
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

    anthropic = _AnthropicCacheAudit(configuration)
    other_adapters = {name: SyntheticReasoningEndpoint(name, configuration, target=None, budgets=[])
                      for name in ("openai", "google")}
    drain(factory, {**other_adapters, "anthropic": anthropic})

    with factory() as session:
        audit = session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "audit")).one()
        assert audit.provider == "anthropic"
        assert audit.calls == len(anthropic.wire_audits) == 1
        assert audit.status == "succeeded" and audit.result_json["output"]["audit_passed"]
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == audit.id)).one()
        assert attempt.status == "succeeded" and attempt.usage_certainty == "unknown"
        assert attempt.provider_request_id == "offline_response"
        ledger = session.get(BudgetOperation, attempt.id)
        assert ledger.status == "unknown" and ledger.settled_usd is None
        assert operations_exposure([ledger]) == Decimal(attempt.reserved_usd) == Decimal(ledger.reserved_usd) > 0
        assert session.get(Run, run_id).status == "completed"
        report = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one()
        usage = report.content["usage"]
        assert usage["status"] == "unknown" and usage["actual_cost"] is None
        assert usage["unknown_operation_ids"] == [attempt.id]
        assert Decimal(usage["conservative_exposure_usd"]) >= Decimal(ledger.reserved_usd)
