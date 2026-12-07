"""Exercise reasoning truncation through the worker and vendor wire formats."""

from dataclasses import replace
import json

import httpx
import pytest
from sqlalchemy import select

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_orchestration import drain, factory as factory, seed
from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_providers import response_for
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, ReportVersion, Run, Step
from round_robin.database.services import lock_policies
from round_robin.orchestration import configuration as frozen_configuration
from round_robin.orchestration.policies import retryable_steps
from round_robin.providers.base import PROVIDERS
from round_robin.providers.http import HTTPProvider, request_contract_hash
from round_robin.providers.simulated import SimulatedProvider


def output_budget(provider, body):
    if provider == "openai":
        return body["max_output_tokens"], body.get("reasoning", {}).get("effort")
    if provider == "anthropic":
        return body["max_tokens"], body.get("output_config", {}).get("effort")
    generation = body["generationConfig"]
    thinking = generation.get("thinkingConfig", {})
    return generation["maxOutputTokens"], thinking.get("thinkingLevel", thinking.get("thinkingBudget"))


def makes_room(previous, current):
    previous_cap, previous_effort = previous
    cap, effort = current
    if cap > previous_cap:
        return True
    if type(effort) is int and type(previous_effort) is int:
        return effort < previous_effort
    levels = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
    if isinstance(effort, str) and isinstance(previous_effort, str):
        first, second = previous_effort.lower(), effort.lower()
        if first in levels and second in levels:
            return levels.index(second) < levels.index(first)
    return False


def token_limit_response(provider, cap):
    if provider == "openai":
        return {
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "output": [{"type": "reasoning", "summary": []}],
            "usage": {
                "input_tokens": 100,
                "output_tokens": cap,
                "output_tokens_details": {"reasoning_tokens": cap},
            },
        }
    if provider == "anthropic":
        return {"stop_reason": "max_tokens", "content": [], "usage": {"input_tokens": 100, "output_tokens": cap}}
    return {
        "candidates": [{"finishReason": "MAX_TOKENS", "content": {"role": "model"}}],
        "usageMetadata": {
            "promptTokenCount": 100,
            "thoughtsTokenCount": cap,
            "candidatesTokenCount": 0,
            "totalTokenCount": 100 + cap,
        },
    }


def _wire_result(provider, request, raw):
    body = json.loads(request.content)
    if provider == "google":
        # The shared synthetic success fixture reports only total and input.
        # This vendor fixture knows the rest is visible output, in either mode.
        usage = raw["usageMetadata"]
        usage.setdefault("candidatesTokenCount", usage["totalTokenCount"] - usage["promptTokenCount"])
    if not body.get("stream") and not request.url.path.endswith(":streamGenerateContent"):
        return httpx.Response(200, json=raw)
    if provider == "openai":
        events = [{"type": f"response.{raw['status']}", "response": raw}]
    elif provider == "anthropic":
        usage = raw["usage"]
        events = [{"type": "message_start", "message": {"content": [], "usage": {"input_tokens": usage["input_tokens"]}}}]
        for index, block in enumerate(raw["content"]):
            events.extend([{"type": "content_block_start", "index": index, "content_block": block},
                           {"type": "content_block_stop", "index": index}])
        events.extend([{"type": "message_delta", "delta": {"stop_reason": raw["stop_reason"]}, "usage": usage},
                       {"type": "message_stop"}])
    else:
        events = [raw]
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          content="".join(f"data: {json.dumps(event)}\n\n" for event in events))


class SyntheticReasoningEndpoint(HTTPProvider):
    def __init__(self, provider, configuration, target, budgets, *, continuation=False):
        super().__init__(provider, configuration, api_key="synthetic", transport=httpx.MockTransport(self.respond))
        self.simulator = SimulatedProvider(provider)
        self.target = target
        self.budgets = budgets
        self.continuation = continuation

    def generate(self, request):
        self.stage = request.stage
        self.answer = self.simulator.generate(request).output.model_dump(mode="json")
        return super().generate(request)

    def respond(self, request):
        body = json.loads(request.content)
        raw = response_for(self.provider, self.answer)
        if (self.provider, self.stage) == self.target:
            budget = output_budget(self.provider, body)
            self.budgets.append(budget)
            if len(self.budgets) == 1 or not makes_room(self.budgets[0], budget):
                raw = token_limit_response(self.provider, budget[0])
                if self.continuation:
                    raw["candidates"][0].update(finishReason="CONTINUATION", continuationToken="offline-continuation")
        return _wire_result(self.provider, request, raw)


