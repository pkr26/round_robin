"""The adapter's map of vendor outcomes (prompt-context-engineering-12, the audit's fix #8; docs/adr/0008).

Stop reasons, HTTP statuses, OpenAI cached-token pricing, the model the vendor reports, and the label of a total-deadline
expiry (NEW-FINDINGS N10). Every adapter runs over httpx.MockTransport with a synthetic key and provider-shaped responses
written from each vendor's public reference: nothing leaves the process. The registered check is
backend/tests/register/test_register_providers.py::test_stop_reasons_cached_tokens_and_the_reported_model_map_correctly;
these tests hold the rest of the acceptance: every documented stop reason maps to its class and spends no second call,
a 408 or 409 is retried once, an OpenAI cached success settles as reported at no more than its uncached cost, and the
total deadline is always a timeout.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
import json

import httpx
from hypothesis import given, settings, strategies as st
import pytest
from sqlalchemy import select

from backend.tests.register.register_support import PROVIDERS, allow_live_configuration, drain, fund, make_factory, seed
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Event, Run, Step
from round_robin.fixtures import sample_brief
from round_robin.orchestration.budget import operations_exposure
from round_robin.orchestration.circuits import TRANSIENT
from round_robin.orchestration.policies import MANUAL_RETRY_CODES
from round_robin.providers import http as adapters
from round_robin.providers.base import ProviderFailure, ProviderOutput, ProviderRequest
from round_robin.providers.http import HTTPProvider

INPUT_RATE, OUTPUT_RATE = Decimal("2"), Decimal("10")

#: Every stop reason each vendor documents and the class it must take, written from the public references (read
#: 2026-12-14): OpenAI Responses incomplete_details.reason; Anthropic Messages stop_reason; Gemini Candidate.finishReason.
DOCUMENTED = {
    "openai": {"max_output_tokens": "truncated", "content_filter": "refusal",
               "max_messages": "provider_stop", "steered": "provider_stop", "reasoning_deadline_exceeded": "provider_stop"},
    "anthropic": {"max_tokens": "truncated", "refusal": "refusal", "model_context_window_exceeded": "context_limit",
                  "tool_use": "provider_stop", "pause_turn": "provider_stop"},
    "google": {"MAX_TOKENS": "truncated", "CONTINUATION": "truncated", "SAFETY": "refusal", "RECITATION": "refusal", "BLOCKLIST": "refusal",
               "PROHIBITED_CONTENT": "refusal", "SPII": "refusal", "IMAGE_SAFETY": "refusal", "IMAGE_PROHIBITED_CONTENT": "refusal",
               "IMAGE_RECITATION": "refusal", "ESCALATION": "refusal", "PUP_LIMITED_DISABLED": "account_restricted",
               "FINISH_REASON_UNSPECIFIED": "provider_stop", "LANGUAGE": "provider_stop", "OTHER": "provider_stop", "MALFORMED_RESPONSE": "provider_stop",
               "MALFORMED_FUNCTION_CALL": "provider_stop", "UNEXPECTED_TOOL_CALL": "provider_stop", "TOO_MANY_TOOL_CALLS": "provider_stop",
               "MISSING_THOUGHT_SIGNATURE": "provider_stop", "IMAGE_OTHER": "provider_stop", "NO_IMAGE": "provider_stop"},
}
SUCCESS = {"openai": {"completed"}, "anthropic": {"end_turn", "stop_sequence"}, "google": {"STOP"}}


def adapter_configuration(provider: str) -> dict:
    return {"mode": "live", "funded": True, "models": {provider: "configured-alias"}, "anthropic_api_version": "2026-10-21",
            "capabilities": {provider: {"structured_text": True, "context_window_tokens": 400000}},
            "pricing": {provider: {"version": "synthetic-prices", "input_usd_per_million": str(INPUT_RATE), "output_usd_per_million": str(OUTPUT_RATE),
                                   "billable_output_bound_tokens": 8192, "reasoning_exposure_bounded": True}}}


def request_for(stage: str = "proposal", **changes) -> ProviderRequest:
    return ProviderRequest("run_outcomes", "step_outcomes", stage, stage, sample_brief().model_dump(mode="json"), [], [], frozenset({"evidence_owned"}),
                           changes.pop("max_output_tokens", 4096), changes.pop("timeout_seconds", 20), **changes)


def answer_text(stage: str = "proposal", references=("evidence_owned",)) -> str:
    return json.dumps(ProviderOutput(summary="Supplied facts remain conditional.", recommendation_option_id=None if stage == "intake" else "option_a",
                                     reference_ids=list(references), questions=[], assumptions=[], constraints=[],
                                     audit_passed=True if stage == "audit" else None, critical_defects=[], dissent=[]).model_dump(mode="json"))


def usage_for(provider: str, *, inputs: int = 3000, outputs: int = 400, **details) -> dict:
    if provider == "openai":
        return {"input_tokens": inputs, "output_tokens": outputs, "input_tokens_details": {"cached_tokens": 0, **details},
                "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": inputs + outputs}
    if provider == "anthropic":
        return {"input_tokens": inputs, "output_tokens": outputs, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
    return {"promptTokenCount": inputs, "candidatesTokenCount": outputs, "totalTokenCount": inputs + outputs}


def completed(provider: str, text: str, *, usage: dict | None = None, model: str | None = None) -> dict:
    """A successful answer in the vendor's documented shape."""
    usage = usage or usage_for(provider)
    if provider == "openai":
        body = {"id": "resp_ok", "object": "response", "status": "completed", "usage": usage,
                "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text, "annotations": []}]}]}
    elif provider == "anthropic":
        body = {"id": "msg_ok", "type": "message", "role": "assistant", "content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "usage": usage}
    else:
        body = {"responseId": "g_ok", "candidates": [{"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": "STOP"}], "usageMetadata": usage}
    if model is not None:
        body["modelVersion" if provider == "google" else "model"] = model
    return body


def stopped(provider: str, reason, text: str) -> dict:
    """An answer the vendor stopped for ``reason``, carrying ``text`` (a complete, valid answer, which must still be refused)."""
    usage = usage_for(provider, outputs=40)
    if provider == "openai":
        return {"id": "resp_stop", "object": "response", "status": "incomplete", "incomplete_details": {"reason": reason}, "usage": usage,
                "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text, "annotations": []}]}]}
    if provider == "anthropic":
        body = {"id": "msg_stop", "type": "message", "role": "assistant", "content": [{"type": "text", "text": text}], "stop_reason": reason, "usage": usage}
        if reason == "refusal":
            body["stop_details"] = {"type": "refusal", "category": "cyber", "explanation": None}
        return body
    return {"responseId": "g_stop", "candidates": [{"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": reason}], "usageMetadata": usage}


def capture(provider: str, response, *, status: int = 200):
    sent = []

    def handle(request):
        sent.append(json.loads(request.content))
        return httpx.Response(status, json=response)

    return HTTPProvider(provider, adapter_configuration(provider), transport=httpx.MockTransport(handle), api_key="synthetic-key"), sent


def outcome_of(adapter, request=None):
    try:
        return adapter.generate(request or request_for())
    except ProviderFailure as failure:
        return failure


# --- stop reasons ------------------------------------------------------------------------------------------------------

def test_the_adapter_classifies_every_stop_reason_each_vendor_documents():
    assert {provider: set(reasons) for provider, reasons in adapters.STOP_REASONS.items()} == {provider: set(reasons) for provider, reasons in DOCUMENTED.items()}
    # Only token-limit stops are truncations: the ladder's retries are for them alone (docs/adr/0007).
    truncations = {(provider, reason) for provider, reasons in adapters.STOP_REASONS.items() for reason, kind in reasons.items() if kind == "truncated"}
    assert truncations == {("openai", "max_output_tokens"), ("anthropic", "max_tokens"), ("google", "MAX_TOKENS"), ("google", "CONTINUATION")}


@pytest.mark.parametrize("provider, reason, kind", [(provider, reason, kind) for provider, reasons in DOCUMENTED.items() for reason, kind in reasons.items()])
def test_each_documented_stop_takes_its_class_in_one_request_and_records_why(provider, reason, kind):
    adapter, sent = capture(provider, stopped(provider, reason, answer_text()))
    outcome = outcome_of(adapter)
    assert isinstance(outcome, ProviderFailure) and len(sent) == 1
    assert outcome.code == kind and outcome.retryable is (kind == "truncated") and outcome.may_have_sent
    if kind == "truncated":
        assert outcome.truncation["reason"] == reason and outcome.stop_reason is None
    else:
        assert outcome.stop_reason == reason and outcome.truncation is None
    # The vendor billed the stopped call; its usage settles it as reported, never as unknown.
    expected = (Decimal(3000) * INPUT_RATE + Decimal(40) * OUTPUT_RATE) / Decimal(1_000_000)
    assert outcome.cost_usd == expected


UNDOCUMENTED = st.one_of(st.text(min_size=1, max_size=40), st.integers(), st.none(), st.booleans(), st.lists(st.text(max_size=4), max_size=2))


@settings(max_examples=60, deadline=None)
@given(provider=st.sampled_from(PROVIDERS), reason=UNDOCUMENTED)
def test_any_stop_a_vendor_does_not_document_fails_without_a_retry(provider, reason):
    if isinstance(reason, str) and (reason in DOCUMENTED[provider] or reason in SUCCESS[provider]):
        return
    adapter, sent = capture(provider, stopped(provider, reason, answer_text()))
    outcome = outcome_of(adapter)
    assert isinstance(outcome, ProviderFailure) and len(sent) == 1
    assert (outcome.code, outcome.retryable, outcome.truncation) == ("provider_stop", False, None)
    assert outcome.stop_reason == (reason if isinstance(reason, str) and adapters._identifier(reason) else None)


@pytest.mark.parametrize("status", ["failed", "cancelled", "queued", "in_progress", "unexpected"])
def test_an_openai_response_that_is_neither_complete_nor_incomplete_is_not_retried(status):
    response = completed("openai", answer_text())
    response["status"] = status
    adapter, sent = capture("openai", response)
    outcome = outcome_of(adapter)
    assert (outcome.code, outcome.retryable, outcome.stop_reason, len(sent)) == ("provider_stop", False, status, 1)


def test_an_incomplete_openai_response_without_a_reason_is_not_retried():
    response = stopped("openai", "max_output_tokens", answer_text())
    response.pop("incomplete_details")
    adapter, _ = capture("openai", response)
    outcome = outcome_of(adapter)
    assert (outcome.code, outcome.retryable, outcome.stop_reason) == ("provider_stop", False, None)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_successful_stop_is_still_an_answer(provider):
    for reason in sorted(SUCCESS[provider]):
        response = completed(provider, answer_text())
        if provider == "anthropic":
            response["stop_reason"] = reason
        adapter, sent = capture(provider, response)
        result = adapter.generate(request_for())
        assert result.output.recommendation_option_id == "option_a" and len(sent) == 1


def test_refusal_blocks_and_blocked_prompts_record_their_reason_and_are_not_retried():
    response = completed("openai", answer_text())
    response["output"][0]["content"] = [{"type": "refusal", "refusal": "I can't help with that."}]
    adapter, _ = capture("openai", response)
    refused = outcome_of(adapter)
    assert (refused.code, refused.retryable, refused.stop_reason) == ("refusal", False, "refusal")
    adapter, _ = capture("google", {"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}, "usageMetadata": usage_for("google", outputs=0)})
    blocked = outcome_of(adapter)
    assert (blocked.code, blocked.retryable, blocked.stop_reason) == ("refusal", False, "PROHIBITED_CONTENT")


# --- HTTP statuses -----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("status", range(300, 600))
def test_only_transient_statuses_are_retried(status):
    adapter = object.__new__(HTTPProvider)
    with pytest.raises(ProviderFailure) as error:
        adapter._http_failure(httpx.Response(status, headers={"retry-after": "7"}, content=b"synthetic-private-error"))
    # A 429 whose body names no rate limit is an exhausted credit or quota, which no retry clears (real-llm-robustness-10;
    # docs/adr/0019); a vendor's documented rate limit is retried (backend/tests/providers/test_retry_hints.py).
    expected = {408: "timeout", 409: "transient", 429: "credit_exhausted", 401: "authentication", 403: "authentication", 402: "credit_exhausted",
                404: "model_unavailable"}.get(status, "transient" if status >= 500 else "provider_rejected_request")
    assert error.value.code == expected
    assert error.value.retryable is (status in {408, 409} or status >= 500)
    assert "synthetic-private-error" not in str(error.value)


def test_a_timeout_or_conflict_is_a_transient_failure_everywhere_it_is_read():
    # The circuit counts it like any transient failure, and a moderator step it failed can still be retried by its owner.
    for code in ("timeout", "transient"):
        assert code in TRANSIENT and code in MANUAL_RETRY_CODES


# --- the model the vendor reports ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("provider, reported", [("openai", "gpt-reported-2026-11-01"), ("anthropic", "claude-reported-snapshot"),
                                                ("google", "gemini-reported-version")])
def test_the_model_the_vendor_reports_is_the_one_recorded(provider, reported):
    adapter, _ = capture(provider, completed(provider, answer_text(), model=reported))
    assert adapter.generate(request_for()).actual_model == reported


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("reported", [None, "", "a model with spaces", "x" * 129, 42, ["gpt"]])
def test_without_a_usable_reported_model_the_configured_one_is_recorded(provider, reported):
    response = completed(provider, answer_text())
    if reported is not None:
        response["modelVersion" if provider == "google" else "model"] = reported
    adapter, _ = capture(provider, response)
    assert adapter.generate(request_for()).actual_model == "configured-alias"


# --- OpenAI cached tokens ----------------------------------------------------------------------------------------------------

def uncached_cost(inputs: int, outputs: int) -> Decimal:
    return (Decimal(inputs) * INPUT_RATE + Decimal(outputs) * OUTPUT_RATE) / Decimal(1_000_000)


@pytest.mark.parametrize("cached", [1, 1024, 2047, 2048])
def test_a_cached_read_costs_what_the_call_would_cost_uncached(cached):
    adapter, _ = capture("openai", completed("openai", answer_text(), usage=usage_for("openai", inputs=2048, outputs=50, cached_tokens=cached)))
    result = adapter.generate(request_for())
    assert result.cost_usd == uncached_cost(2048, 50)
    # Within the reservation the call was authorized against, which is computed at the uncached rate.
    assert result.cost_usd <= adapter.conservative_bound(request_for())


def test_cache_writes_are_priced_at_the_published_write_tariff():
    # OpenAI's own usage example (developers.openai.com/api/docs/guides/prompt-caching): 12,000 input tokens of which 4,000
    # were read from the cache and 7,000 written, 3,000 for 30 minutes and 4,000 for 12 hours.
    usage = usage_for("openai", inputs=12000, outputs=500, cached_tokens=4000, cache_write_tokens=7000,
                      cache_write_tokens_details={"ttl_30m_tokens": 3000, "ttl_12h_tokens": 4000})
    adapter, _ = capture("openai", completed("openai", answer_text(), usage=usage))
    cost = adapter.generate(request_for()).cost_usd
    assert cost == ((Decimal(1000) + Decimal(4000) + Decimal(3000) * Decimal("1.25") + Decimal(4000) * Decimal("2.5")) * INPUT_RATE
                    + Decimal(500) * OUTPUT_RATE) / Decimal(1_000_000)
    # At least what OpenAI charges, a cached read being 0.1x of the input rate.
    charged = ((Decimal(1000) + Decimal(4000) * Decimal("0.1") + Decimal(3000) * Decimal("1.25") + Decimal(4000) * Decimal("2.5")) * INPUT_RATE
               + Decimal(500) * OUTPUT_RATE) / Decimal(1_000_000)
    assert cost >= charged
    # A write the response does not split is a 30-minute write: these requests never ask for the 12-hour lifetime.
    unsplit = usage_for("openai", inputs=12000, outputs=500, cached_tokens=4000, cache_write_tokens=7000)
    adapter, _ = capture("openai", completed("openai", answer_text(), usage=unsplit))
    assert adapter.generate(request_for()).cost_usd == ((Decimal(5000) + Decimal(7000) * Decimal("1.25")) * INPUT_RATE + Decimal(500) * OUTPUT_RATE) / Decimal(1_000_000)


@settings(max_examples=200, deadline=None)
@given(inputs=st.integers(0, 10 ** 9), outputs=st.integers(0, 10 ** 7), shares=st.tuples(st.floats(0, 1), st.floats(0, 1), st.floats(0, 1)),
       split=st.booleans(), read_multiplier=st.sampled_from([Decimal("0"), Decimal("0.05"), Decimal("0.1"), Decimal("0.5"), Decimal("1")]))
def test_openai_cache_usage_always_settles_at_or_above_what_openai_charges(inputs, outputs, shares, split, read_multiplier):
    cached = int(inputs * shares[0])
    short = int((inputs - cached) * shares[1])
    long_ = int((inputs - cached - short) * shares[2]) if split else 0
    details = {"cached_tokens": cached, "cache_write_tokens": short + long_}
    if split:
        details["cache_write_tokens_details"] = {"ttl_30m_tokens": short, "ttl_12h_tokens": long_}
    adapter = HTTPProvider("openai", adapter_configuration("openai"), api_key="synthetic-key")
    cost = adapter._cost({"input_tokens": inputs, "output_tokens": outputs, "input_tokens_details": details})
    ordinary = inputs - cached - short - long_
    assert cost == ((Decimal(ordinary + cached) + Decimal(short) * Decimal("1.25") + Decimal(long_) * Decimal("2.5")) * INPUT_RATE
                    + Decimal(outputs) * OUTPUT_RATE) / Decimal(1_000_000)
    charged = ((Decimal(ordinary) + Decimal(cached) * read_multiplier + Decimal(short) * Decimal("1.25") + Decimal(long_) * Decimal("2.5")) * INPUT_RATE
               + Decimal(outputs) * OUTPUT_RATE) / Decimal(1_000_000)
    assert charged <= cost <= (Decimal(inputs) * Decimal("2.5") * INPUT_RATE + Decimal(outputs) * OUTPUT_RATE) / Decimal(1_000_000)


@pytest.mark.parametrize("details", [
    {"cached_tokens": True}, {"cached_tokens": False}, {"cached_tokens": "0"}, {"cached_tokens": None}, {"cached_tokens": -1}, {"cached_tokens": 2 ** 63},
    {"cached_tokens": 2049}, {"cached_tokens": 1024, "cache_write_tokens": 1025}, {"cache_write_tokens": "7"},
    {"cache_write_tokens": 100, "cache_write_tokens_details": {"ttl_30m_tokens": 60, "ttl_12h_tokens": 30}},
    {"cache_write_tokens": 100, "cache_write_tokens_details": {"ttl_30m_tokens": 100, "ttl_12h_tokens": True}},
    {"cache_write_tokens": 100, "cache_write_tokens_details": [100, 0]},
], ids=lambda details: json.dumps(details))
def test_cache_counts_that_are_malformed_or_do_not_add_up_stay_unknown(details):
    adapter = HTTPProvider("openai", adapter_configuration("openai"), api_key="synthetic-key")
    assert adapter._cost({"input_tokens": 2048, "output_tokens": 50, "input_tokens_details": details}) is None


def test_usage_without_cache_details_is_uncached_and_unreadable_details_stay_unknown():
    adapter = HTTPProvider("openai", adapter_configuration("openai"), api_key="synthetic-key")
    assert adapter._cost({"input_tokens": 2048, "output_tokens": 50}) == uncached_cost(2048, 50)
    assert adapter._cost({"input_tokens": 2048, "output_tokens": 50, "input_tokens_details": {}}) == uncached_cost(2048, 50)
    assert adapter._cost({"input_tokens": 2048, "output_tokens": 50, "input_tokens_details": None}) is None


# --- the total deadline ------------------------------------------------------------------------------------------------------

class Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


class Body(httpx.SyncByteStream):
    """A response body whose chunk arrives ``late_by`` seconds after the request started (time passes before the
    adapter's after-chunk check, as when a TLS read returns just before the transport's own deadline)."""

    def __init__(self, data: bytes, clock: Clock, late_by: float):
        self.data, self.clock, self.late_by = data, clock, late_by

    def __iter__(self):
        self.clock.now += self.late_by
        yield self.data


def deadline_outcome(monkeypatch, data: bytes, late_by: float):
    clock = Clock()
    monkeypatch.setattr(adapters, "time", clock)
    adapter = HTTPProvider("openai", adapter_configuration("openai"), api_key="synthetic-key",
                           transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=Body(data, clock, late_by))))
    return outcome_of(adapter, request_for(timeout_seconds=20))


def test_a_body_that_arrives_after_the_total_deadline_is_a_timeout(monkeypatch):
    outcome = deadline_outcome(monkeypatch, json.dumps(completed("openai", answer_text())).encode(), late_by=20.001)
    assert (outcome.code, outcome.retryable, outcome.may_have_sent) == ("timeout", True, True)


def test_too_many_bytes_within_the_deadline_is_a_response_limit_and_late_ones_a_timeout(monkeypatch):
    monkeypatch.setattr(adapters, "MAX_RESPONSE_BYTES", 64)
    assert deadline_outcome(monkeypatch, b" " * 65, late_by=0).code == "response_limit"
    assert deadline_outcome(monkeypatch, b" " * 65, late_by=20.001).code == "timeout"
    # Within both limits the body is read and parsed: these 64 bytes are not a complete JSON document.
    assert deadline_outcome(monkeypatch, json.dumps(completed("openai", answer_text())).encode()[:64], late_by=19.9).code == "malformed_response"


# --- whole meetings: no second call for a stop, one retry for a timeout, cached calls settled as reported --------------------

def live_configuration(**extra) -> dict:
    configuration = run_configuration(Settings(), "simulated")
    configuration.update(mode="live", funded=True, anthropic_api_version="2026-10-21", **extra)
    for provider in PROVIDERS:
        configuration["models"][provider] = "configured-alias"
        configuration["capabilities"][provider] = {"structured_text": True, "context_window_tokens": 400000}
        configuration["pricing"][provider] = {"version": "synthetic-prices", "input_usd_per_million": str(INPUT_RATE),
                                              "output_usd_per_million": str(OUTPUT_RATE), "billable_output_bound_tokens": 4096,
                                              "reasoning_exposure_bounded": True}
    return configuration


class Vendors:
    """Each vendor's endpoint behind a MockTransport: a valid answer to every stage unless ``script`` returns another
    response for (provider, stage, n), n counting that vendor's calls for the stage; ``usage`` sets a successful answer's usage."""

    def __init__(self, script=None, usage=None):
        self.script = script or (lambda provider, stage, n: None)
        self.usage = usage or (lambda provider, stage, n: None)
        self.sent: list[tuple[str, str]] = []

    def calls(self, provider: str, stage: str) -> int:
        return self.sent.count((provider, stage))

    def transport(self, provider: str) -> httpx.MockTransport:
        def handle(request):
            body = json.loads(request.content)
            packet = body["input"][0]["content"] if provider == "openai" else body["messages"][0]["content"] if provider == "anthropic" else body["contents"][0]["parts"][0]["text"]
            stage = json.loads(packet)["stage"]
            self.sent.append((provider, stage))
            n = self.calls(provider, stage)
            scripted = self.script(provider, stage, n)
            if isinstance(scripted, httpx.Response):
                return scripted
            text = answer_text(stage, references=())
            return httpx.Response(200, json=scripted if scripted is not None else completed(provider, text, usage=self.usage(provider, stage, n)))
        return httpx.MockTransport(handle)


@pytest.fixture
def meeting(tmp_path, monkeypatch):
    allow_live_configuration(monkeypatch)
    made = []

    def run(vendors: Vendors, suffix: str, **configuration):
        factory = make_factory(tmp_path / suffix)
        made.append(factory)
        config = live_configuration(**configuration)
        run_id = seed(factory, suffix=suffix, config=config)
        fund(factory)
        registry = {provider: HTTPProvider(provider, config, transport=vendors.transport(provider), api_key="synthetic-key") for provider in PROVIDERS}
        drain(factory, registry)
        with factory() as session:
            return {"run": session.get(Run, run_id), "factory": factory,
                    "steps": list(session.scalars(select(Step).where(Step.run_id == run_id))),
                    "attempts": list(session.scalars(select(Attempt).where(Attempt.run_id == run_id))),
                    "events": [(event.event_type, event.payload) for event in session.scalars(select(Event).where(Event.run_id == run_id).order_by(Event.sequence))],
                    "operations": list(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id)))}

    yield run
    for factory in made:
        factory.kw["bind"].dispose()


