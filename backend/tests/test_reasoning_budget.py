"""Per-stage reasoning effort, output caps sized for reasoning, and the truncation ladder (prompt-context-engineering-1).

The audit's fix #7 (IMPROVEMENT_PLAN 7.4; docs/adr/0007). Every adapter runs over httpx.MockTransport with a synthetic
key: nothing leaves the process. The registered check is
backend/tests/register/test_register_providers.py::test_reasoning_has_a_budget_and_a_truncated_reply_is_not_resent_unchanged;
these tests hold the rest of the acceptance: (1) request bodies per vendor and stage, (2) a truncated answer from each
vendor retried with a different body and both calls recorded, on every path that sends a step again (the automatic
retry, a moderator's fallback, an owner's manual Retry and a run frozen before per-stage limits), (4) runs frozen under
the old request contract, and the ladder's rules as properties.
"""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
from hypothesis import given, settings, strategies as st
from pydantic import ValidationError
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, Base, Event, Run, Step, utcnow
from round_robin.fixtures import sample_brief
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import BudgetDenied
from round_robin.orchestration.controller import advance_run
from round_robin.orchestration.policies import MANUAL_RETRY_CODES, retryable_steps, truncation_rung
from round_robin.providers.base import (LEGACY_OUTPUT_TOKENS, LEGACY_TIMEOUT_SECONDS, MAX_OUTPUT_TOKENS_CEILING, OUTPUT_TOKENS, REASONING_EFFORTS,
                                        REASONING_TOKENS, STAGE_REQUESTS, ProviderFailure, ProviderOutput, ProviderRequest, default_effort,
                                        stage_requests)
from round_robin.providers.http import HTTPProvider, request_contract, request_contract_hash
from round_robin.providers.simulated import SimulatedProvider
from round_robin.schemas.provider_configuration import ProviderConfiguration

from backend.tests.test_orchestration import drain, seed

pytest_plugins = ("backend.tests.test_orchestration",)

PROVIDERS = ("openai", "anthropic", "google")


def adapter_configuration(provider, *, bound=32768, efforts=None):
    capabilities = {"structured_text": True, "context_window_tokens": 400000}
    if efforts is not None:
        capabilities["reasoning_efforts"] = efforts
    return {"mode": "live", "funded": True, "models": {provider: "current-flagship"}, "anthropic_api_version": "2026-10-21",
            "capabilities": {provider: capabilities},
            "pricing": {provider: {"version": "synthetic-prices", "input_usd_per_million": "2", "output_usd_per_million": "10",
                                   "billable_output_bound_tokens": bound, "reasoning_exposure_bounded": True}}}


def answer_text(stage="proposal"):
    return json.dumps(ProviderOutput(summary="Supplied facts remain conditional.", recommendation_option_id="option_a", reference_ids=["evidence_owned"],
                                     questions=[], assumptions=[], constraints=[], audit_passed=True if stage == "audit" else None, critical_defects=[],
                                     dissent=[]).model_dump(mode="json"))


def completed(provider, text, *, reasoning=0):
    if provider == "openai":
        return {"id": "resp_ok", "status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}],
                "usage": {"input_tokens": 100, "output_tokens": 50 + reasoning, "input_tokens_details": {"cached_tokens": 0},
                          "output_tokens_details": {"reasoning_tokens": reasoning}}}
    if provider == "anthropic":
        return {"id": "msg_ok", "stop_reason": "end_turn", "content": [{"type": "text", "text": text}],
                "usage": {"input_tokens": 100, "output_tokens": 50 + reasoning, "output_tokens_details": {"thinking_tokens": reasoning}}}
    return {"responseId": "g_ok", "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": text}]}}],
            "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 50, "thoughtsTokenCount": reasoning, "totalTokenCount": 150 + reasoning}}


def exhausted(provider, cap, *, reasoning_share=1.0):
    """The vendor's documented answer when the cap ran out: reasoning took ``reasoning_share`` of the cap."""
    reasoning = int(cap * reasoning_share)
    if provider == "openai":
        return {"id": "resp_cut", "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}, "output": [{"type": "reasoning", "summary": []}],
                "usage": {"input_tokens": 6000, "output_tokens": cap, "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": reasoning}}}
    if provider == "anthropic":
        return {"id": "msg_cut", "stop_reason": "max_tokens", "content": [{"type": "thinking", "thinking": "", "signature": "x"}],
                "usage": {"input_tokens": 6000, "output_tokens": cap, "output_tokens_details": {"thinking_tokens": reasoning}}}
    return {"responseId": "g_cut", "candidates": [{"finishReason": "MAX_TOKENS", "content": {"role": "model", "parts": []}}],
            "usageMetadata": {"promptTokenCount": 6000, "candidatesTokenCount": cap - reasoning, "thoughtsTokenCount": reasoning, "totalTokenCount": 6000 + cap}}


def capture(provider, response, **configuration):
    sent = []

    def handle(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=response)

    return HTTPProvider(provider, adapter_configuration(provider, **configuration), transport=httpx.MockTransport(handle), api_key="synthetic-key"), sent


def stage_request(stage, **changes):
    """A request with the stage's frozen limits, as worker/tasks.py build_request makes it for a run started today."""
    frozen = stage_requests()["stages"][stage]
    values = {"max_output_tokens": frozen["max_output_tokens"], "timeout_seconds": frozen["timeout_seconds"], "reasoning_effort": frozen["effort"], **changes}
    return ProviderRequest("run_budget", "step_budget", stage, stage, sample_brief().model_dump(mode="json"), [], [], frozenset({"evidence_owned"}),
                           values.pop("max_output_tokens"), values.pop("timeout_seconds"), **values)


