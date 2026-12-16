"""Register checks: provider adapters, the model contract and real-model survival.

Class (a2) checks set ROUND_ROBIN_REAL_MODEL_V0=1, because IMPROVEMENT_PLAN 7.2
puts those interim patches behind that flag. Adapters run over httpx.MockTransport
with synthetic keys: nothing leaves the process.
"""

from __future__ import annotations

from decimal import Decimal
import json
import re
from uuid import uuid4

import httpx
from pydantic import ValidationError
import pytest
from sqlalchemy import select

from audit_register import assert_corrected, finding
from register_support import ScriptedAdviser, api_client, drain, factory, meeting_brief, ref_for, run_live, seed  # noqa: F401
from register_support import (ANTHROPIC_TOO_COMPLEX, GEMINI_TOO_MANY_STATES, OPENAI_MIN_LENGTH_REFUSED, SMALLEST_REFUSED_PROXY, failed_attempts, schema_meeting,
                              schema_nodes, sent_schema, unrolled_size)
from round_robin.database.models import Run, Step
from round_robin.fixtures import sample_brief
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import ProviderFailure, ProviderOutput, ProviderRequest, contribution_footprint, validate_output
from round_robin.providers.http import HTTPProvider
from round_robin.providers.simulated import SimulatedProvider
from round_robin.schemas.briefs import DraftBrief
from round_robin.worker.tasks import build_request, execute_step


REAL_MODEL_FLAG = "ROUND_ROBIN_REAL_MODEL_V0"
# A rejection that names the vendor data-terms record: training, data controls or sharing, retention or the paid tier.
DATA_TERMS = re.compile(r"(?i)train|data[ _-]?(?:control|terms|sharing|use|retention|handling)|retention|paid[ _-]?tier")


def adapter_configuration(provider: str, **capabilities) -> dict:
    return {"mode": "live", "funded": True, "models": {provider: "current-flagship"}, "anthropic_api_version": "2023-06-01",
            "capabilities": {provider: {"structured_text": True, "context_window_tokens": 400000, **capabilities}},
            "pricing": {provider: {"version": "synthetic-prices", "input_usd_per_million": "2", "output_usd_per_million": "10",
                                   "billable_output_bound_tokens": 8192, "reasoning_exposure_bounded": True}}}


def request_for(stage: str = "proposal", **changes) -> ProviderRequest:
    return ProviderRequest("run_register", "step_register", stage, stage, sample_brief().model_dump(mode="json"), [], [],
                           frozenset({"evidence_owned"}), changes.pop("max_output_tokens", 2048), 20, **changes)


def answer_text() -> str:
    return json.dumps(ProviderOutput(summary="Supplied facts remain conditional.", recommendation_option_id="option_a", reference_ids=["evidence_owned"],
                                     questions=[], assumptions=[], constraints=[], audit_passed=None, critical_defects=[], dissent=[]).model_dump(mode="json"))


def capture(provider: str, response: dict):
    sent = []

    def handle(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=response)

    return HTTPProvider(provider, adapter_configuration(provider), transport=httpx.MockTransport(handle), api_key="synthetic-key"), sent


def failure_of(adapter, request):
    try:
        return adapter.generate(request)
    except ProviderFailure as failure:
        return failure