STOPS = [("google", "proposal", "SPII", "refusal"), ("google", "proposal", "IMAGE_SAFETY", "refusal"), ("google", "proposal", "ESCALATION", "refusal"),
         ("google", "proposal", "LANGUAGE", "provider_stop"), ("google", "proposal", "OTHER", "provider_stop"),
         ("google", "proposal", "MALFORMED_RESPONSE", "provider_stop"), ("google", "proposal", "PUP_LIMITED_DISABLED", "account_restricted"),
         ("anthropic", "proposal", "model_context_window_exceeded", "context_limit"), ("openai", "intake", "content_filter", "refusal")]


@pytest.mark.parametrize("provider, stage, reason, kind", STOPS, ids=[f"{provider}-{stage}-{reason}" for provider, stage, reason, _ in STOPS])
def test_a_stop_no_resend_can_fix_spends_no_second_call(meeting, provider, stage, reason, kind):
    vendors = Vendors(lambda name, seen, n: stopped(name, reason, answer_text(seen, references=())) if (name, seen) == (provider, stage) else None)
    result = meeting(vendors, f"{provider}_{reason.lower()}")
    step = next(item for item in result["steps"] if (item.provider, item.stage) == (provider, stage))
    assert (step.status, step.error_code, step.calls) == ("failed", kind, 1)
    assert vendors.calls(provider, stage) == 1
    # No other vendor was asked to do this step instead: a refusal is never evaded, and only a moderator moves.
    assert not [payload for kind_, payload in result["events"] if kind_ == "role.reassigned"]
    attempt = next(item for item in result["attempts"] if item.step_id == step.id)
    assert attempt.response_json == {"error_code": kind, "stop_reason": reason}
    # The vendor billed it, and the usage it reported settles the attempt.
    assert attempt.usage_certainty == "reported" and Decimal(attempt.settled_usd) == uncached_cost(3000, 40)


