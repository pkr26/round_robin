"""Provider stops preserve paid receipts and use bounded, explicit recovery."""

from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
import string
from tempfile import TemporaryDirectory

import httpx
import pytest
from hypothesis import Phase, given, settings, strategies as st
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from backend.tests.test_orchestration import drain, factory as factory, seed
from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_providers import configuration, packet, response_for
from backend.tests.test_reasoning_streaming import _FragmentedSSE
from backend.tests.test_reasoning_truncation_retry import (
    SyntheticReasoningEndpoint, makes_room, output_budget, token_limit_response,
)
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, Base, BudgetOperation, Event, ReportVersion, Run, Step
from round_robin.database.services import lock_policies
from round_robin.orchestration import configuration as frozen_configuration
from round_robin.orchestration.budget import operations_exposure
from round_robin.orchestration.policies import retryable_steps
from round_robin.providers.base import ProviderFailure
from round_robin.providers.http import HTTPProvider
from round_robin.providers.inference import INFERENCE_POLICY
from round_robin.worker.tasks import execute_step


PROVIDERS = ("openai", "anthropic", "google")
MODELS = {"openai": "gpt-5-mini", "anthropic": "claude-opus-4-6", "google": "gemini-4-carbon"}
RECEIPT_ID = "offline-stop-receipt"
STOP_COST = Decimal("0.0007")


def _stop_response(provider, reason, content="empty"):
    raw = response_for(provider)
    raw["responseId" if provider == "google" else "id"] = RECEIPT_ID
    if provider == "openai":
        if reason == "refusal":
            raw["output"] = [{"type": "message", "content": [{"type": "refusal", "refusal": "Declined."}]}]
        else:
            raw.update(status="incomplete", incomplete_details={"reason": reason})
            if content != "present":
                raw["output"] = []
            if content == "missing":
                raw.pop("output", None)
    elif provider == "anthropic":
        raw["stop_reason"] = reason
        if content != "present":
            raw["content"] = []
        if content == "missing":
            raw.pop("content", None)
    else:
        candidate = raw["candidates"][0]
        candidate["finishReason"] = reason
        raw["usageMetadata"]["candidatesTokenCount"] = 50
        if content != "present":
            candidate.pop("content", None)
    return raw


def _response(provider, request, raw):
    """Render complete vendor events and fragment their bytes at the transport."""
    body = json.loads(request.content)
    streaming = body.get("stream") or request.url.path.endswith(":streamGenerateContent")
    headers = {"x-request-id": RECEIPT_ID}
    if provider == "google":
        usage = raw["usageMetadata"]
        usage.setdefault("candidatesTokenCount", usage["totalTokenCount"] - usage["promptTokenCount"])
    if not streaming:
        return httpx.Response(200, headers=headers, json=raw)
    if provider == "openai":
        events = [{"type": f"response.{raw['status']}", "response": raw}]
    elif provider == "anthropic":
        usage = raw["usage"]
        events = [{"type": "message_start", "message": {
            "id": raw.get("id"), "usage": {"input_tokens": usage["input_tokens"]},
        }}]
        for index, block in enumerate(raw.get("content", [])):
            events.extend([
                {"type": "content_block_start", "index": index, "content_block": block},
                {"type": "content_block_stop", "index": index},
            ])
        events.extend([
            {"type": "message_delta", "delta": {"stop_reason": raw["stop_reason"]}, "usage": usage},
            {"type": "message_stop"},
        ])
    else:
        events = [raw]
    return httpx.Response(200, headers={**headers, "content-type": "text/event-stream"},
                          stream=_FragmentedSSE(events))