EXHAUSTED = {
    "openai": {"id": "resp_1", "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}, "output": [{"type": "reasoning", "summary": []}],
               "usage": {"input_tokens": 6000, "output_tokens": 3072, "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 3072}}},
    "anthropic": {"id": "msg_1", "stop_reason": "max_tokens", "content": [{"type": "thinking", "thinking": "", "signature": "x"}], "usage": {"input_tokens": 6000, "output_tokens": 3072}},
    "google": {"responseId": "g1", "candidates": [{"finishReason": "MAX_TOKENS", "content": {"role": "model", "parts": []}}],
               "usageMetadata": {"promptTokenCount": 6000, "thoughtsTokenCount": 3072, "totalTokenCount": 9072}},
}


def reasoning_control(provider: str, body: dict) -> bool:
    if provider == "openai":
        return "reasoning" in body
    if provider == "anthropic":
        return "thinking" in body or "effort" in body.get("output_config", {})
    return "thinkingConfig" in body.get("generationConfig", {})


@finding("prompt-context-engineering-1")
def test_reasoning_has_a_budget_and_a_truncated_reply_is_not_resent_unchanged(factory, monkeypatch, tmp_path):
    missing = []
    for provider, response in EXHAUSTED.items():
        adapter, sent = capture(provider, response)
        outcome = failure_of(adapter, request_for("proposal"))
        assert isinstance(outcome, ProviderFailure) and outcome.code == "truncated"
        if not reasoning_control(provider, sent[0]):
            missing.append(provider)
    assert_corrected(not missing, f"No reasoning, thinking or effort control is sent to {missing}; hidden reasoning shares the small output cap")

    seen = []

    class Truncating(SimulatedProvider):
        def generate(self, request):
            if request.stage == "synthesis":
                seen.append(request.max_output_tokens)
                request.packet()
                raise ProviderFailure("truncated", retryable=True, cost_usd=None)
            return super().generate(request)

    seed(factory, suffix="pce1")
    drain(factory, {"openai": Truncating("openai"), "anthropic": SimulatedProvider("anthropic"), "google": SimulatedProvider("google")})
    assert len(seen) == 2
    assert_corrected(seen[1] > seen[0], f"A truncated synthesis is retried with the same {seen[0]}-token cap, so both paid calls fail the same way")

    # The owner's manual Retry is the other path that sends a truncated step again: when the automatic retry did not
    # fit, the Retry must not send the truncated request either.
    sent = []

    class TruncatingAudit(SimulatedProvider):
        def generate(self, request):
            if request.stage == "audit":
                sent.append((request.max_output_tokens, request.reasoning_effort))
                if len(sent) == 1:
                    request.packet()
                    raise ProviderFailure("truncated", retryable=True, cost_usd=None)
            return super().generate(request)

    from round_robin.worker import tasks
    registry = {provider: TruncatingAudit(provider) for provider in ("openai", "anthropic", "google")}
    with monkeypatch.context() as patch:
        # Every provider slot looks held for longer than the run has left, so the automatic retry does not fit.
        patch.setattr(tasks, "capacity_delay_seconds", lambda session, run_id=None: 10_000.0)
        run_id = seed(factory, suffix="pce1_manual")
        drain(factory, registry)
    with factory() as session:
        version = session.get(Run, run_id).version
    assert len(sent) == 1
    with api_client(factory, tmp_path) as client:
        retried = client.post(f"/api/runs/{run_id}/retries", json={"command_id": str(uuid4()), "expected_run_version": version, "stage": "audit"})
    assert retried.status_code == 200, retried.text
    drain(factory, registry)
    assert len(sent) == 2
    assert_corrected(sent[1] != sent[0], f"A manual Retry after a truncated audit resends the same request ({sent[0]}), so both paid calls fail the same way")


@finding("prompt-context-engineering-12")
def test_stop_reasons_cached_tokens_and_the_reported_model_map_correctly():
    def google(reason):
        return {"candidates": [{"finishReason": reason, "content": {"parts": [{"text": answer_text()}]}}], "usageMetadata": {"promptTokenCount": 10, "totalTokenCount": 20}}

    # Gemini safety, policy and account stops (PUP_LIMITED_DISABLED: account limited or disabled), and an
    # OpenAI content_filter stop: none of them is a truncation, so a resend cannot succeed.
    stops = [(reason, "google", google(reason)) for reason in ("SPII", "IMAGE_SAFETY", "LANGUAGE", "OTHER", "MALFORMED_RESPONSE", "ESCALATION", "PUP_LIMITED_DISABLED")]
    stops.append(("openai content_filter", "openai", {"status": "incomplete", "incomplete_details": {"reason": "content_filter"},
                                                      "output": [{"type": "message", "content": [{"type": "output_text", "text": answer_text()[:40]}]}],
                                                      "usage": {"input_tokens": 3000, "output_tokens": 30}}))
    retried, outcomes = {}, {}
    for label, provider, response in stops:
        adapter, sent = capture(provider, response)
        outcome = failure_of(adapter, request_for())
        outcomes[label] = (outcome, len(sent))
        if isinstance(outcome, ProviderFailure) and outcome.code == "truncated" and outcome.retryable:
            retried[label] = outcome.code
    assert_corrected(not retried, f"Safety, policy and account stops are retried as if truncated: {sorted(retried)}")
    # Strengthened by x-prompt-context-engineering-12: none of these stops takes a second paid call under any other code
    # either, and the safety and policy stops are refusals (FAILURE_HANDLING PRV-06).
    second = {label: getattr(outcome, "code", "accepted") for label, (outcome, calls) in outcomes.items()
              if calls != 1 or not isinstance(outcome, ProviderFailure) or outcome.retryable}
    assert_corrected(not second, f"A safety, policy or account stop is accepted or retried, which spends a second paid call: {second}")
    refusals = {label: getattr(outcome, "code", "accepted") for label, (outcome, _) in outcomes.items()
                if label in {"SPII", "IMAGE_SAFETY", "ESCALATION", "openai content_filter"} and getattr(outcome, "code", None) != "refusal"}
    assert_corrected(not refusals, f"A safety or policy stop is not recorded as a refusal: {refusals}")

    cached = {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": answer_text()}]}],
              "usage": {"input_tokens": 2048, "output_tokens": 50, "input_tokens_details": {"cached_tokens": 1024}}}
    adapter, _ = capture("openai", cached)
    result = adapter.generate(request_for())
    assert_corrected(result.cost_usd is not None, "An OpenAI success that reports cached tokens is booked as unknown cost")
    uncached = (Decimal(2048) * 2 + Decimal(50) * 10) / Decimal(1_000_000)
    assert_corrected(result.cost_usd <= uncached, f"A cached OpenAI success costs {result.cost_usd}, above the {uncached} it would cost uncached")

    reported = {"stop_reason": "end_turn", "model": "claude-reported-snapshot", "content": [{"type": "text", "text": answer_text()}],
                "usage": {"input_tokens": 100, "output_tokens": 50}}
    adapter, _ = capture("anthropic", reported)
    assert_corrected(adapter.generate(request_for()).actual_model == "claude-reported-snapshot",
                     "The adapter records the configured alias instead of the model the provider reports")
    for provider, response, model in (("openai", {**cached, "model": "gpt-reported-snapshot"}, "gpt-reported-snapshot"),
                                      ("google", {**google("STOP"), "modelVersion": "gemini-reported-version"}, "gemini-reported-version")):
        adapter, _ = capture(provider, response)
        recorded = adapter.generate(request_for()).actual_model
        assert_corrected(recorded == model, f"The {provider} adapter records {recorded!r} instead of the reported {model!r}")

    terminal = {}
    for status in (408, 409):
        adapter = HTTPProvider("openai", adapter_configuration("openai"), api_key="synthetic-key", transport=httpx.MockTransport(
            lambda request, status=status: httpx.Response(status, json={"error": {"message": "Request timed out" if status == 408 else "Conflict"}})))
        outcome = failure_of(adapter, request_for())
        assert isinstance(outcome, ProviderFailure)
        if not outcome.retryable:
            terminal[status] = outcome.code
    assert_corrected(not terminal, f"HTTP 408 and 409 are terminal, so one request timeout or conflict fails the stage: {terminal}")


def natural_proposal(factory):
    """The sample brief's natural proposal, one 150-character reason per option and requirement, answering the
    proposal request the worker builds for a run whose configuration was frozen at Start (seed's run_configuration)."""
    run_id = seed(factory, suffix="rlr1")
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
        intake = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))
    execute_step(intake, session_factory=factory, adapter_registry={provider: SimulatedProvider(provider) for provider in ("openai", "anthropic", "google")})
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        step = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "proposal").order_by(Step.provider).limit(1))
        assert step is not None and step.status == "pending", run.status
        request = build_request(session, run, step)
    brief = request.brief
    calculation = {option["id"]: item["id"] for option, item in zip(brief["options"], request.calculations)}
    cost_requirements = {item["id"] for item in brief["hard_requirements"] if item["metric"] == "total_cost"}
    reason = ("Supplier quote confirms the scope, but the written delivery date and installation slot are not yet committed. " * 2)[:149] + "."
    constraints = [{"option_id": option["id"], "requirement_id": requirement["id"], "result": "unknown", "reason": reason,
                    "basis_refs": [calculation[option["id"]] if requirement["id"] in cost_requirements else ref_for(request, option["id"])]}
                   for option in brief["options"] for requirement in brief["hard_requirements"]]
    output = ProviderOutput.model_validate({
        "summary": ("Option A is the provisional choice on the supplied costs; the delivery date and installation slot remain to be confirmed. " * 3)[:300],
        "recommendation_option_id": brief["options"][0]["id"], "reference_ids": sorted({ref for row in constraints for ref in row["basis_refs"]}),
        "questions": [], "assumptions": [], "constraints": constraints, "audit_passed": None, "critical_defects": [], "dissent": []})
    return output, request


