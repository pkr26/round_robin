"""Keep the independently verified retry, transport, and proposal invariants."""

from dataclasses import replace
from decimal import Decimal
import json
import math
from types import SimpleNamespace

import httpcore
import httpx
import pytest
from sqlalchemy import select

from backend.tests.test_orchestration import drain, factory as factory, seed
from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_providers import response_for
from backend.tests.test_reasoning_truncation_retry import (
    SyntheticReasoningEndpoint, _wire_result, output_budget, token_limit_response,
)
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Run, Step
from round_robin.database.services import lock_policies
from round_robin.orchestration import configuration
from round_robin.orchestration.policies import retryable_steps
from round_robin.providers import transport
from round_robin.providers.base import PROVIDERS, ProviderFailure
from round_robin.providers.inference import INFERENCE_POLICY


@pytest.fixture
def funded_reasoning_run(factory, tmp_path, monkeypatch):
    operator = synthetic_configuration()
    operator["models"] = {
        "openai": "gpt-6.2-sol", "anthropic": "claude-sonnet-5-5", "google": "gemini-3-pro-preview",
    }
    for provider in PROVIDERS:
        operator["pricing"][provider].update(input_usd_per_million="0.10", output_usd_per_million="0.10",
                                             billable_output_bound_tokens=65_536)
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
    return config, run_id


@pytest.mark.parametrize("errors", [
    pytest.param(("schema_invalid", "truncated"), id="schema-before-truncation"),
    pytest.param(("truncated", "schema_invalid"), id="truncation-before-schema"),
])
def test_mixed_failures_cannot_buy_a_third_synthesis(factory, funded_reasoning_run, errors):
    config, run_id = funded_reasoning_run
    synthesis_calls = []
    charge = Decimal("0.0023")

    class OrderedSynthesisFailures(SyntheticReasoningEndpoint):
        def generate(self, request):
            if request.stage != "synthesis":
                return super().generate(request)
            code = errors[min(len(synthesis_calls), len(errors) - 1)]
            synthesis_calls.append(code)
            token_limit = code == "truncated"
            usage = {"output_tokens": request.max_output_tokens, "reasoning_tokens": request.max_output_tokens}
            raise ProviderFailure(code, retryable=True, cost_usd=charge, token_limit=token_limit,
                                  usage=usage if token_limit else {})

    adapters = {
        provider: SyntheticReasoningEndpoint(provider, config, target=None, budgets=[])
        for provider in ("anthropic", "google")
    }
    adapters["openai"] = OrderedSynthesisFailures("openai", config, target=None, budgets=[])
    drain(factory, adapters)

    assert tuple(synthesis_calls) == errors
    with factory() as session:
        run = session.get(Run, run_id)
        assert run.stop_reason == "synthesis_unavailable" and not retryable_steps(session, run)
        step = session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "synthesis")).one()
        attempts = session.scalars(select(Attempt).where(Attempt.step_id == step.id).order_by(Attempt.authorized_at)).all()
        assert step.status == "failed" and step.calls == len(attempts) == 2
        assert tuple(attempt.response_json["error_code"] for attempt in attempts) == errors
        for attempt in attempts:
            operation = session.get(BudgetOperation, attempt.id)
            assert attempt.usage_certainty == "reported" and operation.status == "settled"
            assert Decimal(attempt.settled_usd) == Decimal(operation.settled_usd) == charge