def _adapter(provider, raw, *, profiled, stream):
    config = configuration(provider)
    config["pricing"][provider]["billable_output_bound_tokens"] = 65_536
    config["capabilities"][provider]["context_window_tokens"] = 400_000
    if profiled or stream:
        config["models"][provider] = MODELS[provider]
    if profiled:
        config["inference_policy"] = INFERENCE_POLICY
    sent = []

    def send(request):
        sent.append(request)
        return _response(provider, request, raw)

    adapter = HTTPProvider(provider, config, api_key="offline-stop-key", transport=httpx.MockTransport(send))
    # Streaming requires an explicit supported effort; legacy accounting is
    # still exercised by omitting the frozen inference policy.
    request = replace(packet("synthesis"), stream=stream,
                      reasoning_effort="medium" if profiled or stream else None)
    return adapter, request, sent


@pytest.mark.parametrize("profiled", [False, True], ids=["legacy", "profiled"])
@pytest.mark.parametrize("stream", [False, True], ids=["json", "fragmented-sse"])
@pytest.mark.parametrize(("provider", "reason", "code"), [
    ("openai", "content_filter", "refusal"),
    ("openai", "refusal", "refusal"),
    ("anthropic", "refusal", "refusal"),
    ("anthropic", "model_context_window_exceeded", "context_limit"),
    ("anthropic", "pause_turn", "provider_rejected_request"),
    ("anthropic", "tool_use", "provider_rejected_request"),
    ("google", "SAFETY", "refusal"),
    ("google", "RECITATION", "refusal"),
    ("google", "BLOCKLIST", "refusal"),
    ("google", "PROHIBITED_CONTENT", "refusal"),
    ("google", "SPII", "refusal"),
    ("google", "ESCALATION", "refusal"),
    ("google", "PUP_LIMITED_DISABLED", "authentication"),
    ("google", "LANGUAGE", "provider_rejected_request"),
    ("google", "OTHER", "provider_rejected_request"),
    ("google", "MALFORMED_RESPONSE", "provider_rejected_request"),
])
def test_terminal_provider_stop_keeps_its_receipt_without_retry(provider, reason, code, profiled, stream):
    adapter, request, sent = _adapter(provider, _stop_response(provider, reason), profiled=profiled, stream=stream)

    with pytest.raises(ProviderFailure) as caught:
        adapter.generate(request)

    failure = caught.value
    assert failure.code == code
    assert not failure.retryable and not failure.token_limit
    assert failure.may_have_sent and failure.cost_usd == STOP_COST
    assert failure.provider_request_id == RECEIPT_ID
    assert len(sent) == 1


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("profiled", [False, True], ids=["legacy", "profiled"])
@pytest.mark.parametrize("stream", [False, True], ids=["json", "fragmented-sse"])
@settings(max_examples=10, deadline=None)
@given(suffix=st.text(alphabet=string.ascii_letters + string.digits + "_-", min_size=1, max_size=40),
       content=st.sampled_from(["present", "empty", "missing"]))
def test_unrecognized_stop_never_authorizes_a_truncation_retry(provider, profiled, stream, suffix, content):
    reason = "offline-private-stop-" + suffix
    adapter, request, sent = _adapter(provider, _stop_response(provider, reason, content),
                                     profiled=profiled, stream=stream)

    with pytest.raises(ProviderFailure) as caught:
        adapter.generate(request)

    failure = caught.value
    assert failure.code == "provider_rejected_request"
    assert not failure.retryable and not failure.token_limit
    assert failure.cost_usd == STOP_COST and failure.provider_request_id == RECEIPT_ID
    assert reason not in str(failure) and failure.raw_text is None
    assert len(sent) == 1


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("profiled", [False, True], ids=["legacy", "profiled"])
@pytest.mark.parametrize("stream", [False, True], ids=["json", "fragmented-sse"])
def test_true_output_cap_stop_retains_retryable_receipt(provider, profiled, stream):
    adapter, request, sent = _adapter(provider, token_limit_response(provider, 2048),
                                     profiled=profiled, stream=stream)

    with pytest.raises(ProviderFailure) as caught:
        adapter.generate(request)

    failure = caught.value
    assert failure.code == "truncated" and failure.retryable and failure.token_limit
    assert failure.cost_usd == Decimal("0.02068")
    assert len(sent) == 1


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("profiled", [False, True], ids=["legacy", "profiled"])
@pytest.mark.parametrize("stream", [False, True], ids=["json", "fragmented-sse"])
def test_successful_provider_response_remains_one_scoped_send(provider, profiled, stream):
    raw = response_for(provider)
    adapter, request, sent = _adapter(provider, raw, profiled=profiled, stream=stream)
    result = adapter.generate(request)

    assert result.output.recommendation_option_id == "option_a"
    assert result.cost_usd == STOP_COST and len(sent) == 1
    assert request.max_output_tokens == output_budget(provider, json.loads(sent[0].content))[0]