def cap_and_control(provider, body):
    if provider == "openai":
        return body["max_output_tokens"], body.get("reasoning")
    if provider == "anthropic":
        return body["max_tokens"], {"thinking": body.get("thinking"), "effort": body["output_config"].get("effort")}
    return body["generationConfig"]["maxOutputTokens"], body["generationConfig"].get("thinkingConfig")


# --- (1) the request body of every vendor and stage -------------------------------------------------------------------

@pytest.mark.parametrize("stage", list(STAGE_REQUESTS))
@pytest.mark.parametrize("provider", PROVIDERS)
def test_each_vendor_receives_its_stage_effort_and_a_cap_that_holds_the_answer_and_its_reasoning(provider, stage):
    adapter, sent = capture(provider, completed(provider, answer_text(stage)))
    adapter.generate(stage_request(stage))
    body, effort = sent[0], STAGE_REQUESTS[stage].effort
    cap, control = cap_and_control(provider, body)
    assert cap == OUTPUT_TOKENS[stage] >= STAGE_REQUESTS[stage].answer_tokens + REASONING_TOKENS[effort]
    if provider == "openai":
        assert control == {"effort": effort}
    elif provider == "anthropic":
        # Adaptive thinking with the effort inside output_config; never a thinking budget or sampling parameters.
        assert control == {"thinking": {"type": "adaptive"}, "effort": effort}
        assert body["output_config"]["format"]["type"] == "json_schema"
        assert not {"temperature", "top_p", "top_k"} & set(body) and "budget_tokens" not in json.dumps(body["thinking"])
    else:
        # The thinking level is an enum sent by name; a thinking budget is never sent alongside it.
        assert control == {"thinkingLevel": effort.upper()} and "thinkingBudget" not in json.dumps(body)
    # The effort is a request setting, never part of the packet the model reads.
    assert "reasoning_effort" not in json.dumps(body)


def test_synthesis_and_audit_caps_start_at_sixteen_thousand_tokens_and_reasoning_stages_have_room():
    assert OUTPUT_TOKENS["synthesis"] >= 16_000 and OUTPUT_TOKENS["audit"] >= 16_000
    for stage, item in STAGE_REQUESTS.items():
        assert item.effort in REASONING_EFFORTS and OUTPUT_TOKENS[stage] - item.answer_tokens >= REASONING_TOKENS[item.effort]
        assert OUTPUT_TOKENS[stage] <= MAX_OUTPUT_TOKENS_CEILING and 0 < item.timeout_seconds <= 240


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_model_declared_without_reasoning_control_gets_none(provider):
    adapter, sent = capture(provider, completed(provider, answer_text()), efforts=[])
    adapter.generate(stage_request("synthesis"))
    _, control = cap_and_control(provider, sent[0])
    assert control in (None, {"thinking": None, "effort": None})


@pytest.mark.parametrize("provider", PROVIDERS)
def test_an_effort_the_model_does_not_accept_is_refused_before_sending(provider):
    adapter, sent = capture(provider, completed(provider, answer_text()), efforts=["low", "high"])
    with pytest.raises(ProviderFailure) as refused:
        adapter.generate(stage_request("synthesis"))
    assert refused.value.code == "reasoning_effort_unsupported" and refused.value.may_have_sent is False and sent == []


@pytest.mark.parametrize("provider", PROVIDERS)
def test_the_cap_never_exceeds_the_operators_billable_bound_and_the_reservation_is_unchanged(provider):
    clipped, sent = capture(provider, completed(provider, answer_text()), bound=8192)
    request = stage_request("synthesis")
    reservation = clipped.conservative_bound(request)
    clipped.generate(request)
    assert cap_and_control(provider, sent[0])[0] == 8192 < request.max_output_tokens
    # The reservation already covered the whole billable bound, so clipping the cap changes no money.
    smaller, _ = capture(provider, completed(provider, answer_text()), bound=8192)
    assert smaller.conservative_bound(stage_request("synthesis", max_output_tokens=4096)) == reservation


def operator_configuration(**changes):
    from backend.tests.test_provider_configuration import synthetic_configuration
    return {**synthetic_configuration(), **changes}


def test_operator_stage_efforts_are_frozen_with_the_run_and_must_be_ones_each_model_accepts(tmp_path):
    configuration = operator_configuration(stage_efforts={"audit": "high", "intake": "medium"})
    path = tmp_path / "providers.json"
    path.write_text(json.dumps(configuration))
    from dataclasses import replace as dataclass_replace
    frozen = run_configuration(dataclass_replace(Settings(), provider_config_file=path, paid_access_enabled=True), "live")
    stages = frozen["stage_requests"]["stages"]
    assert stages["audit"] == {"effort": "high", "max_output_tokens": MAX_OUTPUT_TOKENS_CEILING, "timeout_seconds": 240.0}
    assert stages["intake"]["effort"] == "medium" and stages["intake"]["max_output_tokens"] == STAGE_REQUESTS["intake"].answer_tokens + REASONING_TOKENS["medium"]
    assert stages["synthesis"] == stage_requests()["stages"]["synthesis"]
    # A stage effort the configured model cannot take is refused when the file is read.
    refused = operator_configuration(stage_efforts={"audit": "high"})
    refused["capabilities"]["google"]["reasoning_efforts"] = ["low", "medium"]
    with pytest.raises(ValidationError, match="reasoning effort"):
        ProviderConfiguration.model_validate(refused)
    # A model declared without any reasoning control accepts any stage effort: none is sent to it.
    silent = operator_configuration(stage_efforts={"audit": "high"})
    silent["capabilities"]["google"]["reasoning_efforts"] = []
    assert ProviderConfiguration.model_validate(silent).capabilities["google"].accepted_efforts() == []