@finding("real-llm-robustness-1")
def test_a_natural_complete_answer_fits_the_contribution_budget(factory, monkeypatch):
    monkeypatch.setenv(REAL_MODEL_FLAG, "1")
    output, request = natural_proposal(factory)
    footprint = contribution_footprint(output.model_dump(mode="json"))
    try:
        validate_output(output, request)
        rejected = None
    except ProviderFailure as failure:
        rejected = failure
    assert_corrected(rejected is None, f"A natural, schema-valid proposal (footprint {footprint} bytes) is rejected: {getattr(rejected, 'diagnostics', None)}")
    # Through the real adapter: the answer is accepted, and the request never asked the adviser to fit the 8,000-byte footprint.
    answer = {"id": "resp_rlr1", "status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": json.dumps(output.model_dump(mode="json"))}]}],
              "usage": {"input_tokens": 6000, "output_tokens": 1200, "input_tokens_details": {"cached_tokens": 0}}}
    adapter, sent = capture("openai", answer)
    outcome = failure_of(adapter, request)
    assert len(sent) == 1
    assert_corrected(not isinstance(outcome, ProviderFailure) and "footprint" not in sent[0]["instructions"],
                     f"The adapter states the footprint to a natural adviser or rejects its answer ({getattr(outcome, 'code', None)}): {sent[0]['instructions'][-300:]}")


@finding("real-llm-robustness-4")
def test_a_stray_clarifying_question_does_not_discard_a_paid_contribution(monkeypatch):
    monkeypatch.setenv(REAL_MODEL_FLAG, "1")
    request = request_for("synthesis")
    strays = {"questions": ["Could you confirm the installation date with the supplier?"],
              "proposed_changes": [{"field": "horizon_months", "proposed_value_json": "24", "reference_ids": [],
                                    "reason": "A 24-month horizon covers the printer's expected service life."}]}
    discarded = {}
    for field, value in strays.items():
        output = ProviderOutput.model_validate({**json.loads(answer_text()), field: value})
        try:
            validate_output(output, request)
        except ProviderFailure as failure:
            discarded[field] = f"{failure.code}, retryable={failure.retryable}"
    assert_corrected("questions" not in discarded, f"One clarifying question outside intake discards the paid synthesis ({discarded.get('questions')})")
    assert_corrected(not discarded, f"One stray brief suggestion outside intake discards the paid synthesis ({discarded.get('proposed_changes')})")


@finding("real-llm-robustness-5")
def test_a_retryable_moderator_failure_moves_to_another_healthy_vendor(factory, monkeypatch):
    monkeypatch.setenv(REAL_MODEL_FLAG, "1")

    def script(provider, request, n):
        if request.stage == "intake":
            return None
        if request.stage == "synthesis" and provider == "openai":
            return ProviderFailure("rate_limit", retryable=True, retry_after=1, may_have_sent=False)
        reference = ref_for(request, "option_a")
        return {"recommendation_option_id": "option_a", "reference_ids": [reference]}

    meeting = run_live(factory, monkeypatch, script, suffix="rlr5")
    attempted = {provider for provider, adviser in meeting.registry.items() if any(request.stage == "synthesis" for request in adviser.requests)}
    assert "openai" in attempted
    assert_corrected(attempted - {"openai"}, f"A 429 at synthesis spends the single retry on the same OpenAI seat; the run ends {meeting.run.stop_reason}")


class CostlyAuditor(ScriptedAdviser):
    """An Opus-class auditor whose conservative bound exceeds the per-role share of the 0.40 finish reserve."""

    def conservative_bound(self, request):
        request.packet()
        return Decimal("0.30") if request.stage == "audit" else Decimal("0.05")


@finding("cost-latency-economics-1")
def test_the_finishing_reserve_funds_the_audit_or_refuses_before_spending(factory, monkeypatch):
    monkeypatch.setenv(REAL_MODEL_FLAG, "1")
    from register_support import allow_live_configuration, fund, live_configuration

    def script(provider, request, n):
        if request.stage == "intake":
            return None
        reference = ref_for(request, "option_a")
        return {"recommendation_option_id": "option_a", "reference_ids": [reference]}

    allow_live_configuration(monkeypatch)
    run_id = seed(factory, suffix="cle1", config=live_configuration())
    fund(factory)
    registry = {provider: CostlyAuditor(provider, script) for provider in ("openai", "anthropic", "google")}
    drain(factory, registry)
    with factory() as session:
        run = session.get(Run, run_id)
        steps = list(session.scalars(select(Step).where(Step.run_id == run_id)))
    paid = sum(step.calls for step in steps)
    refused = [step.error_code for step in steps if step.stage == "audit" and step.status in {"failed", "skipped"}] + ([run.stop_reason] if run.stop_reason else [])
    assert_corrected(not (paid > 0 and "finish_money_reserve" in refused),
                     f"After {paid} paid calls the finish reserve cannot fund the auditor's bound, so the audit is refused ({refused})")


# --- gap-vendor-schema-1 and gap-vendor-schema-2: each vendor is sent only the schema keywords it documents ---------------

LENGTHS = ("minLength", "maxLength")
#: The keywords OpenAI documents as unsupported for fine-tuned models, and the two exclusive bounds it does not settle for them.
FINE_TUNED_UNSUPPORTED = ("minLength", "maxLength", "pattern", "format", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
                          "patternProperties", "minItems", "maxItems")
SCHEMA_PARTS = ("wire_schema", "meeting", "rejection")
#: Google audits first, as in probe_gemini_rejection.py's second operator order.
GOOGLE_AUDITS_FIRST = {"intake": ["openai", "anthropic", "google"], "synthesis": ["openai", "anthropic", "google"], "audit": ["google", "anthropic", "openai"]}


