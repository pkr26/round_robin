"""Profiled final calls keep one deadline from worker dispatch through HTTP."""

from dataclasses import replace
from decimal import Decimal
import json
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from backend.tests.test_orchestration import factory, seed
from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_reasoning_truncation_retry import SyntheticReasoningEndpoint
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Step
from round_robin.database.services import lock_policies
from round_robin.orchestration import configuration, controller
from round_robin.orchestration.admission import lock_work_run
from round_robin.providers import http, streaming
from round_robin.providers.inference import INFERENCE_POLICY
from round_robin.worker import tasks


class _TimedBody(httpx.SyncByteStream):
    def __init__(self, content, clock, delay):
        self.content = content
        self.clock = clock
        self.delay = delay

    def __iter__(self):
        self.clock.now += self.delay
        yield self.content


class _TimedSynthesisEndpoint(SyntheticReasoningEndpoint):
    def __init__(self, config, clock, preparation, response_delay):
        super().__init__("openai", config, target=None, budgets=[])
        self.clock = clock
        self.preparation = preparation
        self.response_delay = response_delay
        self.prepared_at = None
        self.preparing_final = False
        self.sends = []

    def generate(self, request):
        self.preparing_final = request.stage == "synthesis"
        try:
            return super().generate(request)
        finally:
            self.preparing_final = False

    def _payload(self, request):
        payload = super()._payload(request)
        # The worker quotes before authorization. Move only the post-commit
        # adapter preparation clock, during the adapter's repeated quote.
        if self.preparing_final and self.prepared_at is None:
            self.clock.now += self.preparation
            self.prepared_at = self.clock.now
        return payload

    def respond(self, request):
        if self.stage != "synthesis":
            return super().respond(request)
        self.sends.append((self.clock.now, request))
        response = super().respond(request)
        return httpx.Response(response.status_code, headers=response.headers,
                              stream=_TimedBody(response.content, self.clock, self.response_delay))


def _synthesis_step(factory, run_id, adapters):
    for _ in range(12):
        with factory.begin() as session:
            controller.advance_run(session, lock_work_run(session, run_id))
            pending = list(session.execute(select(Step.id, Step.stage).where(
                Step.run_id == run_id, Step.status == "pending",
            )))
        for step_id, stage in pending:
            if stage == "synthesis":
                return step_id
            tasks.execute_step(step_id, session_factory=factory, adapter_registry=adapters)
    pytest.fail("The funded run did not reach synthesis")


@pytest.mark.parametrize(("preparation", "response_delay", "certainty"), [
    pytest.param(149, 0, "proven_not_sent", id="send-just-inside"),
    pytest.param(150, 0, "proven_not_sent", id="no-send-at-expiry"),
    pytest.param(151, 0, "proven_not_sent", id="no-send-after-preparation"),
    pytest.param(149, 2, "proven_not_sent", id="late-body-does-not-renew-bound"),
    pytest.param(89, 0, "reported", id="useful-send-with-61-seconds"),
    pytest.param(89, 62, "unknown", id="late-body-after-useful-send-does-not-renew-bound"),
])
def test_final_wire_deadline_survives_adapter_preparation(factory, tmp_path, monkeypatch, preparation,
                                                         response_delay, certainty):
    operator = synthetic_configuration()
    operator["models"] = {"openai": "gpt-5-mini", "anthropic": "claude-sonnet-4-6", "google": "gemini-3-flash-preview"}
    operator["fallbacks"]["synthesis"] = ["openai", "anthropic", "google"]
    operator["finish_policy"]["reserved_usd"] = "0.8"
    operator["limits"]["per_run_usd"] = "3"
    for provider, pricing in operator["pricing"].items():
        pricing.update(input_usd_per_million="1", output_usd_per_million="10",
                       billable_output_bound_tokens=24_576)
        operator["capabilities"][provider]["context_window_tokens"] = 400_000
    operator_file = tmp_path / "operator.json"
    operator_file.write_text(json.dumps(operator))
    operator_file.chmod(0o600)
    artifacts, durability = tmp_path / "artifacts", tmp_path / "durability"
    settings = replace(Settings(), provider_config_file=operator_file, paid_access_enabled=True, execution_mode="live",
                       artifact_directory=artifacts, durability_control_directory=durability)
    monkeypatch.setattr(configuration, "settings", settings)
    monkeypatch.setenv("ROUND_ROBIN_DURABILITY_CONTROL_DIRECTORY", str(durability))
    factory.configure(info={"artifact_directory": artifacts, "durability_control_directory": durability})
    config = run_configuration(settings, "live")
    assert config["funded"] and config["inference_policy"] == INFERENCE_POLICY
    run_id = seed(factory, config=config)
    with factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked = False
            policy.limit_usd = "10"
            policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}

    clock = SimpleNamespace(now=1000.0)
    endpoint = _TimedSynthesisEndpoint(config, clock, preparation, response_delay)
    adapters = {"openai": endpoint, **{
        provider: SyntheticReasoningEndpoint(provider, config, target=None, budgets=[])
        for provider in ("anthropic", "google")
    }}
    step_id = _synthesis_step(factory, run_id, adapters)
    monotonic_time = SimpleNamespace(monotonic=lambda: clock.now, sleep=tasks.time.sleep)
    for module in (tasks, http, streaming):
        monkeypatch.setattr(module, "time", monotonic_time)
    outcome = tasks.execute_step(step_id, session_factory=factory, adapter_registry=adapters)
    assert outcome["status"] == "persisted"
    assert endpoint.prepared_at == 1000 + preparation
    # Response-body time exists only after a request was actually written.
    assert clock.now == endpoint.prepared_at + (response_delay if endpoint.sends else 0)

    with factory() as session:
        step = session.get(Step, step_id)
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == step_id)).one()
        operation = session.get(BudgetOperation, attempt.id)
        assert step.calls == 1 and attempt.completed_at is not None
        assert attempt.configuration["timeout_seconds"] == 150
        assert attempt.configuration["stream"] is True
        assert "deadline_monotonic" not in attempt.configuration and "deadline_monotonic" not in attempt.request_json
        assert Decimal(attempt.reserved_usd) == Decimal(operation.reserved_usd) > 0

        if certainty == "proven_not_sent":
            assert endpoint.sends == []
            assert attempt.status == "failed" and attempt.response_json == {
                "error_code": "timeout", "requested_model": operator["models"]["openai"],
                "reported_model": None, "reasoning_tokens": None,
                "provider_request_id": None, "provider_response_id": None,
                "provider_request_id_source": None,
            }
            assert operation.status == "settled" and Decimal(operation.settled_usd) == 0
        else:
            (sent_at, wire_request), = endpoint.sends
            assert sent_at == 1000 + preparation == 1089
            assert all(0 < timeout <= 150 - preparation == 61
                       for timeout in wire_request.extensions["timeout"].values())
            assert b"deadline_monotonic" not in wire_request.content
            if certainty == "reported":
                assert step.status == "succeeded" and attempt.status == "succeeded"
                assert operation.status == "settled" and Decimal(operation.settled_usd) == Decimal("0.0006")
            else:
                assert attempt.status == "unknown" and step.result_json is None
                assert operation.status == "unknown" and operation.settled_usd is None
        assert attempt.usage_certainty == certainty