def test_an_operator_file_that_sets_no_new_field_keeps_the_hash_a_run_froze_before_them():
    parsed = ProviderConfiguration.model_validate(operator_configuration())
    dump = parsed.model_dump(mode="json")
    assert "stage_efforts" not in dump
    assert all(set(item) == {"structured_text", "context_window_tokens", "verified_at", "evidence_version"} for item in dump["capabilities"].values())
    declared = ProviderConfiguration.model_validate(operator_configuration(stage_efforts={"audit": "low"})).model_dump(mode="json")
    assert declared["stage_efforts"] == {"audit": "low"}


# --- (2) a truncated answer from each vendor is retried with a different body ------------------------------------------

class VendorAdviser:
    """A real HTTPProvider whose vendor answers with the simulator's content and truncates the calls ``truncate`` names.

    The seeded run is simulated, so its ledger certifies zero: the bound and costs are checked by the real adapter and
    then reported as zero, as the audit's probes did."""

    def __init__(self, provider, truncate=None, *, bound=32768, efforts=None, reasoning_share=1.0):
        self.provider, self.truncate, self.reasoning_share = provider, truncate or (lambda request, n: False), reasoning_share
        self.sim = SimulatedProvider(provider)
        self.http = HTTPProvider(provider, adapter_configuration(provider, bound=bound, efforts=efforts), transport=httpx.MockTransport(self._send), api_key="synthetic-key")
        self.model, self.bodies, self.current = self.http.model, [], None

    def conservative_bound(self, request):
        self.http.conservative_bound(request)
        return Decimal("0")

    def output_tokens(self, request):
        return self.http.output_tokens(request)

    def reasoning_effort(self, request):
        return self.http.reasoning_effort(request)

    def generate(self, request):
        self.current = request
        try:
            result = self.http.generate(request)
        except ProviderFailure as failure:
            failure.cost_usd = Decimal("0")
            raise
        return replace(result, cost_usd=Decimal("0"))

    def _send(self, http_request):
        body = json.loads(http_request.content)
        stage = self.current.stage
        self.bodies.append((stage, body))
        if self.truncate(self.current, sum(1 for seen, _ in self.bodies if seen == stage)):
            return httpx.Response(200, json=exhausted(self.provider, cap_and_control(self.provider, body)[0], reasoning_share=self.reasoning_share))
        return httpx.Response(200, json=completed(self.provider, self.sim.generate(self.current).output.model_dump_json()))


TRUNCATED_STAGE = {"openai": "synthesis", "anthropic": "proposal", "google": "proposal"}


def meeting(factory, registry, suffix):
    run_id = seed(factory, suffix=suffix)
    drain(factory, registry, ceiling=60)
    with factory() as session:
        run = session.get(Run, run_id)
        steps = list(session.scalars(select(Step).where(Step.run_id == run_id)))
        attempts = list(session.scalars(select(Attempt).where(Attempt.run_id == run_id).order_by(Attempt.authorized_at)))
        events = [(event.event_type, event.payload) for event in session.scalars(select(Event).where(Event.run_id == run_id).order_by(Event.sequence))]
    return run, steps, attempts, events


@pytest.mark.parametrize("reasoning_share, rung", [(1.0, "lower_effort"), (0.2, "raise_cap")])
@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_truncated_answer_from_each_vendor_is_retried_with_a_different_body_and_both_calls_are_recorded(factory, provider, reasoning_share, rung):
    stage = TRUNCATED_STAGE[provider]
    registry = {name: VendorAdviser(name) for name in PROVIDERS}
    registry[provider] = VendorAdviser(provider, lambda request, n: request.stage == stage and n == 1, reasoning_share=reasoning_share)
    run, steps, attempts, events = meeting(factory, registry, f"{provider}_{rung}")
    step = next(item for item in steps if item.stage == stage and item.provider == provider)
    assert step.status == "succeeded" and step.calls == 2, (step.status, step.error_code, run.stop_reason)
    first, second = [body for seen, body in registry[provider].bodies if seen == stage]
    (cap1, control1), (cap2, control2) = cap_and_control(provider, first), cap_and_control(provider, second)
    assert first != second and (cap1, control1) != (cap2, control2)
    if rung == "lower_effort":
        assert cap2 == cap1 and json.dumps(control1) != json.dumps(control2) and "low" in json.dumps(control2).lower()
    else:
        assert cap2 == min(MAX_OUTPUT_TOKENS_CEILING, cap1 * 3 // 2) > cap1 and control2 == control1
    # Both calls are recorded: two attempts, the first with what the vendor reported and how it was sent.
    recorded = [attempt for attempt in attempts if attempt.step_id == step.id]
    assert len(recorded) == 2
    truncation = recorded[0].response_json["truncation"]
    assert truncation["reason"] in {"max_output_tokens", "max_tokens", "MAX_TOKENS"} and truncation["max_output_tokens"] == cap1
    assert truncation["output_tokens"] == cap1 and truncation["reasoning_tokens"] == int(cap1 * reasoning_share)
    assert [attempt.configuration["request"]["max_output_tokens"] for attempt in recorded] == [cap1, cap2]
    scheduled = [payload for kind, payload in events if kind == "step.retry_scheduled" and payload["step_id"] == step.id]
    assert scheduled[0]["truncation_ladder"]["rung"] == rung


def test_with_no_rung_left_a_proposal_is_not_paid_for_twice_and_cannot_be_retried_unchanged(factory):
    registry = {name: VendorAdviser(name) for name in PROVIDERS}
    # The google proposal is already at the lowest effort and at the operator's billable bound.
    registry["google"] = VendorAdviser("google", lambda request, n: request.stage == "proposal", bound=6144, efforts=["low"])
    run_id = seed(factory, suffix="no_rung")
    with factory.begin() as session:
        run = session.get(Run, run_id)
        frozen = stage_requests({"proposal": "low"})
        run.configuration = {**run.configuration, "stage_requests": frozen}
    drain(factory, registry, ceiling=60)
    with factory() as session:
        step = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "proposal", Step.provider == "google"))
    assert (step.status, step.error_code, step.calls) == ("failed", "truncated_at_limit", 1)
    assert len([body for seen, body in registry["google"].bodies if seen == "proposal"]) == 1
    from round_robin.orchestration.policies import MANUAL_RETRY_CODES
    assert "truncated_at_limit" not in MANUAL_RETRY_CODES