@finding("gap-vendor-schema-1")
@pytest.mark.parametrize("part", SCHEMA_PARTS)
def test_gemini_receives_a_schema_it_can_compile(factory, monkeypatch, part):
    """The audit's probes expansion.py and probe_gemini_rejection.py (probes/audit/gaps2/vendor-schema), through the real
    Gemini adapter and, for the meetings, the real controller and worker over httpx.MockTransport. Class (a2): the flag is
    set before anything is built, and every request carries real_model_v0=True, as worker/tasks.py build_request gives it.

    wire_schema: the schema Gemini is sent carries no maxItems, no minItems above 1 and no minLength or maxLength, and the
    audit's unrolled-size proxy (31,245 at the base) stays far below that of the smallest schema publicly refused (1,081);
    a list longer than its local bound is still refused locally.
    meeting: probe_gemini_rejection.py's scenario. Gemini refuses any schema that still carries maxItems with its "too many
    states" 400, and Google audits first: Gemini's proposal and its audit must both be answered, so no perspective is lost.
    rejection: Gemini refuses every structured request (its limits shrank, say). The refusal must be provider_schema_rejected,
    with Gemini's own message kept with the attempt, and the audit must move to a vendor other than Google and the
    synthesizer, so the independent audit still completes; Anthropic's documented "Schema is too complex for compilation"
    400 must be provider_schema_rejected too.
    """
    monkeypatch.setenv(REAL_MODEL_FLAG, "1")
    if part == "wire_schema":
        response = {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": answer_text()}]}}], "usageMetadata": {"promptTokenCount": 10, "totalTokenCount": 20}}
        adapter, sent = capture("google", response)
        adapter.generate(request_for(real_model_v0=True))
        wire = sent[0]["generationConfig"].get("responseJsonSchema") or sent[0]["generationConfig"].get("responseSchema")
        schema = json.dumps(wire)
        bounds = schema.count('"maxItems"')
        assert_corrected(bounds == 0, f"Gemini receives the full local schema with {bounds} nested maxItems bounds, which its state-machine compiler rejects")
        counted = sorted({node["minItems"] for node in schema_nodes(wire) if node.get("minItems", 0) > 1})
        lengths = sorted({key for node in schema_nodes(wire) for key in LENGTHS if key in node})
        assert_corrected(not counted and not lengths, f"Gemini still receives counted or length bounds: minItems {counted}, {lengths}")
        proxy = unrolled_size(wire)
        assert_corrected(proxy * 4 <= SMALLEST_REFUSED_PROXY,
                         f"Gemini's schema unrolls to {proxy:,} leaf instances, against {SMALLEST_REFUSED_PROXY:,} for the smallest schema publicly refused as too complex")
        # A bound that is not sent is still enforced: an answer whose list is one longer than its local bound is refused.
        long_list = {**json.loads(answer_text()), "reference_ids": [f"evidence_extra_{index}" for index in range(41)]}
        adapter, _ = capture("google", {**response, "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": json.dumps(long_list)}]}}]})
        refused = failure_of(adapter, request_for(real_model_v0=True))
        assert_corrected(isinstance(refused, ProviderFailure) and refused.code == "schema_invalid",
                         f"A Gemini answer with 41 reference_ids, over the local bound of 40, is accepted: {refused!r}")
    elif part == "meeting":
        def refuse_bounds(provider, body):
            if provider == "google" and '"maxItems"' in json.dumps(sent_schema(provider, body)):
                return httpx.Response(400, json=GEMINI_TOO_MANY_STATES)
            return None

        meeting = schema_meeting(factory, monkeypatch, "gvs1_meeting", refuse_bounds, fallbacks=GOOGLE_AUDITS_FIRST)
        run, steps = meeting.run, meeting.steps
        lost = [(step.stage, step.error_code) for step in steps if step.provider == "google" and step.status != "succeeded"]
        assert_corrected(not lost, f"Gemini refuses the schema it is sent, so the meeting loses its Gemini steps {lost} and ends {run.status}/{run.stop_reason}")
        audits = [(step.provider, step.status) for step in steps if step.stage == "audit"]
        assert_corrected(("google", "succeeded") in audits and run.stop_reason != "independent_audit_incomplete_or_negative",
                         f"Google's independent audit is lost ({audits}); the meeting ends {run.status}/{run.stop_reason}")
    else:
        meeting = schema_meeting(factory, monkeypatch, "gvs1_rejection", lambda provider, body: httpx.Response(400, json=GEMINI_TOO_MANY_STATES) if provider == "google" else None,
                                 fallbacks=GOOGLE_AUDITS_FIRST)
        run, steps = meeting.run, meeting.steps
        attempts = failed_attempts(meeting, "google")
        codes = [attempt["error_code"] for attempt in attempts]
        assert codes, "Gemini was never sent a request"
        assert_corrected(set(codes) == {"provider_schema_rejected"}, f"Gemini's refusal of the schema is recorded as {codes}, the same as any rejected request")
        messages = {attempt.get("vendor_message") for attempt in attempts}
        assert_corrected(messages == {GEMINI_TOO_MANY_STATES["error"]["message"]}, f"Gemini's own words are not kept with its refused attempts: {messages}")
        synthesizer = next((step.provider for step in steps if step.stage == "synthesis" and step.status == "succeeded"), None)
        audits = [(step.provider, step.status) for step in steps if step.stage == "audit"]
        moved = [(event.payload["original_provider"], event.payload["provider"], event.payload["reason"]) for event in meeting.events if event.event_type == "role.reassigned"]
        assert_corrected(any(status == "succeeded" and provider not in {"google", synthesizer} for provider, status in audits)
                         and ("google", "anthropic", "provider_schema_rejected") in moved and run.stop_reason != "independent_audit_incomplete_or_negative",
                         f"Google's refused audit does not move to another vendor (audits {audits}, reassignments {moved}); the meeting ends {run.status}/{run.stop_reason}")
        adapter = HTTPProvider("anthropic", adapter_configuration("anthropic"), api_key="synthetic-key",
                               transport=httpx.MockTransport(lambda request: httpx.Response(400, json=ANTHROPIC_TOO_COMPLEX)))
        refused = failure_of(adapter, request_for(real_model_v0=True))
        assert_corrected(isinstance(refused, ProviderFailure) and refused.code == "provider_schema_rejected"
                         and getattr(refused, "vendor_message", None) == "Schema is too complex for compilation.",
                         f"Anthropic's 'Schema is too complex for compilation' 400 is {getattr(refused, 'code', refused)!r}, the same as any rejected request")