@pytest.mark.parametrize("status,code", [(408, "timeout"), (409, "transient")])
def test_retryable_http_status_does_not_hide_an_adapter_resend(status, code):
    sent = []

    def send(request):
        sent.append(request)
        return httpx.Response(status, json={"error": {"message": "offline-private-transport-error"}})

    adapter = HTTPProvider("openai", configuration("openai"), api_key="offline-stop-key",
                           transport=httpx.MockTransport(send))
    with pytest.raises(ProviderFailure) as caught:
        adapter.generate(packet())

    failure = caught.value
    assert (failure.code, failure.retryable) == (code, True)
    assert failure.may_have_sent and failure.cost_usd is None
    assert "offline-private-transport-error" not in str(failure)
    assert len(sent) == 1


def _funded_run(factory, tmp_path, monkeypatch, *, profiled, moderator="openai"):
    operator = synthetic_configuration()
    if profiled:
        operator["models"] = dict(MODELS)
    operator["fallbacks"]["synthesis"] = [moderator] + [name for name in PROVIDERS if name != moderator]
    auditor = moderator if moderator != "openai" else "google"
    operator["fallbacks"]["audit"] = [auditor] + [
        name for name in ("google", "anthropic", "openai") if name != auditor
    ]
    operator["finish_policy"]["reserved_usd"] = "2"
    operator["limits"]["per_run_usd"] = "5"
    for name, pricing in operator["pricing"].items():
        pricing.update(input_usd_per_million="2", output_usd_per_million="10",
                       billable_output_bound_tokens=65_536)
        operator["capabilities"][name]["context_window_tokens"] = 400_000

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
    assert config["funded"] and config["operator_configuration_hash"]
    assert (config.get("inference_policy") == INFERENCE_POLICY) is profiled
    run_id = seed(factory, config=config)
    with factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked = False
            policy.limit_usd = "10"
            policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}
    return run_id, config


class _StoppedEndpoint(SyntheticReasoningEndpoint):
    def __init__(self, provider, config, target, sends, *, reason=None, status=None, repeat=False):
        super().__init__(provider, config, target=None, budgets=[])
        self.target = target
        self.sends = sends
        self.reason = reason
        self.status = status
        self.repeat = repeat
        self.target_calls = 0

    def respond(self, request):
        body = json.loads(request.content)
        self.sends.append((self.provider, self.stage, body))
        targeted = (self.provider, self.stage) == self.target
        if targeted:
            self.target_calls += 1
        if targeted and (self.target_calls == 1 or self.repeat):
            if self.status is not None:
                return httpx.Response(self.status, headers={"x-request-id": RECEIPT_ID},
                                      json={"error": {"message": "offline-private-transport-error"}})
            if self.reason == "token_limit":
                raw = token_limit_response(self.provider, output_budget(self.provider, body)[0])
            else:
                raw = _stop_response(self.provider, self.reason)
        else:
            raw = response_for(self.provider, self.answer)
        return _response(self.provider, request, raw)


def _run_endpoints(factory, config, *, target=None, reason=None, status=None, repeat=False):
    sends = []
    adapters = {name: _StoppedEndpoint(name, config, target, sends, reason=reason, status=status, repeat=repeat)
                for name in PROVIDERS}
    drain(factory, adapters)
    return sends, adapters