def test_with_no_rung_left_a_moderator_moves_to_its_fallback_provider(factory):
    registry = {name: VendorAdviser(name) for name in PROVIDERS}
    registry["openai"] = VendorAdviser("openai", lambda request, n: request.stage == "synthesis", bound=8192, efforts=["low"])
    run_id = seed(factory, suffix="fallback")
    with factory.begin() as session:
        run = session.get(Run, run_id)
        run.configuration = {**run.configuration, "stage_requests": stage_requests({"synthesis": "low"})}
    drain(factory, registry, ceiling=60)
    with factory() as session:
        step = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "synthesis"))
        reassigned = [event.payload for event in session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "role.reassigned"))]
    assert step.status == "succeeded" and step.provider != "openai" and step.calls == 2
    assert reassigned == [{"step_id": step.id, "original_provider": "openai", "provider": step.provider, "reason": "truncated"}]
    assert len([body for seen, body in registry["openai"].bodies if seen == "synthesis"]) == 1


# --- an owner's manual Retry sends the ladder's request too ----------------------------------------------------------------

@pytest.fixture
def api_factory(tmp_path):
    """A database the real API also serves (every table registered), as the register's checks use."""
    from backend.tests.register.register_support import make_factory
    made = make_factory(tmp_path / "api")
    yield made
    made.kw["bind"].dispose()


def leave_active_seconds(factory, run_id, seconds):
    """Leave the run exactly ``seconds`` of its active time, as a meeting whose earlier stages ran slowly would have. The
    clock is stopped there, so the result does not depend on how long the rest of the arrangement takes; the run's next
    admission starts it again."""
    with factory.begin() as session:
        run = session.get(Run, run_id)
        run.active_seconds, run.active_started_at = float(run.configuration["limits"]["active_seconds"]) - seconds, None


def manual_retry(factory, tmp_path, run_id, stage):
    """The owner's Retry of ``stage``, through the real API (api/events.py retry)."""
    from backend.tests.register.register_support import api_client
    with factory() as session:
        version = session.get(Run, run_id).version
    with api_client(factory, tmp_path) as client:
        return client.post(f"/api/runs/{run_id}/retries", json={"command_id": str(uuid4()), "expected_run_version": version, "stage": stage})


#: Left at the truncated call's receipt, too little for the automatic retry (its 2.5 s wait, then the stage's 60 s minimum
#: viable deadline, its tail and 25 s; orchestration/protocol.py recovery_fits) but enough for an owner's Retry, which is
#: sent at once (policies.py retryable_steps; worker-dispatch-5): 180 to 182.5 s for a synthesis, 85 to 87.5 s for an audit.
TOO_LITTLE_FOR_A_RETRY = {"synthesis": 181.25, "audit": 86.25}