@finding("gap-vendor-schema-2")
@pytest.mark.parametrize("part", SCHEMA_PARTS)
def test_openai_receives_only_the_length_keywords_it_accepts(factory, monkeypatch, part):
    """The audit's vendor-schema probes for OpenAI (probes/audit/gaps2/vendor-schema: check_rules.py, and the critic's probe
    whose re-run is rerun_probe_schema_rejection.out), through the real OpenAI adapter and, for the meetings, the real
    controller and worker. Class (a2): the flag is set, and every request carries real_model_v0=True.

    wire_schema: OpenAI's strict schema carries no minLength or maxLength unless the operator configuration records a
    conformance probe that accepted both, for the pinned model and this very schema; with such a record they are sent as
    the local schema states them, a record for another model or another schema sends none, and a fine-tuned model ("ft:")
    is sent none of the keywords OpenAI documents as unsupported for fine-tuned models.
    meeting: the critic's scenario. OpenAI refuses any strict schema that carries minLength ("'minLength' is not
    permitted"), and every meeting's intake is OpenAI's: the meeting must not fail at intake after one call.
    rejection: OpenAI refuses every strict schema with invalid_json_schema (a fine-tuned model, an older snapshot or a
    validator change). The refusal must be provider_schema_rejected, with OpenAI's own message kept with the attempt, and
    intake must move to another vendor, so the meeting goes on to an independent audit instead of failing at intake.
    """
    monkeypatch.setenv(REAL_MODEL_FLAG, "1")
    if part == "wire_schema":
        response = {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": answer_text()}]}],
                    "usage": {"input_tokens": 10, "output_tokens": 10}}

        def sent_to(model: str = "current-flagship", **capability) -> dict:
            configuration = adapter_configuration("openai", **capability)
            configuration["models"]["openai"] = model
            sent = []
            adapter = HTTPProvider("openai", configuration, api_key="synthetic-key",
                                   transport=httpx.MockTransport(lambda request: sent.append(json.loads(request.content)) or httpx.Response(200, json=response)))
            adapter.generate(request_for(real_model_v0=True))
            return sent_schema("openai", sent[0])

        def lengths_of(schema: dict) -> list:
            return sorted((key, node[key]) for node in schema_nodes(schema) for key in LENGTHS if key in node)

        sites = lengths_of(sent_to())
        assert_corrected(not sites, f"OpenAI's strict schema carries {len(sites)} minLength and maxLength sites, although no recorded probe shows that the "
                                    "pinned model accepts them (a December 2025 request was refused: 'minLength' is not permitted)")
        from round_robin.providers.http import _output_schema, flagged_wire_schemas
        from round_robin.providers.structured import schema_digest

        record = {"model": "current-flagship", "keywords": ["minLength", "maxLength"], "schema_sha256": schema_digest(flagged_wire_schemas()["openai-length-keywords"]),
                  "verified_at": "2026-12-16T00:00:00+00:00", "evidence_version": "synthetic-acceptance-probe"}
        probed = lengths_of(sent_to(schema_acceptance=record))
        assert_corrected(probed and probed == lengths_of(_output_schema()), f"A recorded probe for the pinned model does not send the local lengths: {len(probed)} sites")
        unproven = {"another model": lengths_of(sent_to(schema_acceptance={**record, "model": "another-model"})),
                    "another schema": lengths_of(sent_to(schema_acceptance={**record, "schema_sha256": "0" * 64})),
                    "one keyword": lengths_of(sent_to(schema_acceptance={**record, "keywords": ["minLength"]}))}
        assert_corrected(not any(unproven.values()), f"Lengths are sent on a probe that does not cover them: {sorted(name for name, found in unproven.items() if found)}")
        fine_tuned = "ft:gpt-4.1-nano-2025-04-14:synthetic-org::abc123"
        unsupported = sorted({key for node in schema_nodes(sent_to(fine_tuned, schema_acceptance={**record, "model": fine_tuned})) for key in FINE_TUNED_UNSUPPORTED if key in node})
        assert_corrected(not unsupported, f"A fine-tuned OpenAI model is sent {unsupported}, which OpenAI documents as unsupported for fine-tuned models")
    elif part == "meeting":
        def refuse_lengths(provider, body):
            if provider == "openai" and '"minLength"' in json.dumps(sent_schema(provider, body)):
                return httpx.Response(400, headers={"x-request-id": "req_schema"}, json=OPENAI_MIN_LENGTH_REFUSED)
            return None

        meeting = schema_meeting(factory, monkeypatch, "gvs2_meeting", refuse_lengths)
        run = meeting.run
        refused = [(step.stage, step.error_code) for step in meeting.steps if step.provider == "openai" and step.status != "succeeded"]
        assert_corrected(not refused and run.stop_reason != "intake_unavailable",
                         f"OpenAI refuses the minLength and maxLength it is sent ({refused}), and the meeting ends {run.status}/{run.stop_reason}")
    else:
        meeting = schema_meeting(factory, monkeypatch, "gvs2_rejection",
                                 lambda provider, body: httpx.Response(400, headers={"x-request-id": "req_schema"}, json=OPENAI_MIN_LENGTH_REFUSED) if provider == "openai" else None)
        run, steps = meeting.run, meeting.steps
        attempts = failed_attempts(meeting, "openai")
        codes = [attempt["error_code"] for attempt in attempts]
        assert codes, "OpenAI was never sent a request"
        assert_corrected(set(codes) == {"provider_schema_rejected"}, f"OpenAI's refusal of the schema is recorded as {codes}, the same as any rejected request; "
                                                                     f"the meeting ends {run.status}/{run.stop_reason}")
        messages = {attempt.get("vendor_message") for attempt in attempts}
        assert_corrected(messages == {OPENAI_MIN_LENGTH_REFUSED["error"]["message"]}, f"OpenAI's own words are not kept with its refused attempts: {messages}")
        intake = [(step.provider, step.status) for step in steps if step.stage == "intake"]
        moved = [(event.payload["original_provider"], event.payload["provider"], event.payload["reason"]) for event in meeting.events if event.event_type == "role.reassigned"]
        synthesizer = next((step.provider for step in steps if step.stage == "synthesis" and step.status == "succeeded"), None)
        audited = [step.provider for step in steps if step.stage == "audit" and step.status == "succeeded"]
        assert_corrected(intake == [("anthropic", "succeeded")] and ("openai", "anthropic", "provider_schema_rejected") in moved
                         and run.stop_reason != "intake_unavailable" and audited and synthesizer and synthesizer not in audited,
                         f"OpenAI's refused intake does not move to another vendor (intake {intake}, reassignments {moved}, audits {audited}); "
                         f"the meeting ends {run.status}/{run.stop_reason}")