def _observe_token_limit_retry(factory, tmp_path, monkeypatch, provider, stage, *, registered=False, billable=65536,
                               continuation=False, verify_diagnostics=False):
    operator = synthetic_configuration()
    operator["models"] = {"openai": "gpt-5-mini", "anthropic": "claude-opus-4-6", "google": "gemini-4-carbon"}
    if continuation:
        operator["fallbacks"]["audit"] = ["google", "openai"]
    for name in PROVIDERS:
        operator["pricing"][name].update(
            input_usd_per_million="0.10", output_usd_per_million="0.10", billable_output_bound_tokens=billable,
        )
        operator["capabilities"][name]["context_window_tokens"] = 400000
    path = tmp_path / "synthetic-operator.json"
    path.write_text(json.dumps(operator))
    path.chmod(0o600)
    settings = replace(Settings(), provider_config_file=path, paid_access_enabled=True, execution_mode="live", artifact_directory=tmp_path / "artifacts")
    monkeypatch.setattr(frozen_configuration, "settings", settings)
    configuration = run_configuration(settings, "live")
    assert configuration["funded"] and configuration["operator_configuration_hash"]
    run_id = seed(factory, config=configuration)
    with factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked = False
            policy.limit_usd = "10"
            policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}

    budgets = []
    adapters = {
        name: SyntheticReasoningEndpoint(name, configuration, (provider, stage), budgets, continuation=continuation)
        for name in PROVIDERS
    }
    drain(factory, adapters)

    with factory() as session:
        run = session.get(Run, run_id)
        step = session.scalar(select(Step).where(Step.run_id == run_id, Step.provider == provider, Step.stage == stage))
        attempts = list(session.scalars(select(Attempt).where(Attempt.step_id == step.id)))
        assert len(attempts) == len(budgets) == step.calls
        assert all(session.get(BudgetOperation, attempt.id).status == "settled" for attempt in attempts)
        if continuation:
            assert budgets == [(16384, "LOW")], (budgets, run.status, run.stop_reason)
            assert step.status == "failed" and step.error_code == "continuation_unsupported"
            assert run.stop_reason == "independent_audit_incomplete_or_negative"
            assert not retryable_steps(session, run)
            assert "offline-continuation" not in json.dumps(attempts[0].response_json)
            return
        if billable == 4096:
            assert budgets == [(4096, "low")]
            assert run.stop_reason == "intake_unavailable" and step.status == "failed"
            return
        assert len(budgets) == 2, (budgets, run.status, run.stop_reason)
        if registered and not makes_room(*budgets) and run.stop_reason == "synthesis_unavailable":
            raise AuditBehaviorFailure("prompt-context-engineering-1", "The two billed synthesis calls used the same output budget and reasoning effort")
        if verify_diagnostics:
            (receipt,) = [row.response_json for row in attempts if row.response_json.get("token_limit")]
            assert receipt.get("incomplete_reason") == "max_output_tokens"
            assert receipt["usage"] == {"output_tokens": budgets[0][0], "reasoning_tokens": budgets[0][0]}
        assert makes_room(*budgets), (budgets, run.status, run.stop_reason)
        initial, retry = budgets
        if provider == "anthropic":
            assert retry == (initial[0] * 3 // 2, initial[1])
        else:
            assert retry[0] == initial[0] and retry[1].lower() == "low"
        assert step.status == "succeeded"
        assert run.status == "completed"
        assert session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id)) is not None


@pytest.mark.audit_case("prompt-context-engineering-1")
def test_prompt_context_engineering_1(factory, tmp_path, monkeypatch):
    _observe_token_limit_retry(factory, tmp_path, monkeypatch, "openai", "synthesis", registered=True)


@pytest.mark.parametrize(("provider", "stage"), [("openai", "proposal"), ("anthropic", "proposal"), ("google", "proposal")])
def test_token_limit_retry_materially_changes_the_wire_budget(factory, tmp_path, monkeypatch, provider, stage):
    _observe_token_limit_retry(factory, tmp_path, monkeypatch, provider, stage)


def test_token_limit_does_not_repeat_at_the_lowest_effort_and_funded_cap(factory, tmp_path, monkeypatch):
    _observe_token_limit_retry(factory, tmp_path, monkeypatch, "openai", "intake", billable=4096)


@pytest.mark.parametrize("billable", [16384, 65536], ids=["at-frozen-bound", "larger-allowance"])
def test_gemini_continuation_does_not_authorize_another_audit(factory, tmp_path, monkeypatch, billable):
    _observe_token_limit_retry(factory, tmp_path, monkeypatch, "google", "audit", billable=billable, continuation=True)


def test_legacy_reasoning_model_keeps_its_saved_wire_contract(tmp_path):
    from types import SimpleNamespace
    from round_robin.orchestration.budget import BudgetDenied
    from round_robin.providers.inference import INFERENCE_POLICY, inference_settings

    # Hash of the pre-existing durable request contract on the accepted base.
    assert request_contract_hash() == "ec2f78ac9b956ab1bd4cca3328433e4651b8d7458ab1388ec902e37779b6b133"
    operator = synthetic_configuration()
    operator["models"]["openai"] = "gpt-5-mini"
    path = tmp_path / "operator.json"
    path.write_text(json.dumps(operator))
    path.chmod(0o600)
    settings = replace(Settings(), provider_config_file=path, paid_access_enabled=True)
    current = run_configuration(settings, "live")
    assert current["inference_policy"] == INFERENCE_POLICY
    assert current["request_contract_hash"] == request_contract_hash(inference=True)
    assert current["limits"]["active_seconds"] == 600
    assert current["finish_policy"]["reserved_active_seconds"] > 190
    run = SimpleNamespace(configuration=current, deployment_epoch=settings.deployment_epoch)
    assert frozen_configuration.verify_frozen_configuration(run, operator_settings=settings)

    legacy = dict(current)
    legacy.pop("inference_policy")
    legacy["request_contract_hash"] = request_contract_hash()
    legacy["finish_policy"] = {**current["finish_policy"], "reserved_active_seconds": 190}
    run.configuration = legacy
    assert frozen_configuration.verify_frozen_configuration(run, operator_settings=settings)
    knobs = inference_settings(legacy, "openai", "synthesis")
    assert knobs.max_output_tokens == 4096 and knobs.timeout_seconds == 90
    assert knobs.reasoning_effort is None and not knobs.stream
    run.configuration = {**legacy, "inference_policy": "unrecognized-contract"}
    with pytest.raises(BudgetDenied, match="frozen_request_contract_changed"):
        frozen_configuration.verify_frozen_configuration(run, operator_settings=settings)
