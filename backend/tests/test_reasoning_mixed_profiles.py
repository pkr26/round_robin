"""Receipt and refusal rules follow the frozen run policy in mixed portfolios."""

from dataclasses import replace
from decimal import Decimal
import json

import pytest
from sqlalchemy import select

from backend.tests.test_orchestration import drain, factory as factory, seed
from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_reasoning_truncation_retry import (
    SyntheticReasoningEndpoint, _wire_result, token_limit_response,
)
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, ReportVersion, Run, Step
from round_robin.database.services import lock_policies
from round_robin.orchestration import configuration as frozen_configuration
from round_robin.orchestration.budget import operations_exposure
from round_robin.orchestration.policies import retryable_steps
from round_robin.providers.http import request_contract_hash
from round_robin.providers.inference import INFERENCE_POLICY


class _MixedSynthesisEndpoint(SyntheticReasoningEndpoint):
    def __init__(self, provider, config, reason, synthesis_requests):
        super().__init__(provider, config, target=None, budgets=[])
        self.reason = reason
        self.synthesis_requests = synthesis_requests

    def respond(self, request):
        if self.stage == "synthesis":
            body = json.loads(request.content)
            self.synthesis_requests.append((self.provider, body))
            if len(self.synthesis_requests) == 1 and self.provider == "openai":
                receipt = token_limit_response("openai", 0)
                receipt["incomplete_details"]["reason"] = self.reason
                if self.reason == "content_filter":
                    receipt["usage"]["output_tokens"] = 10
                return _wire_result("openai", request, receipt)
        return super().respond(request)


@pytest.mark.parametrize(("reason", "legacy_contract"), [
    pytest.param("max_output_tokens", False, id="cap-retry-keeps-exposure"),
    pytest.param("content_filter", False, id="filter-ends-attempt"),
    pytest.param("content_filter", True, id="accepted-legacy-contract"),
])
def test_worker_uses_frozen_run_policy_for_older_mixed_portfolio_model(
    factory, tmp_path, monkeypatch, reason, legacy_contract,
):
    operator = synthetic_configuration()
    operator["models"] = {
        "openai": "gpt-4.1-mini",
        "anthropic": "claude-sonnet-4-6",
        "google": "gemini-4-carbon",
    }
    operator["finish_policy"].update(reserved_usd="0.8", reserved_active_seconds=190)
    operator["limits"]["per_run_usd"] = "3"
    for provider, pricing in operator["pricing"].items():
        pricing.update(input_usd_per_million="1", output_usd_per_million="10", billable_output_bound_tokens=24_576)
        operator["capabilities"][provider]["context_window_tokens"] = 400_000

    path = tmp_path / "operator.json"
    path.write_text(json.dumps(operator))
    path.chmod(0o600)
    artifacts, durability = tmp_path / "artifacts", tmp_path / "durability"
    local_settings = replace(Settings(), provider_config_file=path, paid_access_enabled=True, execution_mode="live",
                             artifact_directory=artifacts, durability_control_directory=durability)
    monkeypatch.setattr(frozen_configuration, "settings", local_settings)
    monkeypatch.setenv("ROUND_ROBIN_DURABILITY_CONTROL_DIRECTORY", str(durability))
    factory.configure(info={"artifact_directory": artifacts, "durability_control_directory": durability})
    config = run_configuration(local_settings, "live")
    assert config["funded"] and config["inference_policy"] == INFERENCE_POLICY
    assert config["request_contract_hash"] == request_contract_hash(inference=True)
    if legacy_contract:
        # Restore the contract and reservation a previously accepted run saved.
        config.pop("inference_policy")
        config["request_contract_hash"] = request_contract_hash()
        config["finish_policy"]["reserved_active_seconds"] = 190

    run_id = seed(factory, config=config)
    with factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked = False
            policy.limit_usd = "10"
            policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}

    synthesis_requests = []
    drain(factory, {
        provider: _MixedSynthesisEndpoint(provider, config, reason, synthesis_requests)
        for provider in operator["models"]
    })

    with factory() as session:
        run = session.get(Run, run_id)
        step = session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "synthesis")).one()
        attempts = session.scalars(
            select(Attempt).where(Attempt.step_id == step.id).order_by(Attempt.authorized_at)
        ).all()
        first = attempts[0]
        ledger = session.get(BudgetOperation, first.id)
        report = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one()
        usage = report.content["usage"]
        operations = session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id)).all()
        assert step.calls == len(attempts) == len(synthesis_requests)
        assert all(provider == "openai" and body["model"] == "gpt-4.1-mini"
                   and "reasoning" not in body and not body.get("stream")
                   for provider, body in synthesis_requests)
        caps = [body["max_output_tokens"] for _, body in synthesis_requests]
        assert Decimal(usage["conservative_exposure_usd"]) == operations_exposure(operations)

        if reason == "max_output_tokens":
            assert caps == [4096, 6144]
            assert run.status == "completed" and step.status == "succeeded"
            assert first.response_json["token_limit"] is True
            assert first.response_json["incomplete_reason"] == reason
            assert first.usage_certainty == "unknown"
            assert ledger.status == "unknown" and ledger.settled_usd is None
            assert operations_exposure([ledger]) == Decimal(ledger.reserved_usd) > Decimal("0.0001")
            assert attempts[1].status == "succeeded" and attempts[1].usage_certainty == "reported"
            assert usage["status"] == "unknown" and usage["actual_cost"] is None
            assert usage["unknown_operation_ids"] == [first.id]
        else:
            assert caps == [4096]
            expected_receipt = {
                "error_code": "refusal", "requested_model": "gpt-4.1-mini",
                "reported_model": None, "reasoning_tokens": 0,
                "provider_request_id": None, "provider_response_id": None,
                "provider_request_id_source": None,
            }
            if not legacy_contract:
                expected_receipt["incomplete_reason"] = reason
            assert first.response_json == expected_receipt
            assert step.status == "failed" and step.error_code == "refusal"
            assert run.status == "completed_with_limitations" and run.stop_reason == "synthesis_unavailable"
            assert retryable_steps(session, run) == []
            assert first.usage_certainty == "reported"
            assert ledger.status == "settled" and Decimal(ledger.settled_usd) == Decimal("0.0002")
            assert usage["status"] == "reported" and usage["unknown_operation_ids"] == []