@pytest.mark.parametrize("refusal", ["capacity", "time"])
@pytest.mark.parametrize("stage, provider, reasoning_share, rung", [("audit", "anthropic", 1.0, "lower_effort"), ("synthesis", "openai", 0.2, "raise_cap")])
def test_a_manual_retry_after_a_refused_automatic_retry_sends_the_ladders_rung(api_factory, tmp_path, monkeypatch, refusal, stage, provider, reasoning_share, rung):
    """The automatic retry of a truncated synthesis or audit is refused, because the capacity estimate or the run's time
    leaves no room for it; the step fails as truncated, and the owner is offered a Retry. That Retry sends the ladder's
    rung (a lower effort or a larger cap), never the truncated request again (review of fix #7, round 1)."""
    from backend.tests.register.register_support import drain, seed
    from round_robin.worker import tasks
    run_id = seed(api_factory, suffix=f"manual_{stage}_{refusal}")

    def truncate(request, n):
        if request.stage == stage and n == 1:
            if refusal == "time":
                leave_active_seconds(api_factory, run_id, TOO_LITTLE_FOR_A_RETRY[stage])
            return True
        return False

    registry = {name: VendorAdviser(name) for name in PROVIDERS}
    registry[provider] = VendorAdviser(provider, truncate, reasoning_share=reasoning_share)
    with monkeypatch.context() as patch:
        if refusal == "capacity":
            # Every provider slot looks held for longer than the run has left.
            patch.setattr(tasks, "capacity_delay_seconds", lambda session, run_id=None: 10_000.0)
        drain(api_factory, registry)
    with api_factory() as session:
        run = session.get(Run, run_id)
        step = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == stage))
        failed = (step.status, step.error_code, step.calls, step.provider)
        saved = run.configuration.get("step_dispatch", {}).get(step.id, {}).get("truncation_ladder")
        offered = [item.stage for item in retryable_steps(session, run)]
    assert failed == ("failed", "truncated", 1, provider) and offered == [stage], (failed, offered, run.status, run.stop_reason)
    retried = manual_retry(api_factory, tmp_path, run_id, stage)
    assert retried.status_code == 200, retried.text
    drain(api_factory, registry)
    bodies = [body for seen, body in registry[provider].bodies if seen == stage]
    assert len(bodies) == 2
    (cap1, control1), (cap2, control2) = cap_and_control(provider, bodies[0]), cap_and_control(provider, bodies[1])
    assert (cap1, control1) != (cap2, control2), f"the manual Retry resent the truncated {stage} request unchanged: {(cap1, control1)}"
    if rung == "lower_effort":
        assert cap2 == cap1 and json.dumps(control1) != json.dumps(control2) and "low" in json.dumps(control2).lower()
    else:
        assert cap2 == min(MAX_OUTPUT_TOKENS_CEILING, cap1 * 3 // 2) > cap1 and control2 == control1
    with api_factory() as session:
        step = session.get(Step, step.id)
        attempts = list(session.scalars(select(Attempt).where(Attempt.step_id == step.id).order_by(Attempt.authorized_at)))
    # The rung was saved with the failed step, and both calls are recorded with what each was sent with.
    assert saved == {"provider": provider, "max_output_tokens": cap2, "reasoning_effort": attempts[1].configuration["request"]["reasoning_effort"], "rung": rung}
    assert (step.status, step.calls) == ("succeeded", 2)
    assert [attempt.configuration["request"]["max_output_tokens"] for attempt in attempts] == [cap1, cap2]
    assert attempts[0].response_json["truncation"]["max_output_tokens"] == cap1


def test_a_truncated_step_with_no_rung_left_offers_no_manual_retry(api_factory, tmp_path, monkeypatch):
    """A guard: with no rung left (the lowest effort the model accepts, a cap at the operator's bound) and no fallback that
    fits, the audit fails as truncated_at_limit, is not offered for Retry, and the API refuses one; one call was sent."""
    from backend.tests.register.register_support import drain, seed
    from round_robin.worker import tasks
    run_id = seed(api_factory, suffix="no_rung_manual")
    # Every stage at the lowest effort, which is all the advisers' models accept.
    frozen = stage_requests({stage: "low" for stage in STAGE_REQUESTS})
    with api_factory.begin() as session:
        run = session.get(Run, run_id)
        run.configuration = {**run.configuration, "stage_requests": frozen}
    cap = frozen["stages"]["audit"]["max_output_tokens"]
    registry = {name: VendorAdviser(name, lambda request, n: request.stage == "audit", bound=cap, efforts=["low"]) for name in PROVIDERS}
    with monkeypatch.context() as patch:
        patch.setattr(tasks, "capacity_delay_seconds", lambda session, run_id=None: 10_000.0)
        drain(api_factory, registry)
    with api_factory() as session:
        run = session.get(Run, run_id)
        step = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "audit"))
        assert (step.status, step.error_code, step.calls) == ("failed", "truncated_at_limit", 1)
        assert "audit" not in [item.stage for item in retryable_steps(session, run)]
    refused = manual_retry(api_factory, tmp_path, run_id, "audit")
    assert refused.status_code == 409 and "retry_ineligible" in refused.text
    assert len([body for name in PROVIDERS for seen, body in registry[name].bodies if seen == "audit"]) == 1


def test_a_run_frozen_before_per_stage_limits_retries_a_truncation_with_a_lower_effort(factory):
    """A simulated run frozen before per-stage limits keeps its legacy cap, so the ladder can only lower its effort; the
    retry sends that lower effort, never the truncated request again (review of fix #7, round 1, point 1)."""
    registry = {name: VendorAdviser(name) for name in PROVIDERS}
    registry["openai"] = VendorAdviser("openai", lambda request, n: request.stage == "synthesis" and n == 1, reasoning_share=1.0)
    run_id = seed(factory, suffix="legacy_ladder")
    with factory.begin() as session:
        run = session.get(Run, run_id)
        run.configuration = {key: value for key, value in run.configuration.items() if key != "stage_requests"}
    drain(factory, registry, ceiling=60)
    with factory() as session:
        step = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "synthesis"))
        attempts = list(session.scalars(select(Attempt).where(Attempt.step_id == step.id).order_by(Attempt.authorized_at)))
    shapes = [cap_and_control("openai", body) for seen, body in registry["openai"].bodies if seen == "synthesis"]
    assert len(shapes) == 2 and shapes[0] != shapes[1], f"the legacy run resent its truncated synthesis unchanged: {shapes}"
    assert shapes == [(LEGACY_OUTPUT_TOKENS["synthesis"], {"effort": "medium"}), (LEGACY_OUTPUT_TOKENS["synthesis"], {"effort": "low"})]
    assert (step.status, step.calls) == ("succeeded", 2)
    assert [attempt.configuration["request"] for attempt in attempts] == [{"max_output_tokens": LEGACY_OUTPUT_TOKENS["synthesis"], "reasoning_effort": effort} for effort in ("medium", "low")]