def _saved_step(session, run_id, stage, provider=None):
    query = select(Step).where(Step.run_id == run_id, Step.stage == stage)
    if provider is not None:
        query = query.where(Step.provider == provider)
    step = session.scalars(query).one()
    attempts = session.scalars(select(Attempt).where(Attempt.step_id == step.id).order_by(Attempt.authorized_at)).all()
    operations = [session.get(BudgetOperation, attempt.id) for attempt in attempts]
    assert step.calls == len(attempts) == len(operations)
    assert all(operation is not None for operation in operations)
    return step, attempts, operations


@pytest.mark.parametrize("profiled", [False, True], ids=["legacy", "profiled"])
def test_funded_success_control_completes_with_one_attempt_per_step(factory, tmp_path, monkeypatch, profiled):
    run_id, config = _funded_run(factory, tmp_path, monkeypatch, profiled=profiled)
    sends, _ = _run_endpoints(factory, config)

    with factory() as session:
        run = session.get(Run, run_id)
        steps = session.scalars(select(Step).where(Step.run_id == run_id)).all()
        attempts = session.scalars(select(Attempt).where(Attempt.run_id == run_id)).all()
        assert run.status == "completed" and run.stop_reason == "protocol_complete"
        assert len(sends) == len(attempts) == len(steps) == 6
        assert all(step.status == "succeeded" and step.calls == 1 for step in steps)
        assert all(session.get(BudgetOperation, attempt.id).status == "settled" for attempt in attempts)
        synthesis = next(step for step in steps if step.stage == "synthesis")
        audit = next(step for step in steps if step.stage == "audit")
        assert synthesis.provider != audit.provider
        report = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one()
        assert report.content["usage"]["status"] == "reported"


@pytest.mark.parametrize("profiled", [False, True], ids=["legacy", "profiled"])
@pytest.mark.parametrize(("provider", "reason", "code"), [
    ("openai", "content_filter", "refusal"),
    ("anthropic", "refusal", "refusal"),
    ("anthropic", "model_context_window_exceeded", "context_limit"),
    ("anthropic", "pause_turn", "provider_rejected_request"),
    ("google", "SPII", "refusal"),
    ("google", "ESCALATION", "refusal"),
    ("google", "LANGUAGE", "provider_rejected_request"),
    ("google", "offline-private-unsupported-stop", "provider_rejected_request"),
])
def test_funded_terminal_stop_cannot_retry_or_fall_back(factory, tmp_path, monkeypatch,
                                                      provider, reason, code, profiled):
    run_id, config = _funded_run(factory, tmp_path, monkeypatch, profiled=profiled, moderator=provider)
    stage = "synthesis" if provider == "openai" else "audit"
    sends, adapters = _run_endpoints(factory, config, target=(provider, stage), reason=reason)

    with factory() as session:
        run = session.get(Run, run_id)
        step, attempts, operations = _saved_step(session, run_id, stage)
        assert step.status == "failed" and step.error_code == code and step.calls == 1
        assert [(name, role) for name, role, _ in sends if role == stage] == [(provider, stage)]
        assert attempts[0].provider == provider and attempts[0].usage_certainty == "reported"
        assert attempts[0].response_json["error_code"] == code
        assert operations[0].status == "settled" and Decimal(operations[0].settled_usd) == STOP_COST
        assert run.status == "completed_with_limitations"
        assert run.stop_reason == ("synthesis_unavailable" if stage == "synthesis"
                                   else "independent_audit_incomplete_or_negative")
        assert retryable_steps(session, run) == []
        recovery = session.scalars(select(Event).where(
            Event.run_id == run_id, Event.event_type.in_(["step.retry_scheduled", "role.reassigned"]),
        )).all()
        assert recovery == []
        report = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one()
        assert any(row["role"] == stage and row["notes"] == code for row in report.content["coverage"])
        step_id = step.id
    execute_step(step_id, session_factory=factory, adapter_registry=adapters)
    assert len([role for _, role, _ in sends if role == stage]) == 1


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("profiled", [False, True], ids=["legacy", "profiled"])
@settings(max_examples=4, deadline=None,
          phases=(Phase.explicit, Phase.reuse, Phase.generate, Phase.target, Phase.shrink))