@finding("gap-vendor-data-privacy-1")
def test_a_live_configuration_must_record_each_vendors_no_training_terms():
    from test_provider_configuration import synthetic_configuration
    from round_robin.schemas.provider_configuration import ProviderConfiguration

    configuration = synthetic_configuration()
    try:
        ProviderConfiguration.model_validate(configuration)
        problems = None
    except ValidationError as error:
        problems = [f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}" for item in error.errors()]
    assert_corrected(problems is not None, "A live provider configuration is accepted with no record that each vendor account runs on no-training, paid-tier terms")
    # The rejection must be about the missing record, not some unrelated change to the configuration.
    unrelated = [problem for problem in problems or [] if not DATA_TERMS.search(problem)]
    assert_corrected(not unrelated, f"The configuration is rejected, but not for its missing vendor data-terms record: {unrelated}")


@finding("SESSION-RUNTIME-02")
def test_preflight_refuses_input_the_configured_adapter_must_reject(factory):
    from test_provider_configuration import synthetic_configuration
    from round_robin.api.preflight import input_packet_error

    body = meeting_brief().model_dump(mode="json")
    body.update(background="x" * 12000, goal="g" * 4000, question="q" * 4000)
    run_id = seed(factory, brief=DraftBrief.model_validate(body), suffix="rt2")
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        advance_run(session, run)
        step = session.scalar(select(Step).where(Step.run_id == run.id))
        request = build_request(session, run, step)
        preflight_error = input_packet_error(session, run.meeting_id, run.owner_id, run.input_snapshot, [], [])
    adapter = HTTPProvider("openai", {**synthetic_configuration(), "mode": "live"}, api_key="synthetic")
    try:
        adapter.conservative_bound(request)
        admitted = "fits"
    except ProviderFailure as failure:
        admitted = failure.code
    assert admitted == "context_limit"
    assert_corrected(preflight_error is not None, "Preflight accepts a brief whose intake the configured 32,768-token context must reject before any model work")


@finding("SESSION-RUNTIME-03")
def test_pre_send_recovery_never_retries_a_provider_that_already_failed(factory, monkeypatch):
    monkeypatch.setenv(REAL_MODEL_FLAG, "1")
    run_id = seed(factory, suffix="rt3")
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
        identity = session.scalar(select(Step.id).where(Step.run_id == run_id))
    invocations = []

    class MissingConfiguration(SimulatedProvider):
        def conservative_bound(self, request):
            invocations.append(self.provider)
            raise ProviderFailure("provider_configuration_invalid", may_have_sent=False)

    registry = {"openai": MissingConfiguration("openai"), "anthropic": MissingConfiguration("anthropic"), "google": SimulatedProvider("google")}
    for _ in range(3):
        execute_step(identity, session_factory=factory, adapter_registry=registry)
    with factory() as session:
        assert session.get(Run, run_id).configuration["fallbacks"]["intake"] == ["openai", "anthropic", "google"]
    assert_corrected(len(invocations) == len(set(invocations)),
                     f"Pre-send recovery cycles back to a provider that already failed: {invocations}; healthy Google calls={registry['google'].calls}")


#: Error bodies in each vendor's documented shape (providers/error_classifier.py lists the references, read 2026-12-16).
GEMINI_RATE_LIMIT = {"error": {"code": 429, "message": "You exceeded your current quota. Please retry in 37s.", "status": "RESOURCE_EXHAUSTED", "details": [
    {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [
        {"quotaMetric": "generativelanguage.googleapis.com/generate_content_requests", "quotaId": "GenerateRequestsPerMinutePerProjectPerModel"}]},
    {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "37s"}]}}
OPENAI_INSUFFICIENT_QUOTA = {"error": {"message": "You exceeded your current quota, please check your plan and billing details.",
                                       "type": "insufficient_quota", "param": None, "code": "insufficient_quota"}}
OPENAI_RATE_LIMIT = {"error": {"message": "Rate limit reached for requests.", "type": "requests", "param": None, "code": "rate_limit_exceeded"}}
ANTHROPIC_OVERLOADED = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}, "request_id": "req_overloaded"}