def test_nested_request_write_authority_is_restored_after_inner_denial(monkeypatch):
    monkeypatch.setattr(transport, "time", SimpleNamespace(monotonic=lambda: 10.0))
    authority_checks = []

    def allow_outer():
        authority_checks.append("outer")
        return True

    def deny_inner():
        authority_checks.append("inner")
        return False

    class SyntheticSocket:
        def __init__(self, during_tls=None):
            self.during_tls = during_tls
            self.writes = []
            self.response = b"HTTP/1.1 204 No Content\r\nconnection: close\r\n\r\n"

        def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            if self.during_tls is not None:
                self.during_tls()
            return self

        def get_extra_info(self, info):
            return self if info == "socket" else None

        def settimeout(self, timeout):
            pass

        def sendall(self, data):
            self.writes.append(data)

        def read(self, max_bytes, timeout=None):
            chunk, self.response = self.response[:max_bytes], self.response[max_bytes:]
            return chunk

        def close(self):
            pass

    def send_inner():
        inner = client.build_request("POST", "https://inner.invalid", content=b"inner payload")
        transport.bind_provider_write_window(wire_transport, inner, 70, deny_inner)
        with pytest.raises(ProviderFailure, match="timeout") as failure:
            client.send(inner)
        assert failure.value.may_have_sent is False

    sockets = {"outer.invalid": SyntheticSocket(send_inner), "inner.invalid": SyntheticSocket(),
               "later.invalid": SyntheticSocket()}

    def connect_tcp(host, port, **options):
        return sockets[host]

    connection_pool = httpcore.ConnectionPool

    def open_pool(**options):
        # The nested test request needs a second connection while TLS is in progress.
        return connection_pool(**{**options, "max_connections": 2})

    monkeypatch.setattr(transport, "_addresses", lambda host, port, deadline: [host])
    monkeypatch.setattr(httpcore, "SyncBackend", lambda: SimpleNamespace(connect_tcp=connect_tcp))
    monkeypatch.setattr(httpcore, "ConnectionPool", open_pool)
    wire_transport = transport.DeadlineHTTPTransport(90)
    with httpx.Client(transport=wire_transport, trust_env=False, timeout=2) as client:
        outer = client.build_request("POST", "https://outer.invalid", content=b"outer payload")
        transport.bind_provider_write_window(wire_transport, outer, 80, allow_outer)
        assert client.send(outer).status_code == 204
        assert authority_checks[0] == "inner" and set(authority_checks[1:]) == {"outer"}
        checks_after_outer = authority_checks.copy()
        assert client.post("https://later.invalid", content=b"later payload").status_code == 204
        assert authority_checks == checks_after_outer

    assert sockets["inner.invalid"].writes == []
    assert b"".join(sockets["outer.invalid"].writes).endswith(b"\r\n\r\nouter payload")
    assert b"".join(sockets["later.invalid"].writes).endswith(b"\r\n\r\nlater payload")


class _ProposalPressureEndpoint(SyntheticReasoningEndpoint):
    def __init__(self, provider, config):
        super().__init__(provider, config, target=None, budgets=[])
        self.proposal_budgets = []

    def respond(self, request):
        if self.stage != "proposal":
            return super().respond(request)

        cap, effort = output_budget(self.provider, json.loads(request.content))
        prompt_tokens = 123
        hidden_tokens = 13_800
        visible_tokens = math.ceil(len(json.dumps(self.answer).encode("utf-8")) / 4)
        output_tokens = hidden_tokens + visible_tokens
        self.proposal_budgets.append((cap, effort, output_tokens))
        if output_tokens > cap:
            return _wire_result(self.provider, request, token_limit_response(self.provider, cap))

        raw = response_for(self.provider, self.answer)
        if self.provider == "openai":
            raw["usage"] = {"input_tokens": prompt_tokens, "output_tokens": output_tokens,
                            "output_tokens_details": {"reasoning_tokens": hidden_tokens}}
        elif self.provider == "anthropic":
            raw["usage"] = {"input_tokens": prompt_tokens, "output_tokens": output_tokens}
        else:
            raw["usageMetadata"] = {"promptTokenCount": prompt_tokens, "thoughtsTokenCount": hidden_tokens,
                                    "candidatesTokenCount": visible_tokens, "totalTokenCount": prompt_tokens + output_tokens}
        return _wire_result(self.provider, request, raw)


def test_simultaneous_proposal_reasoning_preserves_independent_quorum(factory, funded_reasoning_run):
    config, run_id = funded_reasoning_run
    adapters = {provider: _ProposalPressureEndpoint(provider, config) for provider in PROVIDERS}
    drain(factory, adapters)

    with factory() as session:
        run = session.get(Run, run_id)
        assert run.status == "completed", (run.status, run.stop_reason)
        proposals = session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal")).all()
        assert len(proposals) == len(PROVIDERS) and {step.provider for step in proposals} == set(PROVIDERS)
        for step in proposals:
            assert step.status == "succeeded" and step.calls == 1
            (cap, effort, output_tokens), = adapters[step.provider].proposal_budgets
            assert effort is not None and 13_800 < output_tokens <= cap

        attempts = session.scalars(select(Attempt).where(Attempt.run_id == run_id)).all()
        for attempt in attempts:
            operation = session.get(BudgetOperation, attempt.id)
            assert attempt.usage_certainty == "reported" and operation.status == "settled"
            assert Decimal(attempt.settled_usd) == Decimal(operation.settled_usd) > 0