@given(suffix=st.text(alphabet=string.ascii_letters + string.digits + "_-", min_size=1, max_size=32))
def test_unknown_stop_cannot_enter_worker_or_manual_recovery(provider, profiled, suffix):
    # Every generated example owns its database, configuration and monkeypatches.
    # No function-scoped pytest fixture is reused between Hypothesis examples.
    with TemporaryDirectory(prefix="round-robin-stop-property-") as directory:
        path = Path(directory)
        engine = create_engine(f"sqlite:///{path / 'run.sqlite'}", connect_args={"check_same_thread": False})
        try:
            Base.metadata.create_all(engine)
            owned_factory = sessionmaker(engine, expire_on_commit=False)
            with pytest.MonkeyPatch.context() as patch:
                run_id, config = _funded_run(owned_factory, path, patch, profiled=profiled, moderator=provider)
                stage = "synthesis" if provider == "openai" else "audit"
                reason = "offline-private-stop-" + suffix
                sends, adapters = _run_endpoints(owned_factory, config, target=(provider, stage), reason=reason)
                with owned_factory() as session:
                    run = session.get(Run, run_id)
                    step, attempts, operations = _saved_step(session, run_id, stage)
                    assert step.status == "failed" and step.error_code == "provider_rejected_request"
                    assert step.calls == 1 and retryable_steps(session, run) == []
                    assert attempts[0].usage_certainty == "reported" and operations[0].status == "settled"
                    assert Decimal(operations[0].settled_usd) == STOP_COST
                    assert attempts[0].response_json == {
                        "error_code": "provider_rejected_request", "requested_model": config["models"][provider],
                        "reported_model": None, "reasoning_tokens": None,
                        "provider_request_id": RECEIPT_ID, "provider_response_id": RECEIPT_ID,
                        "provider_request_id_source": "x-request-id",
                    }
                    assert session.scalars(select(Event).where(
                        Event.run_id == run_id, Event.event_type.in_(["step.retry_scheduled", "role.reassigned"]),
                    )).all() == []
                    report = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one()
                    assert reason not in json.dumps(report.content)
                    step_id = step.id
                execute_step(step_id, session_factory=owned_factory, adapter_registry=adapters)
                assert len([role for _, role, _ in sends if role == stage]) == 1
        finally:
            engine.dispose()


@pytest.mark.parametrize("profiled", [False, True], ids=["legacy", "profiled"])
def test_account_disabled_audit_uses_one_configured_independent_fallback(factory, tmp_path, monkeypatch, profiled):
    run_id, config = _funded_run(factory, tmp_path, monkeypatch, profiled=profiled)
    sends, _ = _run_endpoints(factory, config, target=("google", "audit"), reason="PUP_LIMITED_DISABLED", repeat=True)

    with factory() as session:
        run = session.get(Run, run_id)
        audit, attempts, operations = _saved_step(session, run_id, "audit")
        synthesis = session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "synthesis")).one()
        assert [(name, stage) for name, stage, _ in sends if stage == "audit"] == [
            ("google", "audit"), ("anthropic", "audit"),
        ]
        assert audit.status == "succeeded" and audit.calls == 2
        assert [attempt.provider for attempt in attempts] == ["google", "anthropic"]
        assert attempts[0].response_json["error_code"] == "authentication"
        assert all(attempt.usage_certainty == "reported" for attempt in attempts)
        assert all(operation.status == "settled" for operation in operations)
        assert Decimal(operations[0].settled_usd) == STOP_COST
        assert audit.provider != synthesis.provider and run.status == "completed"
        reassigned = session.scalars(select(Event).where(
            Event.run_id == run_id, Event.event_type == "role.reassigned",
        )).one()
        assert reassigned.payload["original_provider"] == "google"
        assert reassigned.payload["provider"] == "anthropic" and reassigned.payload["reason"] == "authentication"