@finding("real-llm-robustness-10")
def test_provider_retry_hints_are_honoured_and_an_exhausted_quota_is_never_retried(factory, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime
    from types import SimpleNamespace

    from register_support import allow_live_configuration, fund, http_advisers, vendor_configuration
    from round_robin.database.models import Event
    from round_robin.orchestration.policies import plan_recovery

    def vendor_failure(provider, status, body, headers=None):
        sent = []
        adapter = HTTPProvider(provider, adapter_configuration(provider), api_key="synthetic-key", transport=httpx.MockTransport(
            lambda request: sent.append(request) or httpx.Response(status, headers=headers or {}, json=body)))
        outcome = failure_of(adapter, request_for("synthesis"))
        assert isinstance(outcome, ProviderFailure) and len(sent) == 1
        return outcome

    def recovery(stage, provider, failure):
        # A step after its first call, with 450 of the run's 600 active seconds left (the audit's probe_f10).
        run = SimpleNamespace(configuration={"limits": {"max_calls_per_step": 2, "active_seconds": 600}, "finish_policy": {"reserved_active_seconds": 190},
                                             "fallbacks": {name: ["openai", "anthropic", "google"] for name in ("intake", "synthesis", "audit")}},
                              active_seconds=150, active_started_at=None)
        step = SimpleNamespace(stage=stage, provider=provider, calls=1, infrastructure_claims=1)
        return plan_recovery(run, step, failure, logical_calls=1, logical_claims=1)

    def shown(recovered):
        return f"retry={recovered.retry} after {recovered.delay_seconds} s on {recovered.fallback_provider or 'the same provider'}"

    gemini = vendor_failure("google", 429, GEMINI_RATE_LIMIT)
    assert_corrected((gemini.code, gemini.retryable, gemini.retry_after) == ("rate_limit", True, 37),
                     f"Gemini's 429 RESOURCE_EXHAUSTED asks for 37 s in RetryInfo.retryDelay, but the adapter gives {gemini.code}, retry_after={gemini.retry_after}")
    quota = vendor_failure("openai", 429, OPENAI_INSUFFICIENT_QUOTA)
    moved = recovery("synthesis", "openai", quota)
    assert_corrected((quota.code, quota.retryable) == ("credit_exhausted", False) and moved.retry and moved.fallback_provider not in (None, "openai"),
                     f"OpenAI's 429 insufficient_quota is a {'retryable' if quota.retryable else 'final'} {quota.code}, so the synthesis plans {shown(moved)} instead of moving to its fallback")
    overloaded = vendor_failure("anthropic", 529, ANTHROPIC_OVERLOADED, {"retry-after": "12"})
    retried = recovery("synthesis", "anthropic", overloaded)
    assert_corrected((overloaded.retry_after, retried.retry, retried.delay_seconds, retried.fallback_provider) == (12, True, 12, None),
                     f"Anthropic's 529 asks for 12 s in retry-after, but the adapter gives retry_after={overloaded.retry_after} and the synthesis plans {shown(retried)}")
    sent_at = datetime(2026, 12, 2, 7, 27, 30, tzinfo=timezone.utc)
    dated = vendor_failure("openai", 429, OPENAI_RATE_LIMIT, {"date": format_datetime(sent_at, usegmt=True),
                                                              "retry-after": format_datetime(sent_at + timedelta(seconds=30), usegmt=True)})
    assert_corrected(dated.retry_after == 30, f"A retry-after given as an HTTP date 30 s after the response is read as retry_after={dated.retry_after}")
    hinted = vendor_failure("openai", 429, OPENAI_RATE_LIMIT, {"retry-after": "3600"})
    synthesis, proposal = recovery("synthesis", "openai", hinted), recovery("proposal", "openai", hinted)
    assert_corrected(hinted.retry_after == 3600 and synthesis.retry and synthesis.delay_seconds == 0 and synthesis.fallback_provider not in (None, "openai")
                     and not proposal.retry,
                     f"OpenAI asks for 3,600 s with 450 s left (retry_after={hinted.retry_after}); the synthesis plans {shown(synthesis)} and the proposal "
                     f"{shown(proposal)}, where the synthesis must move to its fallback at once and the proposal must make no second call")

    # probe_f10's reset-header case (x-ratelimit-reset-requests 45s alone), and OpenAI's documented rate-limit headers with
    # the requests limit exhausted: its remaining reads 0 and it resets in 1 s, while the token limit, not hit, resets in 6
    # minutes. The wait is the reset of the limit that was hit, so the proposal is retried after 1 s.
    reset_only = vendor_failure("openai", 429, OPENAI_RATE_LIMIT, {"x-ratelimit-reset-requests": "45s"})
    exhausted = vendor_failure("openai", 429, OPENAI_RATE_LIMIT, {"x-ratelimit-limit-requests": "60", "x-ratelimit-remaining-requests": "0",
                                                                  "x-ratelimit-reset-requests": "1s", "x-ratelimit-limit-tokens": "150000",
                                                                  "x-ratelimit-remaining-tokens": "149984", "x-ratelimit-reset-tokens": "6m0s"})
    paced = recovery("proposal", "openai", exhausted)
    assert_corrected(reset_only.retry_after == 45 and exhausted.retry_after == 1 and (paced.retry, paced.delay_seconds, paced.fallback_provider) == (True, 1, None),
                     f"OpenAI's x-ratelimit-reset-requests 45s gives retry_after={reset_only.retry_after}, and a requests limit that resets in 1 s (its remaining "
                     f"reads 0; the token limit, not hit, resets in 6 minutes) gives retry_after={exhausted.retry_after}, so the proposal plans {shown(paced)}")

    # The whole meeting: the synthesizer (OpenAI) answers its synthesis with the insufficient_quota 429 (probe_f10's part 3).
    allow_live_configuration(monkeypatch)
    run_id = seed(factory, suffix="rlr10", config=vendor_configuration())
    fund(factory)
    calls = []

    def respond(provider, stage, n):
        calls.append((provider, stage))
        return httpx.Response(429, json=OPENAI_INSUFFICIENT_QUOTA) if (provider, stage) == ("openai", "synthesis") else None

    drain(factory, http_advisers(vendor_configuration(), respond))
    with factory() as session:
        run = session.get(Run, run_id)
        steps = [(step.stage, step.provider, step.status, step.calls, step.error_code)
                 for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.stage.in_(["synthesis", "audit"])))]
        moves = [event.payload for event in session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "role.reassigned"))]
    assert_corrected(calls.count(("openai", "synthesis")) == 1 and run.status == "completed" and [move["reason"] for move in moves] == ["credit_exhausted"],
                     f"An exhausted OpenAI quota at synthesis is sent {calls.count(('openai', 'synthesis'))} times and the meeting ends "
                     f"{run.status}/{run.stop_reason} (synthesis and audit steps {steps}, reassignments {moves})")


#: A fast provider outage: openai's proposal fails at once with a 5xx twice and its synthesis once, three consecutive transient
#: failures within seconds, which open its circuit for 30 s (the audit's probe_f11_circuit_e2e.py, scenario A).
FAST_OUTAGE = {("proposal", 1): "transient", ("proposal", 2): "transient", ("synthesis", 1): "transient"}
CIRCUIT_PARTS = ("slow_probe", "fenced_probe", "proposal_waits")