def test_after_any_truncation_the_steps_next_request_differs_or_it_is_never_sent_again(tmp_path):
    """A property over the settlement of a truncated call (worker/tasks.py _settle_failure), for every stage, provider,
    run generation, model and bound, call count, time left and capacity estimate. Whatever the recovery (an automatic
    retry, a moderator's fallback, or none because it did not fit), every later send of the step on its provider (the
    automatic retry, or an owner's manual Retry, both through request_limits and the adapter's clip to the operator's
    bound) differs from the truncated request in its cap or its effort; otherwise the step moved to another provider, or
    no path may send it again. Round 1 kept this rule only for the automatic retry of a run started today."""
    from round_robin.worker import tasks
    engine = create_engine(f"sqlite:///{tmp_path / 'property.sqlite'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    run_id = seed(factory, suffix="property")
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
    with factory() as session:
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))

    @settings(max_examples=300, deadline=None)
    @given(legacy=st.booleans(), stage=st.sampled_from(("intake", "proposal", "synthesis", "audit")), provider=st.sampled_from(PROVIDERS),
           calls_before=st.sampled_from((0, 0, 1)), remaining=st.integers(30, 600), delay=st.sampled_from((0.0, 0.0, 120.0, 10_000.0)),
           bound=st.integers(1024, 40_000), controlled=st.booleans(), extra=st.lists(st.sampled_from(REASONING_EFFORTS), unique=True),
           share=st.floats(0, 1))
    def settle(legacy, stage, provider, calls_before, remaining, delay, bound, controlled, extra, share):
        with factory() as session:
            run, step = session.get(Run, run_id), session.get(Step, step_id)
            if legacy:
                run.configuration = {key: value for key, value in run.configuration.items() if key != "stage_requests"}
            run.active_seconds, run.active_started_at = 600.0 - remaining, utcnow()
            step.stage, step.provider, step.calls, step.status, step.lease_owner = stage, provider, calls_before + 1, "authorized", "lease_property"
            frozen_cap, frozen_effort, _ = tasks.request_limits(run, step)
            effort = frozen_effort or default_effort(stage)
            accepted = [value for value in REASONING_EFFORTS if value in {*extra, effort}] if controlled else []
            sent = (min(frozen_cap, bound), effort if accepted else None)
            failure = ProviderFailure("truncated", retryable=True, truncation={
                "reason": "max_output_tokens", "output_tokens": sent[0], "reasoning_tokens": int(sent[0] * share), "max_output_tokens": sent[0],
                "output_token_limit": min(bound, MAX_OUTPUT_TOKENS_CEILING), "reasoning_effort": sent[1], "reasoning_efforts": accepted})
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(tasks, "capacity_delay_seconds", lambda session, run_id=None: delay)
                tasks._settle_failure(session, run, step, failure, request=SimpleNamespace(max_output_tokens=frozen_cap, reasoning_effort=frozen_effort))
            # A path may send the step again: its automatic retry is scheduled, or an owner's Retry may reopen it.
            again = step.status == "pending" or (stage in {"synthesis", "audit"} and step.error_code in MANUAL_RETRY_CODES and step.calls < 2)
            if step.provider != provider:
                # A moderator moved to its fallback provider: another vendor gets another request.
                assert step.status == "pending" and stage in {"intake", "synthesis", "audit"}
            elif again:
                cap, next_effort, _ = tasks.request_limits(run, step)
                following = (min(cap, bound), (next_effort or default_effort(stage)) if accepted else None)
                assert following != sent, (f"the {stage} step ({step.status}, {step.error_code}) would be sent again unchanged {sent}"
                                           f" ({'legacy' if legacy else 'today'} run, {calls_before + 1} call(s), {remaining} s left, delay {delay})")
            session.rollback()

    try:
        settle()
    finally:
        engine.dispose()


# --- the ladder never resends the same request (property) --------------------------------------------------------------

@settings(max_examples=400, deadline=None)
@given(cap=st.integers(1, MAX_OUTPUT_TOKENS_CEILING), effort=st.sampled_from((None, *REASONING_EFFORTS)),
       accepted=st.lists(st.sampled_from(REASONING_EFFORTS), unique=True), ceiling=st.integers(1, MAX_OUTPUT_TOKENS_CEILING),
       output=st.one_of(st.none(), st.integers(0, 200_000)), reasoning=st.one_of(st.none(), st.integers(0, 200_000)))