def test_a_vendor_that_disabled_the_account_hands_a_moderator_role_to_its_fallback(meeting):
    vendors = Vendors(lambda name, stage, n: stopped(name, "PUP_LIMITED_DISABLED", answer_text(stage, references=())) if (name, stage) == ("google", "synthesis") else None)
    result = meeting(vendors, "account_restricted", moderators={"synthesis": "google"})
    step = next(item for item in result["steps"] if item.stage == "synthesis")
    assert (step.status, step.provider, step.calls) == ("succeeded", "openai", 2)
    assert vendors.calls("google", "synthesis") == 1 and vendors.calls("openai", "synthesis") == 1
    assert [payload for kind, payload in result["events"] if kind == "role.reassigned"] == [
        {"step_id": step.id, "original_provider": "google", "provider": "openai", "reason": "account_restricted"}]
    assert result["run"].status == "completed"


@pytest.mark.parametrize("status, code", [(408, "timeout"), (409, "transient")])
def test_a_timeout_or_conflict_response_is_retried_once(meeting, status, code):
    failing = httpx.Response(status, json={"error": {"message": "Synthetic status.", "type": "requests"}})
    vendors = Vendors(lambda name, stage, n: failing if (name, stage, n) == ("openai", "intake", 1) else None)
    result = meeting(vendors, f"retried_{status}")
    step = next(item for item in result["steps"] if item.stage == "intake")
    assert (step.status, step.calls) == ("succeeded", 2) and vendors.calls("openai", "intake") == 2
    assert [payload["error_code"] for kind, payload in result["events"] if kind == "step.retry_scheduled"] == [code]
    assert result["run"].status == "completed"