@finding("orchestration-control-11")
@pytest.mark.parametrize("part", CIRCUIT_PARTS)
def test_a_half_open_circuit_is_decided_by_its_one_probe(factory, monkeypatch, part):
    """The audit's probes probe_f11_circuit_e2e.py (A-slow and B) and probe_circuit_halfopen.py, through the real controller
    and worker with simulated advisers, every rule on one simulated wall clock (register_support.wall_clock).

    slow_probe: the half-open probe, a synthesis retry after a 5xx that named a 31 s retry-after, times out after a 90 s
    request, more than 60 s after the streak that opened the circuit; the circuit must stay open, so the next meeting, whose
    openai calls all hang, moves its intake to another provider and completes instead of failing at intake.
    fenced_probe: the half-open probe, a meeting's openai intake, answers while its meeting is cancelled, so its result is
    fenced; the probe must still settle, so the next meeting's openai calls are sent, none refused as circuit_open.
    proposal_waits: a meeting starts while its provider's circuit is open for 30 s; its openai proposal, which has no
    fallback provider and plenty of time, must wait out the circuit and be sent, instead of failing as circuit_open.
    """
    from datetime import timedelta

    from register_support import PROVIDERS, OutageAdviser, run_on_clock, wall_clock
    from round_robin.database.models import Attempt, Event, ReportVersion

    clock = wall_clock(monkeypatch)
    healthy = {provider: OutageAdviser(provider, clock) for provider in ("anthropic", "google")}

    def meeting(run_id):
        with factory() as session:
            run = session.get(Run, run_id)
            steps = list(session.scalars(select(Step).where(Step.run_id == run_id).order_by(Step.created_at, Step.id)))
            events = [(event.event_type, event.payload) for event in session.scalars(select(Event).where(Event.run_id == run_id).order_by(Event.sequence))]
            report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id).order_by(ReportVersion.version.desc()).limit(1))
        return run, steps, events, report.content if report else None

    def refusals(steps, events):
        """Every attempt of a meeting that its provider's circuit refused: failed steps, moved roles and scheduled waits."""
        return ([f"{step.stage} {step.provider} failed" for step in steps if step.error_code == "circuit_open"]
                + [f"{payload['original_provider']} {kind} moved to {payload['provider']}" for kind, payload in events
                   if kind == "role.reassigned" and payload.get("reason") == "circuit_open"]
                + [f"{payload['retry_after_seconds']} s wait" for kind, payload in events
                   if kind == "step.retry_scheduled" and payload.get("error_code") == "circuit_open" and payload.get("retry_after_seconds", 0) > 0])

    if part == "slow_probe":
        first = seed(factory, suffix="first")
        openai = OutageAdviser("openai", clock, {**FAST_OUTAGE, ("synthesis", 1): ("transient", 31), ("synthesis", 2): ("timeout", 90)})
        assert run_on_clock(factory, {"openai": openai, **healthy}, first, clock) == "completed_with_limitations"
        # openai answers the intake, then fails its proposal twice and its synthesis once at once; the synthesis's retry is the probe.
        assert [stage for _, stage, _ in openai.sent] == ["intake", "proposal", "proposal", "synthesis", "synthesis"]
        streak, probe_sent, probe_failed = [sent for _, _, sent in openai.sent[1:4]], openai.sent[4][2], clock.now
        assert (probe_sent - streak[2]).total_seconds() >= 30 and (probe_failed - streak[1]).total_seconds() > 60
        clock.now += timedelta(seconds=1)
        second = seed(factory, suffix="second")
        hanging = OutageAdviser("openai", clock, hang=True)
        status = run_on_clock(factory, {"openai": hanging, **healthy}, second, clock)
        run, steps, events, _ = meeting(second)
        sent = [(stage, (sent - probe_failed).total_seconds()) for run_id, stage, sent in hanging.sent if run_id == second]
        failed_late = (probe_failed - streak[1]).total_seconds()
        assert_corrected(not [stage for stage, _ in sent if stage == "intake"],
                         f"The half-open probe failed slowly (a 90 s timeout recorded {failed_late:.0f} s after the streak's second failure) and closed the circuit "
                         f"instead of reopening it: the next meeting's intake was sent to the hanging provider {sum(stage == 'intake' for stage, _ in sent)} time(s), "
                         f"and the meeting ended {run.status} ({run.stop_reason})")
        assert_corrected(status in {"completed", "completed_with_limitations"} and run.stop_reason != "intake_unavailable",
                         f"After the slow probe failed, the next meeting ended {run.status} ({run.stop_reason})")
        assert_corrected(all(after >= 30 for _, after in sent),
                         f"A call was sent to the failing provider inside the circuit's reopened period: {sent} (stage, seconds after the probe failed)")
    elif part == "fenced_probe":
        opener = seed(factory, suffix="opener")
        openai = OutageAdviser("openai", clock, FAST_OUTAGE)
        assert run_on_clock(factory, {"openai": openai, **healthy}, opener, clock) in {"completed", "completed_with_limitations"}
        opened = openai.sent[-1][2]
        clock.now = opened + timedelta(seconds=31)
        probe_run = seed(factory, suffix="probe")

        def cancel_during_probe(provider, request):
            # The owner's Stop commits while the meeting's first openai call, the half-open probe, is in flight.
            if request.run_id == probe_run and request.stage == "intake":
                with factory() as session, session.begin():
                    run = lock_work_run(session, probe_run)
                    run.status, run.stop_reason = "cancel_requested", "user_cancellation"
                clock.now += timedelta(seconds=4)

        prober = OutageAdviser("openai", clock, during=cancel_during_probe)
        assert run_on_clock(factory, {"openai": prober, **healthy}, probe_run, clock) == "cancelled"
        with factory() as session:
            probe = session.scalar(select(Attempt).where(Attempt.run_id == probe_run))
            assert (probe.provider, probe.status, probe.response_json.get("content_discarded")) == ("openai", "succeeded", True)
        probed = clock.now
        clock.now += timedelta(seconds=6)
        victim = seed(factory, suffix="victim")
        later = OutageAdviser("openai", clock)
        status = run_on_clock(factory, {"openai": later, **healthy}, victim, clock)
        run, steps, events, _ = meeting(victim)
        refused = refusals(steps, events)
        proposal = next(step for step in steps if step.stage == "proposal" and step.role_slot_id == "openai")
        assert_corrected(not refused,
                         f"The half-open probe answered, but its result was fenced by its meeting's cancellation and never released the probe: "
                         f"{(clock.now - probed).total_seconds():.0f} s later the next meeting's openai attempts were refused as circuit_open: {refused}")
        assert_corrected(proposal.status == "succeeded" and [stage for run_id, stage, _ in later.sent if run_id == victim].count("proposal") == 1,
                         f"The next meeting's openai proposal ended {proposal.status} ({proposal.error_code}) with {proposal.calls} call(s) after the fenced "
                         f"probe, and the meeting {status} ({run.stop_reason})")
    else:
        opener = seed(factory, suffix="opener")
        openai = OutageAdviser("openai", clock, FAST_OUTAGE)
        assert run_on_clock(factory, {"openai": openai, **healthy}, opener, clock) in {"completed", "completed_with_limitations"}
        opened = openai.sent[-1][2]
        waiting = seed(factory, suffix="waiting")
        recovered = OutageAdviser("openai", clock)
        status = run_on_clock(factory, {"openai": recovered, **healthy}, waiting, clock)
        run, steps, events, report = meeting(waiting)
        proposal = next(step for step in steps if step.stage == "proposal" and step.role_slot_id == "openai")
        sent = [(sent - opened).total_seconds() for run_id, stage, sent in recovered.sent if run_id == waiting and stage == "proposal"]
        assert_corrected(proposal.status == "succeeded" and proposal.calls == 1,
                         f"A proposal with enough time, claimed while its provider's circuit was open for 30 s, ended {proposal.status} "
                         f"({proposal.error_code}) with {proposal.calls} call(s) instead of waiting out the circuit")
        assert_corrected(sent and all(after >= 30 for after in sent),
                         f"The proposal was sent {sent} s after its provider's circuit opened for 30 s")
        providers = (report or {}).get("assessment", {}).get("proposal_providers", [])
        assert_corrected(status in {"completed", "completed_with_limitations"} and sorted(providers) == sorted(PROVIDERS),
                         f"The meeting ended {status} ({run.stop_reason}) with proposals from {providers}")