@pytest.mark.parametrize("profiled", [False, True], ids=["legacy", "profiled"])
def test_account_disabled_proposal_cannot_replace_an_independent_seat(factory, tmp_path, monkeypatch, profiled):
    run_id, config = _funded_run(factory, tmp_path, monkeypatch, profiled=profiled)
    sends, _ = _run_endpoints(factory, config, target=("google", "proposal"), reason="PUP_LIMITED_DISABLED", repeat=True)

    with factory() as session:
        proposal, attempts, operations = _saved_step(session, run_id, "proposal", "google")
        assert proposal.status == "failed" and proposal.error_code == "authentication"
        assert proposal.calls == 1 and attempts[0].usage_certainty == "reported"
        assert operations[0].status == "settled"
        assert [(name, stage) for name, stage, _ in sends if stage == "proposal"].count(("google", "proposal")) == 1
        assert session.scalars(select(Event).where(
            Event.run_id == run_id, Event.event_type == "role.reassigned",
        )).all() == []


@pytest.mark.parametrize("provider", PROVIDERS)
def test_funded_true_output_cap_still_gets_one_changed_profile_retry(factory, tmp_path, monkeypatch, provider):
    run_id, config = _funded_run(factory, tmp_path, monkeypatch, profiled=True)
    sends, _ = _run_endpoints(factory, config, target=(provider, "proposal"), reason="token_limit")
    budgets = [output_budget(name, body) for name, stage, body in sends if name == provider and stage == "proposal"]

    with factory() as session:
        run = session.get(Run, run_id)
        step, attempts, operations = _saved_step(session, run_id, "proposal", provider)
        assert step.status == "succeeded" and step.calls == len(budgets) == 2
        assert makes_room(*budgets) and all(cap <= 65_536 for cap, _ in budgets)
        assert attempts[0].response_json["error_code"] == "truncated"
        assert attempts[0].response_json["token_limit"] is True
        assert all(attempt.usage_certainty == "reported" for attempt in attempts)
        assert all(operation.status == "settled" for operation in operations)
        assert run.status == "completed"


@pytest.mark.parametrize("profiled", [False, True], ids=["legacy", "profiled"])
@pytest.mark.parametrize("status,code", [(408, "timeout"), (409, "transient")])
@pytest.mark.parametrize("repeat", [False, True], ids=["recovers", "exhausts-two-call-limit"])
def test_http_recovery_authorizes_each_send_and_keeps_first_uncertainty(factory, tmp_path, monkeypatch,
                                                                     status, code, repeat, profiled):
    run_id, config = _funded_run(factory, tmp_path, monkeypatch, profiled=profiled)
    sends, _ = _run_endpoints(factory, config, target=("openai", "intake"), status=status, repeat=repeat)

    with factory() as session:
        run = session.get(Run, run_id)
        intake, attempts, operations = _saved_step(session, run_id, "intake")
        assert len([stage for _, stage, _ in sends if stage == "intake"]) == intake.calls == 2
        assert len({attempt.id for attempt in attempts}) == 2
        first = attempts[0]
        assert first.provider == "openai" and first.response_json["error_code"] == code
        assert first.usage_certainty == "unknown" and first.settled_usd is None
        assert operations[0].status == "unknown" and operations[0].settled_usd is None
        assert operations_exposure([operations[0]]) == Decimal(operations[0].reserved_usd) > 0
        if repeat:
            assert intake.status == "failed" and intake.error_code == code
            assert run.status == "failed" and run.stop_reason == "intake_unavailable"
            assert all(operation.status == "unknown" for operation in operations)
        else:
            assert intake.status == "succeeded" and run.status == "completed"
            assert attempts[1].usage_certainty == "reported" and operations[1].status == "settled"
            report = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one()
            assert report.content["usage"]["unknown_operation_ids"] == [first.id]
            assert report.content["usage"]["actual_cost"] is None