def test_the_truncation_ladder_never_returns_the_request_it_was_given(cap, effort, accepted, ceiling, output, reasoning):
    rung = truncation_rung(max_output_tokens=cap, reasoning_effort=effort, accepted_efforts=accepted, token_ceiling=ceiling,
                           output_tokens=output, reasoning_tokens=reasoning)
    lower_exists = effort in REASONING_EFFORTS and any(value in accepted for value in REASONING_EFFORTS[:REASONING_EFFORTS.index(effort)])
    raise_exists = min(ceiling, -(-cap * 3 // 2)) > cap
    if rung is None:
        assert not lower_exists and not raise_exists
        return
    assert (rung.max_output_tokens, rung.reasoning_effort) != (cap, effort)
    if rung.rung == "raise_cap":
        assert cap < rung.max_output_tokens <= max(ceiling, cap) and rung.reasoning_effort == effort
    else:
        assert rung.max_output_tokens == cap and rung.reasoning_effort in accepted
        assert REASONING_EFFORTS.index(rung.reasoning_effort) < REASONING_EFFORTS.index(effort)
    heavy = output is not None and reasoning is not None and output > 0 and reasoning / output >= 0.6
    assert rung.rung == ("lower_effort" if heavy and lower_exists or not raise_exists else "raise_cap")


# --- (4) a run frozen under the old request contract -------------------------------------------------------------------

def test_a_live_run_frozen_under_the_old_contract_stops_with_a_clear_code_before_any_send(tmp_path):
    from dataclasses import replace as dataclass_replace
    from round_robin.orchestration.configuration import verify_frozen_configuration
    path = tmp_path / "providers.json"
    path.write_text(json.dumps(operator_configuration()))
    operator = dataclass_replace(Settings(), provider_config_file=path, paid_access_enabled=True)
    frozen = run_configuration(operator, "live")
    current = SimpleNamespace(configuration=frozen, deployment_epoch=operator.deployment_epoch)
    verify_frozen_configuration(current, operator_settings=operator)
    # The same run as one started before this change froze it: the former contract's hash, no per-stage limits.
    old = {key: value for key, value in frozen.items() if key != "stage_requests"}
    old["request_contract_hash"] = "a" * 64
    with pytest.raises(BudgetDenied, match="frozen_request_contract_changed"):
        verify_frozen_configuration(SimpleNamespace(configuration=old, deployment_epoch=operator.deployment_epoch), operator_settings=operator)
    assert request_contract(False)["stage_requests"]["version"] == "stage-requests-v1" and request_contract(False)["truncation_ladder"]["identical_body_resent"] is False
    assert request_contract_hash(False) == frozen["request_contract_hash"]


class Recording(SimulatedProvider):
    def __init__(self, provider):
        super().__init__(provider)
        self.requests = []

    def generate(self, request):
        self.requests.append(request)
        return super().generate(request)


def test_a_simulated_run_frozen_before_per_stage_limits_finishes_under_its_frozen_limits(factory):
    run_id = seed(factory, suffix="legacy")
    with factory.begin() as session:
        run = session.get(Run, run_id)
        run.configuration = {key: value for key, value in run.configuration.items() if key != "stage_requests"}
    registry = {name: Recording(name) for name in PROVIDERS}
    drain(factory, registry)
    requests = [request for adviser in registry.values() for request in adviser.requests]
    assert {request.stage for request in requests} >= {"intake", "proposal", "synthesis", "audit"}
    assert all(request.max_output_tokens == LEGACY_OUTPUT_TOKENS[request.stage] and request.timeout_seconds <= LEGACY_TIMEOUT_SECONDS for request in requests)
    with factory() as session:
        assert session.get(Run, run_id).status in {"completed", "completed_with_limitations"}


def test_a_run_started_today_freezes_its_stage_limits_and_its_requests_use_them(factory):
    run_id = seed(factory, suffix="today")
    with factory() as session:
        assert session.get(Run, run_id).configuration["stage_requests"] == stage_requests()
    registry = {name: Recording(name) for name in PROVIDERS}
    drain(factory, registry)
    requests = [request for adviser in registry.values() for request in adviser.requests]
    assert all(request.max_output_tokens == OUTPUT_TOKENS[request.stage] and request.reasoning_effort == STAGE_REQUESTS[request.stage].effort for request in requests)
    assert all(request.timeout_seconds <= STAGE_REQUESTS[request.stage].timeout_seconds for request in requests)


def test_corrupt_frozen_stage_limits_fail_closed_before_any_send(factory):
    run_id = seed(factory, suffix="corrupt")
    with factory.begin() as session:
        run = session.get(Run, run_id)
        frozen = stage_requests()
        frozen["stages"]["intake"]["max_output_tokens"] = MAX_OUTPUT_TOKENS_CEILING + 1
        run.configuration = {**run.configuration, "stage_requests": frozen}
    registry = {name: Recording(name) for name in PROVIDERS}
    drain(factory, registry)
    with factory() as session:
        run = session.get(Run, run_id)
        intake = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "intake"))
    assert (intake.status, intake.error_code) == ("failed", "invalid_frozen_inputs") and not any(adviser.requests for adviser in registry.values())
    assert run.status == "failed"


# --- the ladder's saved rung and its inputs are validated -----------------------------------------------------------------

