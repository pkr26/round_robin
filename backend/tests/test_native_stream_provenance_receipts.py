"""Independent portable stream-loss receipts, with native operator setup in env.

Run with the supplied synthetic operator JSON exposed through the normal
ROUND_ROBIN_PROVIDER_CONFIG_FILE and ROUND_ROBIN_PAID_ACCESS settings.
No production function or verifier is replaced.
"""
from dataclasses import replace
from decimal import Decimal
import json
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from backend.tests.test_orchestration import drain
from backend.tests.test_providers import configuration, output, packet, response_for
from backend.tests.test_reasoning_truncation_retry import _wire_result
from round_robin.api.preflight import run_configuration
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Event, ReportVersion, Run, Step
from round_robin.database.services import lock_policies
from round_robin.fixtures import sample_brief
from round_robin.providers.http import HTTPProvider
from round_robin.providers.simulated import SimulatedProvider
from round_robin.reports.exports import render_saved_report
from round_robin.reports.read_adapters import read_runtime_report
from round_robin.worker.tasks import execute_step

PRIVATE = "private-thought-never-persist-7b9e"
MODEL = "owned-google-served-7b9e"
RESPONSE = "owned-google-response-7b9e"
REQUEST = "owned-google-request-7b9e"

def frames(rows):
    return b"\xef\xbb\xbf" + b"".join(b": heartbeat\r\n" + b"data: " + json.dumps(row).encode() + b"\r\n\r\n" for row in rows)

def receipt_rows(answer, count, order):
    text = json.dumps(answer)
    prefix = {"responseId": RESPONSE, "modelVersion": MODEL,
              "candidates": [{"index": 0, "content": {"parts": [
                  {"text": PRIVATE, "thought": True}, {"text": text[:29]}]}}]}
    if count is not None:
        prefix["usageMetadata"] = {"thoughtsTokenCount": count}
    own = {"responseId": RESPONSE, "usageMetadata": {"thoughtsTokenCount": count}} if count is not None else {"responseId": RESPONSE}
    foreign = {"responseId": "foreign-7b9e", "modelVersion": "foreign-model-7b9e",
               "usageMetadata": {"thoughtsTokenCount": False}}
    terminal = {"candidates": [{"index": 0, "finishReason": "STOP", "content": {"parts": [{"text": text[29:]}]}}]}
    middle = [foreign, own] if order == "foreign-first" else [own, foreign]
    return [prefix, *middle, terminal]

class LostBody(httpx.SyncByteStream):
    def __init__(self, rows, events, fault):
        self.data, self.events, self.fault = frames(rows), events, fault
    def __iter__(self):
        for offset in range(0, len(self.data), 3):
            yield self.data[offset:offset + 3]
        self.events.append("loss")
        if self.fault == "read":
            raise httpx.ReadError("owned synthetic read loss")
        yield b"data: {bad}\r\n\r\n"
    def close(self):
        self.events.append("closed")