def test_a_timeout_that_repeats_is_not_sent_a_third_time(meeting):
    failing = httpx.Response(408, json={"error": {"message": "Synthetic status.", "type": "requests"}})
    vendors = Vendors(lambda name, stage, n: failing if (name, stage) == ("openai", "intake") else None)
    result = meeting(vendors, "timeout_twice")
    step = next(item for item in result["steps"] if item.stage == "intake")
    assert (step.status, step.error_code, step.calls) == ("failed", "timeout", 2) and vendors.calls("openai", "intake") == 2


def test_openai_calls_that_hit_the_prompt_cache_settle_as_reported_and_leave_no_unknown_exposure(meeting):
    def usage(provider, stage, n):
        if provider != "openai":
            return None
        if stage == "synthesis":
            return usage_for("openai", inputs=6000, outputs=500, cached_tokens=2048, cache_write_tokens=1024,
                             cache_write_tokens_details={"ttl_30m_tokens": 1024, "ttl_12h_tokens": 0})
        return usage_for("openai", inputs=6000, outputs=500, cached_tokens=3072)

    result = meeting(Vendors(usage=usage), "cached")
    assert result["run"].status == "completed"
    by_step = {step.id: step for step in result["steps"]}
    openai = [attempt for attempt in result["attempts"] if attempt.provider == "openai"]
    assert {by_step[attempt.step_id].stage for attempt in openai} >= {"intake", "proposal", "synthesis"}
    for attempt in openai:
        writes = Decimal(1024) * Decimal("1.25") - Decimal(1024) if by_step[attempt.step_id].stage == "synthesis" else Decimal(0)
        assert attempt.usage_certainty == "reported"
        assert Decimal(attempt.settled_usd) == uncached_cost(6000, 500) + writes * INPUT_RATE / Decimal(1_000_000)
    calls = [operation for operation in result["operations"] if operation.kind == "model"]
    assert calls and all(operation.status == "settled" for operation in calls)
    assert [operation.id for operation in result["operations"] if operation.status == "unknown"] == []
    # Nothing these calls cost is carried into the next day's cap (the finish hold is worker-dispatch-2's, not counted here).
    later = max(operation.authorized_at for operation in calls) + timedelta(days=1)
    assert operations_exposure(calls, now=later, period="daily") == 0