def test_a_saved_rung_applies_only_to_its_provider_and_only_with_valid_values():
    from round_robin.worker.tasks import request_limits
    step = SimpleNamespace(id="step_saved", stage="synthesis", provider="openai")
    frozen = stage_requests()

    def limits(ladder):
        run = SimpleNamespace(configuration={"stage_requests": frozen, "step_dispatch": {"step_saved": {"truncation_ladder": ladder}}})
        return request_limits(run, step)

    default = (OUTPUT_TOKENS["synthesis"], "medium", 240.0)
    assert limits({"provider": "openai", "max_output_tokens": 24576, "reasoning_effort": "low"}) == (24576, "low", 240.0)
    # A rung saved for another provider (the step moved to a fallback) does not apply.
    assert limits({"provider": "google", "max_output_tokens": 24576, "reasoning_effort": "low"}) == default
    # Saved values outside the ceiling or the known efforts are ignored, never sent.
    assert limits({"provider": "openai", "max_output_tokens": MAX_OUTPUT_TOKENS_CEILING + 1, "reasoning_effort": "max"}) == default
    assert limits({"provider": "openai", "max_output_tokens": "24576", "reasoning_effort": None}) == default
    assert limits("not a mapping") == default
    # A run frozen before per-stage limits applies a saved effort too, but never a cap above its frozen one.
    legacy = SimpleNamespace(configuration={"step_dispatch": {"step_saved": {"truncation_ladder": {"provider": "openai", "max_output_tokens": 4096, "reasoning_effort": "low"}}}})
    assert request_limits(legacy, step) == (LEGACY_OUTPUT_TOKENS["synthesis"], "low", LEGACY_TIMEOUT_SECONDS)
    legacy.configuration["step_dispatch"]["step_saved"]["truncation_ladder"]["max_output_tokens"] = LEGACY_OUTPUT_TOKENS["synthesis"] + 1
    assert request_limits(legacy, step) == (LEGACY_OUTPUT_TOKENS["synthesis"], "low", LEGACY_TIMEOUT_SECONDS)
    assert request_limits(SimpleNamespace(configuration={}), step) == (LEGACY_OUTPUT_TOKENS["synthesis"], None, LEGACY_TIMEOUT_SECONDS)
    # Frozen limits that cannot be read fail closed before any send.
    for unreadable in ({"stages": {}}, {"stages": {"synthesis": {"effort": "low"}}}, "not a mapping"):
        with pytest.raises(BudgetDenied, match="invalid_frozen_inputs"):
            request_limits(SimpleNamespace(configuration={"stage_requests": unreadable}), step)


def test_the_ladder_needs_a_known_cap_and_keeps_a_legacy_runs_frozen_cap(factory):
    from round_robin.worker.tasks import _truncation_rung
    step = SimpleNamespace(stage="synthesis", provider="openai")
    plain = ProviderFailure("truncated", retryable=True)
    # Without the adapter's report and without the request, nothing tells what was sent: no rung is guessed.
    assert _truncation_rung(SimpleNamespace(configuration={"stage_requests": stage_requests()}), step, plain, None) is None
    sent = ProviderFailure("truncated", retryable=True, truncation={"reason": "max_output_tokens", "output_tokens": 4096, "reasoning_tokens": 1000,
                                                                    "max_output_tokens": 4096, "output_token_limit": 8192, "reasoning_effort": "medium",
                                                                    "reasoning_efforts": ["low", "medium", "high"]})
    today = SimpleNamespace(configuration={"stage_requests": stage_requests()})
    legacy = SimpleNamespace(configuration={})
    # Answer-heavy, so a run started today raises the cap, up to the operator's 8,192-token bound.
    assert _truncation_rung(today, step, sent, None) == truncation_rung(max_output_tokens=4096, reasoning_effort="medium", accepted_efforts=["low", "medium", "high"],
                                                                       token_ceiling=8192, output_tokens=4096, reasoning_tokens=1000)
    assert _truncation_rung(today, step, sent, None).max_output_tokens == 6144
    # A run frozen before per-stage limits keeps its frozen cap: only its effort can change.
    rung = _truncation_rung(legacy, step, sent, None)
    assert (rung.rung, rung.max_output_tokens, rung.reasoning_effort) == ("lower_effort", 4096, "low")


def test_a_malformed_effort_declaration_is_refused_before_sending():
    for declared in ("high", ["medium", "medium"], ["xhigh"], [None]):
        adapter, sent = capture("openai", completed("openai", answer_text()))
        adapter.configuration["capabilities"]["openai"]["reasoning_efforts"] = declared
        with pytest.raises(ProviderFailure) as refused:
            adapter.generate(stage_request("synthesis"))
        assert refused.value.code == "provider_configuration_invalid" and refused.value.may_have_sent is False and sent == []
    with pytest.raises(ValidationError, match="once"):
        ProviderConfiguration.model_validate({**operator_configuration(), "capabilities": {
            provider: {**value, "reasoning_efforts": ["low", "low"]} for provider, value in operator_configuration()["capabilities"].items()}})
    declared = operator_configuration()
    declared["capabilities"]["google"]["reasoning_efforts"] = []
    assert ProviderConfiguration.model_validate(declared).model_dump(mode="json")["capabilities"]["google"]["reasoning_efforts"] == []


def test_a_heartbeat_extends_nothing_once_its_step_or_its_run_is_gone(factory, monkeypatch):
    """The worker's beat (now also run by Tier 0 in simulated time) proves its authority before it extends a lease."""
    from round_robin.worker import tasks
    assert tasks._extend_lease("step_gone", "lease_gone", factory) is False
    run_id = seed(factory, suffix="beat")
    with factory.begin() as session:
        from round_robin.orchestration.admission import lock_work_run
        from round_robin.orchestration.controller import advance_run
        advance_run(session, lock_work_run(session, run_id))
    with factory.begin() as session:
        step = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "intake"))
        step.status, step.lease_owner = "authorized", "lease_beat"
        step_id = step.id
    assert tasks._extend_lease(step_id, "lease_other", factory) is False
    assert tasks._extend_lease(step_id, "lease_beat", factory) is True
    # A run that can no longer be locked (deleted or purged meanwhile) gets no beat.
    monkeypatch.setattr(tasks, "lock_work_run", lambda session, run_id: None)
    assert tasks._extend_lease(step_id, "lease_beat", factory) is False