@pytest.mark.usefixtures("native_stream_operator")
@pytest.mark.parametrize("count,order,fault", [
    (0, "foreign-first", "read"),
    (13, "own-first", "malformed"),
    (None, "foreign-first", "read"),
])
def test_owned_native_stream_loss_receipt_snapshot_privacy_and_no_resend(tmp_path, count, order, fault):
    settings = Settings()
    config = run_configuration(settings, "live")
    assert config["funded"] and config["operator_configuration_hash"]
    app = create_app(f"sqlite:///{tmp_path / 'owned.sqlite'}", settings=settings, initialize=True)
    sends, stream_events = [], []

    class Endpoint(HTTPProvider):
        def __init__(self, provider):
            super().__init__(provider, config, transport=httpx.MockTransport(self.respond), api_key="synthetic-owned")
            self.simulator = SimulatedProvider(provider)
        def generate(self, request):
            self.active = request
            self.answer = self.simulator.generate(request).output.model_dump(mode="json")
            return super().generate(request)
        def respond(self, request):
            sends.append((self.provider, self.active.stage, self.active.step_id))
            if (self.provider, self.active.stage) == ("google", "audit"):
                assert self.active.stream and request.url.path.endswith(":streamGenerateContent")
                with app.state.session_factory() as session:
                    step = session.get(Step, self.active.step_id)
                    attempt = session.scalar(select(Attempt).where(Attempt.step_id == step.id))
                    operation = session.get(BudgetOperation, attempt.id)
                    assert step.status == attempt.status == "authorized" and operation.status == "reserved"
                return httpx.Response(200, headers={"request-id": REQUEST}, stream=LostBody(receipt_rows(self.answer, count, order), stream_events, fault))
            raw = response_for(self.provider, self.answer)
            raw["modelVersion" if self.provider == "google" else "model"] = self.provider + "-other-served"
            return _wire_result(self.provider, request, raw)

    registry = {provider: Endpoint(provider) for provider in ("openai", "anthropic", "google")}
    try:
        with TestClient(app) as client:
            meeting = client.post("/api/meetings", json={"command_id": str(uuid4()), "brief": sample_brief().model_dump(mode="json")}).json()
            with app.state.session_factory.begin() as session:
                for policy in lock_policies(session, "owner_local"):
                    policy.spending_locked = False
                    policy.limit_usd = "10"
                    policy.metadata_json = {**policy.metadata_json, "daily_usd": "10", "monthly_usd": "50"}
            quote_response = client.post(f"/api/meetings/{meeting['id']}/preflight", json={"command_id": str(uuid4()), "expected_draft_revision": 1, "mode": "live"})
            assert quote_response.status_code == 200, quote_response.text
            quote = quote_response.json()
            assert quote["blockers"] == [] and quote["paid_access_enabled"]
            started = client.post(f"/api/meetings/{meeting['id']}/runs", json={"command_id": str(uuid4()), "preflight_id": quote["id"], "expected_draft_revision": 1})
            assert started.status_code < 300, started.text
            run_id = started.json()["id"]
            drain(app.state.session_factory, registry, ceiling=40)
            factory = app.state.session_factory
            with factory() as session:
                run = session.get(Run, run_id)
                assert run.status == "completed", (run.status, run.stop_reason, sends)
                step = session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "audit")).one()
                assert step.provider == "google" and step.status == "succeeded" and step.calls == 1
                attempt = session.scalars(select(Attempt).where(Attempt.step_id == step.id)).one()
                operation = session.get(BudgetOperation, attempt.id)
                assert attempt.status == "succeeded" and attempt.usage_certainty == "unknown"
                assert operation.status == "unknown" and operation.settled_usd is None and Decimal(operation.reserved_usd) > 0
                assert step.result_json == attempt.response_json
                receipt = attempt.response_json
                assert receipt["reported_model"] == receipt["actual_model"] == MODEL
                assert receipt["requested_model"] == attempt.configuration["model"] == config["models"]["google"]
                assert receipt["reasoning_tokens"] == count and receipt["usage"] == {} and attempt.settled_usd is None
                assert receipt["provider_response_id"] == RESPONSE and receipt["provider_request_id"] == attempt.provider_request_id == REQUEST
                assert receipt["provider_request_id_source"] == "request-id"
                all_steps = list(session.scalars(select(Step).where(Step.run_id == run_id)))
                all_attempts = list(session.scalars(select(Attempt).where(Attempt.run_id == run_id)))
                assert len(all_steps) == len(all_attempts) == len(sends) == 6
                for saved_step in all_steps:
                    saved_attempt = next(item for item in all_attempts if item.step_id == saved_step.id)
                    assert saved_step.result_json == saved_attempt.response_json
                    expected_model = MODEL if saved_step.stage == "audit" else saved_step.provider + "-other-served"
                    assert saved_attempt.response_json["actual_model"] == saved_attempt.response_json["reported_model"] == expected_model
                    assert saved_attempt.response_json["requested_model"] == saved_attempt.configuration["model"] == config["models"][saved_step.provider]
                row = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one()
                saved_report = json.loads(json.dumps(row.content))
                coverage = next(item for item in saved_report["coverage"] if item["role"] == "audit")
                assert coverage["provenance"]["reasoning_tokens"] == count
                assert coverage["provenance"]["reported_model"] == MODEL
                assert saved_report["usage"]["status"] == "unknown" and attempt.id in saved_report["usage"]["unknown_operation_ids"]
                step_id, report_id = step.id, row.id
                def counts():
                    return [session.scalar(select(func.count()).select_from(model).where(model.run_id == run_id)) for model in (Attempt, BudgetOperation, Event)]
                before_counts = counts()
                persisted = json.dumps([receipt, row.content, [event.payload for event in session.scalars(select(Event).where(Event.run_id == run_id))]])
                assert PRIVATE not in persisted
            before_sends = list(sends)
            assert execute_step(step_id, session_factory=factory, adapter_registry=registry) == {"status": "settled"}
            assert sends == before_sends and sum(stage == "audit" for _, stage, _ in sends) == 1
            assert stream_events == ["loss", "closed"]
            with factory.begin() as session:
                after_counts = [session.scalar(select(func.count()).select_from(model).where(model.run_id == run_id)) for model in (Attempt, BudgetOperation, Event)]
                assert after_counts == before_counts
                step = session.get(Step, step_id)
                attempt = session.scalars(select(Attempt).where(Attempt.step_id == step_id)).one()
                step.result_json = {**step.result_json, "reported_model": "later-source-edit", "reasoning_tokens": 999}
                attempt.response_json = {**attempt.response_json, "reported_model": "later-source-edit", "reasoning_tokens": 999}
                reread = read_runtime_report(session, session.get(ReportVersion, report_id))
                assert reread["coverage"] == saved_report["coverage"]
            for format in ("json", "markdown"):
                exported, _ = render_saved_report(reread, format, title="Owned receipt")
                assert PRIVATE.encode() not in exported and b"later-source-edit" not in exported
            assert PRIVATE not in started.text and PRIVATE not in quote_response.text
    finally:
        app.state.engine.dispose()


@pytest.fixture(scope="function")
def native_stream_operator(tmp_path, monkeypatch):
    """Supply a fresh synthetic operator through normal per-test settings."""
    import os
    from backend.tests.test_provider_configuration import synthetic_configuration
    import round_robin.orchestration.configuration as dispatch_configuration

    operator = synthetic_configuration()
    operator["models"] = {"openai": "gpt-5-mini", "anthropic": "claude-opus-4-6", "google": "gemini-2.5-flash-lite"}
    for provider in operator["models"]:
        operator["capabilities"][provider]["context_window_tokens"] = 400000
        operator["pricing"][provider]["billable_output_bound_tokens"] = 24576
        operator["pricing"][provider]["input_usd_per_million"] = "1"
        operator["pricing"][provider]["output_usd_per_million"] = "10"
    operator["limits"]["per_run_usd"] = "5"
    operator["finish_policy"]["reserved_usd"] = "1"
    operator["fallbacks"]["audit"] = ["google", "openai", "anthropic"]
    operator["fallbacks"]["synthesis"] = ["google", "openai", "anthropic"]
    path = tmp_path / "synthetic-native-operator.json"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(operator, stream)
    assert path.stat().st_mode & 0o777 == 0o600
    environment = {
        "ROUND_ROBIN_PROVIDER_CONFIG_FILE": str(path),
        "ROUND_ROBIN_EXECUTION_MODE": "live",
        "ROUND_ROBIN_PAID_ACCESS": "1",
        "ROUND_ROBIN_ARTIFACT_DIRECTORY": str(tmp_path / "artifacts"),
        "ROUND_ROBIN_DURABILITY_CONTROL_DIRECTORY": str(tmp_path / "durability"),
    }
    previous_environment = {name: os.environ.get(name) for name in environment}
    previous_settings = dispatch_configuration.settings
    real_verifier = dispatch_configuration.verify_frozen_configuration
    with monkeypatch.context() as scoped:
        for name, value in environment.items():
            scoped.setenv(name, value)
        settings = Settings()
        assert settings.paid_access_enabled and settings.provider_config_file == path
        assert Settings() == settings
        scoped.setattr(dispatch_configuration, "settings", settings)
        assert dispatch_configuration.settings is settings
        assert dispatch_configuration.verify_frozen_configuration is real_verifier
        yield settings
    assert dispatch_configuration.settings is previous_settings
    assert dispatch_configuration.verify_frozen_configuration is real_verifier
    assert {name: os.environ.get(name) for name in environment} == previous_environment
