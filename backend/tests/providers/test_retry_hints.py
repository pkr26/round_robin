"""Provider retry hints and quota exhaustion (real-llm-robustness-10; docs/adr/0019).

The acceptance of x-real-llm-robustness-10, written in each vendor's documented error shapes (providers/error_classifier.py
names the references, read 2026-12-16). Every case that does not depend on one implementation, the Hypothesis properties
included, takes the classifier as a parameter, and every recovery case the recovery planner (CLASSIFIERS and PLANNERS):
rd-11 adds its gateway's classifier and gateway/recovery.py's planner there, and the same cases run against them
unchanged. A classifier gives each failure's code, whether it may be retried on its provider, the wait the vendor named
and whether the vendor declined a retry (retry_declined). A few cases test one implementation on purpose: the adapter's
own reading of a response (an oversized, encoded or broken-off body, and the clock that an HTTP date without a Date
header is measured from), the pure function's own contract (any Mapping of headers, a vendor it does not know, and the
headers its source reads), and the legacy engine's own pieces (the codes its circuit breaker and manual Retry read, and
the whole meetings, which run it through the real adapters).

The work done on a response must stay bounded by its size, because it runs after the response has arrived, where the
call's total deadline no longer applies: the promptness cases send header values of 100,000 characters and bodies at
MAX_ERROR_BYTES, and backend/tests/integration/test_provider_transport.py sends a full header block over loopback TLS to
a call with a total deadline. Everything in this module runs offline over httpx.MockTransport with synthetic keys. The
registered check is
backend/tests/register/test_register_providers.py::test_provider_retry_hints_are_honoured_and_an_exhausted_quota_is_never_retried.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import gzip
import json
import math
from pathlib import Path
import re
import signal
import threading
import time
from types import SimpleNamespace

import httpx
from hypothesis import HealthCheck, given, settings, strategies as st
import pytest
from sqlalchemy import select

from backend.tests.register.register_support import PROVIDERS, allow_live_configuration, drain, fund, http_advisers, make_factory, seed, vendor_configuration
from round_robin.database.models import Attempt, Event, Run, Step
from round_robin.fixtures import sample_brief
from round_robin.orchestration.circuits import TRANSIENT
from round_robin.orchestration.policies import MANUAL_RETRY_CODES, plan_recovery
from round_robin.orchestration.protocol import pinned_policy, recovery_fits
from round_robin.providers import error_classifier
from round_robin.providers.base import ProviderFailure, ProviderRequest
from round_robin.providers.http import HTTPProvider

#: The time the pure classifier is told it is, for an HTTP date sent without a Date header.
NOW = datetime(2026, 12, 2, 7, 27, 30, tzinfo=timezone.utc)
MODERATORS = ("intake", "synthesis", "audit")
STAGES = ("intake", "proposal", "critique", "evidence_review", "revision", "synthesis", "audit")


# --- documented error bodies -------------------------------------------------------------------------------------------

def openai_error(code, kind, message="Synthetic OpenAI error.") -> dict:
    return {"error": {"message": message, "type": kind, "param": None, "code": code}}


def anthropic_error(kind, code=None, message="Synthetic Anthropic error.") -> dict:
    error = {"type": kind, "message": message}
    if code is not None:
        error["details"] = {"error_code": code}
    return {"type": "error", "error": error, "request_id": "req_synthetic"}


def quota_failure(quota_id, metric="generativelanguage.googleapis.com/generate_content_requests") -> dict:
    return {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [{"quotaMetric": metric, "quotaId": quota_id}]}


def retry_info(delay) -> dict:
    return {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay}


def google_error(status, name, *details, message="Synthetic Gemini API error.") -> dict:
    error = {"code": status, "message": message, "status": name}
    if details:
        error["details"] = list(details)
    return {"error": error}


GEMINI_PER_MINUTE = google_error(429, "RESOURCE_EXHAUSTED", quota_failure("GenerateRequestsPerMinutePerProjectPerModel-FreeTier"),
                                 {"@type": "type.googleapis.com/google.rpc.Help", "links": [{"description": "Quotas", "url": "https://ai.google.dev/gemini-api/docs/rate-limits"}]},
                                 retry_info("37s"))
#: The audit's probes send OpenAI's rate limit with error.type "requests"; only error.code is read for a rate limit (the
#: type only for a billing signal), and RATE_LIMIT_SHAPES also sends the documented rate_limit_error type.
OPENAI_RATE_LIMIT = openai_error("rate_limit_exceeded", "requests", "Rate limit reached for requests.")
ANTHROPIC_RATE_LIMIT = anthropic_error("rate_limit_error", message="Number of request tokens has exceeded your per-minute rate limit.")
#: Anthropic's documented spend-cap answer (platform.claude.com/docs/en/api/rate-limits, "Reaching your spend cap").
ANTHROPIC_SPEND_CAP = anthropic_error("rate_limit_error", "enforced_spend_limit_reached",
                                      "You have reached your API usage limits: your organization has crossed its monthly API usage threshold.")


def body_of(document) -> bytes:
    return document if isinstance(document, bytes) else json.dumps(document).encode()


# --- the classifiers and planners under test ----------------------------------------------------------------------------

def adapter_configuration(provider: str) -> dict:
    return {"mode": "live", "funded": True, "models": {provider: "configured-alias"}, "anthropic_api_version": "2026-10-21",
            "capabilities": {provider: {"structured_text": True, "context_window_tokens": 400000}},
            "pricing": {provider: {"version": "synthetic-prices", "input_usd_per_million": "2", "output_usd_per_million": "10",
                                   "billable_output_bound_tokens": 8192, "reasoning_exposure_bounded": True}}}


def request_for(stage: str = "synthesis") -> ProviderRequest:
    return ProviderRequest("run_hints", "step_hints", stage, stage, sample_brief().model_dump(mode="json"), [], [], frozenset({"evidence_owned"}), 4096, 20)


def through_the_adapter(provider, status, headers, body):
    """The real HTTPProvider (providers/http.py) answered by the vendor's response: the failure generate raises."""
    sent = []

    def answer(request):
        sent.append(request)
        return httpx.Response(status, headers=headers, content=b"" if body is None else body_of(body))

    adapter = HTTPProvider(provider, adapter_configuration(provider), transport=httpx.MockTransport(answer), api_key="synthetic-key")
    with pytest.raises(ProviderFailure) as raised:
        adapter.generate(request_for())
    assert len(sent) == 1
    return raised.value


def the_pure_classifier(provider, status, headers, body):
    """providers/error_classifier.classify, given the body the adapter reads (None for none)."""
    return error_classifier.classify(provider, status, httpx.Headers(headers), None if body is None else body_of(body), now=NOW.timestamp())


#: Each takes (provider, status, headers, body) and returns the failure as an object with code, retryable, retry_after and
#: retry_declined (True when the vendor said not to retry a failure that is otherwise retried).
CLASSIFIERS = {"http-adapter": through_the_adapter, "error-classifier": the_pure_classifier}


def legacy_planner(stage, provider, failure, *, remaining=450.0, synthesizer=None):
    """orchestration/policies.plan_recovery for a step after its first call, with ``remaining`` of 600 active seconds left
    and every role's fallbacks in the default order (api/preflight.py run_configuration)."""
    run = SimpleNamespace(configuration={"limits": {"max_calls_per_step": 2, "active_seconds": 600}, "finish_policy": {"reserved_active_seconds": 190},
                                         "fallbacks": {name: list(PROVIDERS) for name in MODERATORS}},
                          active_seconds=600 - remaining, active_started_at=None)
    step = SimpleNamespace(stage=stage, provider=provider, calls=1, infrastructure_claims=1)
    return plan_recovery(run, step, failure, synthesizer=synthesizer, logical_calls=1, logical_claims=1)


#: Each takes (stage, provider, failure, remaining=..., synthesizer=...) and returns retry, delay_seconds, fallback_provider.
PLANNERS = {"legacy-policies": legacy_planner}


@pytest.fixture(params=sorted(CLASSIFIERS))
def classify(request):
    return CLASSIFIERS[request.param]


@pytest.fixture(params=sorted(PLANNERS))
def plan(request):
    return PLANNERS[request.param]


def verdict(failure) -> tuple:
    return failure.code, failure.retryable, failure.retry_after


def fits(stage, remaining, wait) -> bool:
    # The rule the worker sends by (docs/adr/0010), under the version legacy_planner's run pins (none frozen: the legacy one).
    return recovery_fits(stage=stage, remaining_seconds=remaining, wait_seconds=wait, reserved_finish_seconds=190, policy=pinned_policy({}))


# --- the acceptance ----------------------------------------------------------------------------------------------------

def test_a_gemini_rate_limit_waits_the_retry_delay_it_names(classify, plan):
    failure = classify("google", 429, {}, GEMINI_PER_MINUTE)
    assert verdict(failure) == ("rate_limit", True, 37)
    recovered = plan("proposal", "google", failure)
    assert (recovered.retry, recovered.delay_seconds, recovered.fallback_provider) == (True, 37, None)


@pytest.mark.parametrize("stage", MODERATORS)
def test_an_openai_insufficient_quota_is_an_exhausted_credit_that_moves_a_moderator_to_its_fallback(classify, plan, stage):
    failure = classify("openai", 429, {}, openai_error("insufficient_quota", "insufficient_quota",
                                                       "You exceeded your current quota, please check your plan and billing details."))
    assert verdict(failure) == ("credit_exhausted", False, None)
    recovered = plan(stage, "openai", failure, synthesizer="anthropic" if stage == "audit" else None)
    assert recovered.retry and recovered.delay_seconds == 0
    assert recovered.fallback_provider == ("google" if stage == "audit" else "anthropic")


@pytest.mark.parametrize("stage", ["proposal", "critique", "evidence_review", "revision"])
def test_an_exhausted_credit_gives_any_other_role_no_second_call(classify, plan, stage):
    failure = classify("openai", 429, {}, openai_error("insufficient_quota", "insufficient_quota"))
    assert not plan(stage, "openai", failure).retry


def test_an_anthropic_overload_is_retried_after_the_retry_after_it_names(classify, plan):
    failure = classify("anthropic", 529, {"retry-after": "12"}, anthropic_error("overloaded_error", message="Overloaded"))
    assert verdict(failure) == ("transient", True, 12)
    recovered = plan("synthesis", "anthropic", failure)
    assert (recovered.retry, recovered.delay_seconds, recovered.fallback_provider) == (True, 12, None)


@pytest.mark.parametrize("offset", [0, 1, 30, 599, 601, 7200])
def test_a_retry_after_given_as_an_http_date_is_honoured(classify, offset):
    sent = NOW + timedelta(minutes=5)
    headers = {"date": format_datetime(sent, usegmt=True), "retry-after": format_datetime(sent + timedelta(seconds=offset), usegmt=True)}
    assert verdict(classify("openai", 429, headers, OPENAI_RATE_LIMIT)) == ("rate_limit", True, offset)


def test_an_http_date_that_has_passed_asks_for_no_wait(classify):
    sent = NOW + timedelta(minutes=5)
    headers = {"date": format_datetime(sent, usegmt=True), "retry-after": format_datetime(sent - timedelta(seconds=40), usegmt=True)}
    assert verdict(classify("anthropic", 429, headers, ANTHROPIC_RATE_LIMIT)) == ("rate_limit", True, 0)


def test_an_http_date_without_a_date_header_is_measured_from_the_time_it_arrived():
    # The pure classifier is told the time; the adapter reads the clock when the response arrives.
    headers = {"retry-after": format_datetime(NOW + timedelta(seconds=90), usegmt=True)}
    assert the_pure_classifier("openai", 429, headers, OPENAI_RATE_LIMIT).retry_after == 90
    arrival = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=90)
    waited = through_the_adapter("openai", 429, {"retry-after": format_datetime(arrival, usegmt=True)}, OPENAI_RATE_LIMIT).retry_after
    assert 80 <= waited <= 90
    # An unreadable Date header is no reference: the time of arrival is.
    unusable = {"date": "yesterday", "retry-after": format_datetime(NOW + timedelta(seconds=45), usegmt=True)}
    assert the_pure_classifier("openai", 429, unusable, OPENAI_RATE_LIMIT).retry_after == 45


@pytest.mark.parametrize("hint", [271, 600, 3600, 86400, 10 ** 9])
def test_a_hint_longer_than_the_time_left_moves_a_moderator_at_once_and_skips_any_other_role(classify, plan, hint):
    failure = classify("openai", 429, {"retry-after": str(hint)}, OPENAI_RATE_LIMIT)
    assert verdict(failure) == ("rate_limit", True, hint)
    # With 450 s left a synthesis's retry fits a wait of up to 270 s (its minimum viable 60 s before the 95 s tail and the
    # 25 s margin); a longer wait never shortens to a retry sooner than the vendor allows.
    assert not fits("synthesis", 450, hint) and fits("synthesis", 450, 0)
    moved = plan("synthesis", "openai", failure)
    assert (moved.retry, moved.delay_seconds, moved.fallback_provider) == (True, 0, "anthropic")
    assert not plan("proposal", "openai", failure).retry


def test_a_hint_that_fits_exactly_is_waited_for_and_one_second_more_is_not(classify, plan):
    waited = plan("synthesis", "openai", classify("openai", 429, {"retry-after": "270"}, OPENAI_RATE_LIMIT))
    assert (waited.retry, waited.delay_seconds, waited.fallback_provider) == (True, 270, None)
    moved = plan("synthesis", "openai", classify("openai", 429, {"retry-after": "271"}, OPENAI_RATE_LIMIT))
    assert (moved.retry, moved.delay_seconds, moved.fallback_provider) == (True, 0, "anthropic")


def test_a_failure_that_named_no_wait_keeps_its_former_rule(plan):
    # With 181 s left a synthesis retry fits no 2.5 s wait (it needs 182.5 s) but a call sent at once would: with no wait
    # named, the role stops as before rather than moving; with the same wait named by the vendor, it moves.
    assert fits("synthesis", 181, 0) and not fits("synthesis", 181, 2.5)
    assert not plan("synthesis", "openai", ProviderFailure("transient", retryable=True), remaining=181).retry
    moved = plan("synthesis", "openai", ProviderFailure("transient", retryable=True, retry_after=2.5), remaining=181)
    assert (moved.retry, moved.delay_seconds, moved.fallback_provider) == (True, 0, "anthropic")


def test_a_moderator_moves_only_to_a_fallback_that_fits_and_never_audits_its_own_synthesis(plan):
    failure = ProviderFailure("rate_limit", retryable=True, retry_after=3600)
    # With too little time even a fallback sent at once does not fit, so no second call is made.
    assert not plan("synthesis", "openai", failure, remaining=100).retry
    # The audit skips its own provider and the synthesizer.
    assert plan("audit", "anthropic", failure, synthesizer="openai").fallback_provider == "google"


# --- each vendor's documented error shapes -------------------------------------------------------------------------------

QUOTA_SHAPES = [
    ("openai", openai_error("insufficient_quota", "insufficient_quota")),
    ("openai", openai_error("credit_balance_exhausted", "insufficient_quota")),
    ("openai", openai_error("organization_spend_limit_exceeded", "insufficient_quota")),
    ("openai", openai_error("project_spend_limit_exceeded", "insufficient_quota")),
    ("openai", openai_error("api_key_spend_limit_exceeded", "insufficient_quota")),
    ("openai", openai_error("organization_usage_limit_exceeded", "insufficient_quota")),
    # A billing type outranks a rate-limit code: retrying cannot restore access.
    ("openai", openai_error("rate_limit_exceeded", "insufficient_quota")),
    ("anthropic", ANTHROPIC_SPEND_CAP),
    ("anthropic", anthropic_error("rate_limit_error", "contract_spend_limit_reached")),
    ("anthropic", anthropic_error("rate_limit_error", "linked_organization_spend_limit_reached")),
    ("anthropic", anthropic_error("rate_limit_error", "linked_organization_billing_unavailable")),
    ("google", google_error(429, "RESOURCE_EXHAUSTED", quota_failure("GenerateRequestsPerDayPerProjectPerModel-FreeTier"), retry_info("52s"))),
    ("google", google_error(429, "RESOURCE_EXHAUSTED", quota_failure("GenerateContentRequestsPerProject", metric="generativelanguage.googleapis.com/requests_per_day"))),
    ("google", google_error(429, "RESOURCE_EXHAUSTED", quota_failure("GenerateRequestsPerMinutePerProjectPerModel"), quota_failure("TokensPerMonthPerProject"))),
    # The Interactions API's string code for the daily quota (aistudio.google.com/docs/api-errors).
    ("google", {"error": {"code": "quota_exceeded", "message": "Daily quota exceeded."}}),
]


@pytest.mark.parametrize("provider, body", QUOTA_SHAPES, ids=[f"{provider}-{index}" for index, (provider, _) in enumerate(QUOTA_SHAPES)])
def test_an_exhausted_balance_spend_limit_or_daily_quota_is_never_retried(classify, provider, body):
    # Even with a wait named: the spend cap carries none, and Gemini's daily quota may still carry a short RetryInfo.
    assert verdict(classify(provider, 429, {"retry-after": "5"}, body)) == ("credit_exhausted", False, None)


RATE_LIMIT_SHAPES = [
    ("openai", {"retry-after": "20"}, OPENAI_RATE_LIMIT, 20),
    ("openai", {"retry-after": "5"}, openai_error("slow_down", "rate_limit_error", "Slow down."), 5),
    ("openai", {}, openai_error("rate_limit_exceeded", "tokens"), None),
    ("anthropic", {"retry-after": "45"}, ANTHROPIC_RATE_LIMIT, 45),
    ("anthropic", {"retry-after": "8"}, anthropic_error("rate_limit_error", "ramp_limit_exceeded"), 8),
    ("anthropic", {}, {"type": "error", "error": {"type": "rate_limit_error", "message": "x", "details": {"error_code": None}}}, None),
    ("google", {}, GEMINI_PER_MINUTE, 37),
    ("google", {}, google_error(429, "RESOURCE_EXHAUSTED", retry_info("1.5s")), 1.5),
    ("google", {}, google_error(429, "RESOURCE_EXHAUSTED"), None),
    ("google", {}, google_error(429, "RESOURCE_EXHAUSTED", retry_info("10s"), retry_info("31.25s")), 31.25),
    ("google", {"retry-after": "40"}, GEMINI_PER_MINUTE, 40),
    ("google", {"retry-after": "30"}, GEMINI_PER_MINUTE, 37),
    # The Interactions API's string codes for a per-minute or per-second limit (aistudio.google.com/docs/api-errors).
    ("google", {}, {"error": {"code": "rate_limit_exceeded", "message": "Per-minute limit exceeded."}}, None),
    ("google", {"retry-after": "9"}, {"error": {"code": "too_many_requests", "message": "Too many requests."}}, 9),
]


@pytest.mark.parametrize("provider, headers, body, wait", RATE_LIMIT_SHAPES,
                         ids=[f"{provider}-{index}" for index, (provider, *_) in enumerate(RATE_LIMIT_SHAPES)])
def test_a_documented_rate_limit_is_retried_after_the_longest_wait_it_names(classify, provider, headers, body, wait):
    assert verdict(classify(provider, 429, headers, body)) == ("rate_limit", True, wait)


AMBIGUOUS = [
    ("openai", None), ("openai", b"<html>429 Too Many Requests</html>"), ("openai", {}), ("openai", {"error": "rate limited"}), ("openai", [1, 2]),
    ("openai", openai_error(None, "requests")), ("openai", openai_error("rate_limited_soon", "requests")), ("openai", openai_error(["rate_limit_exceeded"], "requests")),
    ("openai", openai_error("billing_hard_limit_reached", "invalid_request_error")), ("openai", ANTHROPIC_RATE_LIMIT),
    ("anthropic", None), ("anthropic", anthropic_error("api_error")), ("anthropic", anthropic_error("rate_limit_error", "a_code_not_yet_documented")),
    ("anthropic", {"type": "error", "error": {"type": "rate_limit_error", "message": "x", "details": ["enforced_spend_limit_reached"]}}),
    ("anthropic", {"type": "error", "error": {"type": "rate_limit_error", "message": "x", "details": {"error_code": 7}}}), ("anthropic", OPENAI_RATE_LIMIT),
    ("google", None), ("google", google_error(429, "UNAVAILABLE")), ("google", {"error": {"code": "a_code_not_yet_documented", "message": "x"}}),
    ("google", ANTHROPIC_RATE_LIMIT), ("google", b"\xff\xfe not utf-8"), ("google", b'{"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"'),
]


@pytest.mark.parametrize("provider, body", AMBIGUOUS, ids=[f"{provider}-{index}" for index, (provider, _) in enumerate(AMBIGUOUS)])
def test_a_429_whose_body_names_no_rate_limit_is_treated_as_an_exhausted_quota(classify, provider, body):
    # The safe default for a signal no reference settles: never retried blindly, even with a wait named.
    assert verdict(classify(provider, 429, {"retry-after": "5"}, body)) == ("credit_exhausted", False, None)


@pytest.mark.parametrize("provider, body", [(None, OPENAI_RATE_LIMIT), ("another-vendor", GEMINI_PER_MINUTE)], ids=["none", "another-vendor"])
def test_a_429_from_a_vendor_the_classifier_does_not_know_is_an_exhausted_quota(provider, body):
    # The pure function's own contract: it takes any provider name, or none, where the adapter is built only for a known
    # vendor. Another vendor's rate-limit body names no rate limit of this one.
    assert verdict(the_pure_classifier(provider, 429, {"retry-after": "5"}, body)) == ("credit_exhausted", False, None)


def test_an_error_body_is_classified_only_when_it_was_read_whole_and_unencoded():
    padded = {**OPENAI_RATE_LIMIT, "padding": "x" * error_classifier.MAX_ERROR_BYTES}
    assert through_the_adapter("openai", 429, {"retry-after": "5"}, padded).code == "credit_exhausted"
    assert the_pure_classifier("openai", 429, {"retry-after": "5"}, padded).code == "credit_exhausted"
    encoded = gzip.compress(body_of(OPENAI_RATE_LIMIT))
    assert through_the_adapter("openai", 429, {"retry-after": "5", "content-encoding": "gzip"}, encoded).code == "credit_exhausted"
    # A status that does not depend on the body keeps its class and its wait.
    assert verdict(through_the_adapter("openai", 503, {"retry-after": "5", "content-encoding": "gzip"}, encoded)) == ("transient", True, 5)


class BreaksOff(httpx.SyncByteStream):
    """A response body whose bytes all arrive, after which its stream breaks off before it ends, as when the connection
    drops before the rest of the body or its last chunk."""

    def __init__(self, content: bytes):
        self.content = content

    def __iter__(self):
        yield self.content
        raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")


class FailsToClose(httpx.SyncByteStream):
    """A response body that arrives whole and ends, after which closing its connection fails."""

    def __init__(self, content: bytes):
        self.content = content

    def __iter__(self):
        yield self.content

    def close(self):
        raise httpx.CloseError("connection reset while closing")


def failure_streamed(provider, status, stream):
    """The failure the real adapter raises for an error response whose body is ``stream``."""
    adapter = HTTPProvider(provider, adapter_configuration(provider), api_key="synthetic-key",
                           transport=httpx.MockTransport(lambda request: httpx.Response(status, stream=stream)))
    with pytest.raises(ProviderFailure) as raised:
        adapter.generate(request_for())
    return raised.value


@pytest.mark.parametrize("provider, status, body, broken, whole", [
    ("openai", 429, OPENAI_RATE_LIMIT, ("credit_exhausted", False, None), ("rate_limit", True, None)),
    ("google", 429, GEMINI_PER_MINUTE, ("credit_exhausted", False, None), ("rate_limit", True, 37)),
    ("google", 503, google_error(503, "UNAVAILABLE", retry_info("10s"), message="The model is overloaded."), ("transient", True, None), ("transient", True, 10))],
    ids=["openai-429", "google-429", "google-503"])
def test_an_error_body_that_breaks_off_is_not_read_even_when_what_arrived_is_a_whole_document(provider, status, body, broken, whole):
    # An incomplete body is not read, whatever its bytes parse as: a 429 takes the safe default, a 503 keeps its class
    # without the body's wait, and Google's error stays possibly billed, as at the base (docs/adr/0011).
    failure = failure_streamed(provider, status, BreaksOff(body_of(body)))
    assert verdict(failure) == broken and failure.not_billed is False
    # The same body whose stream ended before closing it failed did arrive whole, so it is read, and Google's own error
    # body settles as not billed.
    failure = failure_streamed(provider, status, FailsToClose(body_of(body)))
    assert verdict(failure) == whole and failure.not_billed is (provider == "google")


# --- the waits themselves ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("value, seconds", [("0", 0), ("0.5", 0.5), ("7", 7), (" 12 ", 12), ("600", 600), ("600.5", 600.5), ("601", 601),
                                            ("3600", 3600), ("86400", 86400), ("315576000000", 315576000000)])
@pytest.mark.parametrize("provider, status, body", [
    ("openai", 429, OPENAI_RATE_LIMIT), ("openai", 503, openai_error("server_is_overloaded", "service_unavailable_error")),
    ("anthropic", 529, anthropic_error("overloaded_error")), ("anthropic", 500, anthropic_error("api_error")),
    ("google", 503, google_error(503, "UNAVAILABLE", message="The model is overloaded.")), ("openai", 408, openai_error(None, "requests")),
    ("anthropic", 409, anthropic_error("conflict_error"))])
def test_a_retry_after_in_seconds_is_kept_whole_on_every_retryable_status(classify, value, seconds, provider, status, body):
    failure = classify(provider, status, {"retry-after": value}, body)
    assert failure.retryable and failure.retry_after == seconds


@pytest.mark.parametrize("value", ["", " ", "not-a-duration", "-1", "-0.01", "+5", "inf", "nan", "1e3", "3 seconds", "0x10", "5s",
                                   "Tue, 99 Foo 2026 07:00:00 GMT", "9" * 400])
def test_a_retry_after_that_is_not_seconds_or_a_date_names_no_wait(classify, plan, value):
    failure = classify("openai", 429, {"retry-after": value}, OPENAI_RATE_LIMIT)
    assert verdict(failure) == ("rate_limit", True, None)
    # Recovery then waits its own 2.5 s.
    assert plan("proposal", "openai", failure).delay_seconds == 2.5


@pytest.mark.parametrize("delay", ["37", "-5s", "1.0000000001s", "37 s", "", "1" + "0" * 400 + "s", 37, 37.0, {"seconds": 37}, None])
def test_a_retry_delay_that_is_not_a_protobuf_duration_names_no_wait(classify, delay):
    failure = classify("google", 429, {}, google_error(429, "RESOURCE_EXHAUSTED", retry_info(delay)))
    assert verdict(failure) == ("rate_limit", True, None)


def test_retry_info_is_read_from_gemini_alone(classify):
    # RetryInfo is google.rpc's; another vendor's body carrying one names no wait.
    body = {**OPENAI_RATE_LIMIT, "error": {**OPENAI_RATE_LIMIT["error"], "details": [retry_info("37s")]}}
    assert verdict(classify("openai", 429, {}, body)) == ("rate_limit", True, None)


def test_a_gemini_server_error_waits_the_retry_delay_it_names(classify):
    failure = classify("google", 503, {}, google_error(503, "UNAVAILABLE", retry_info("10s"), message="The model is overloaded."))
    assert verdict(failure) == ("transient", True, 10)


#: OpenAI's documented rate-limit headers with their sample values (developers.openai.com/api/docs/guides/rate-limits, read
#: 2026-12-16), except that the requests limit is the one exhausted: its remaining reads 0 and it resets in 1 s, while the
#: token limit, which was not hit, resets in 6 minutes.
OPENAI_REQUESTS_EXHAUSTED = {"x-ratelimit-limit-requests": "60", "x-ratelimit-remaining-requests": "0", "x-ratelimit-reset-requests": "1s",
                             "x-ratelimit-limit-tokens": "150000", "x-ratelimit-remaining-tokens": "149984", "x-ratelimit-reset-tokens": "6m0s"}


@pytest.mark.parametrize("headers, wait", [
    # The reset of the limit the 429 exhausted, the one whose remaining reads 0 (the longest when several do); a limit that
    # was not hit is never waited for.
    (OPENAI_REQUESTS_EXHAUSTED, 1),
    ({"x-ratelimit-remaining-requests": "59", "x-ratelimit-reset-requests": "1s", "x-ratelimit-remaining-tokens": "0", "x-ratelimit-reset-tokens": "6m0s"}, 360),
    ({"x-ratelimit-remaining-requests": "0", "x-ratelimit-reset-requests": "1s", "x-ratelimit-remaining-tokens": "0", "x-ratelimit-reset-tokens": "6m0s"}, 360),
    ({**OPENAI_REQUESTS_EXHAUSTED, "x-ratelimit-remaining-requests": "59", "x-ratelimit-remaining-project-tokens": "0", "x-ratelimit-reset-project-tokens": "3s"}, 3),
    ({**OPENAI_REQUESTS_EXHAUSTED, "x-ratelimit-remaining-project-tokens": "0", "x-ratelimit-reset-project-tokens": "3s"}, 3),
    ({**OPENAI_REQUESTS_EXHAUSTED, "x-ratelimit-remaining-requests": " 0 "}, 1),
    ({**OPENAI_REQUESTS_EXHAUSTED, "x-ratelimit-remaining-requests": "0.0"}, 1),
    # The safe default, when the headers do not say when the limit that refused resets: the longest readable reset of any
    # limit. No limit reads 0 (no remaining headers, or a token limit that refused a request larger than what it has left) ...
    ({"x-ratelimit-reset-requests": "1s", "x-ratelimit-reset-tokens": "6m0s"}, 360),
    ({"x-ratelimit-reset-requests": "45s"}, 45),
    ({**OPENAI_REQUESTS_EXHAUSTED, "x-ratelimit-remaining-requests": "59", "x-ratelimit-remaining-tokens": "100"}, 360),
    ({**OPENAI_REQUESTS_EXHAUSTED, "x-ratelimit-remaining-requests": "1"}, 360),
    ({**OPENAI_REQUESTS_EXHAUSTED, "x-ratelimit-remaining-requests": "-1"}, 360),
    ({**OPENAI_REQUESTS_EXHAUSTED, "x-ratelimit-remaining-requests": "-0"}, 360),
    ({**OPENAI_REQUESTS_EXHAUSTED, "x-ratelimit-remaining-requests": "none"}, 360),
    ({**OPENAI_REQUESTS_EXHAUSTED, "x-ratelimit-remaining-requests": ""}, 360),
    ({**OPENAI_REQUESTS_EXHAUSTED, "x-ratelimit-remaining-requests": "0x0"}, 360),
    # ... or a limit that reads 0 has no readable reset (never shorter than a readable exhausted limit's reset) ...
    ({**OPENAI_REQUESTS_EXHAUSTED, "x-ratelimit-reset-requests": "abc"}, 360),
    ({"x-ratelimit-remaining-requests": "0", "x-ratelimit-reset-requests": "1s", "x-ratelimit-remaining-tokens": "0", "x-ratelimit-reset-tokens": "abc",
      "x-ratelimit-remaining-project-tokens": "57000", "x-ratelimit-reset-project-tokens": "3s"}, 3),
    # ... and no wait at all when no reset can be read.
    ({"x-ratelimit-remaining-requests": "0"}, None),
    # Go durations, read whole or not at all.
    ({"x-ratelimit-reset-tokens": "20ms"}, 0.02),
    ({"x-ratelimit-reset-project-tokens": "3s", "x-ratelimit-reset-requests": "1h2m3.5s"}, 3723.5),
    ({"x-ratelimit-reset-tokens": "1.5m"}, 90),
    ({"x-ratelimit-reset-tokens": "250us", "x-ratelimit-reset-requests": "0s"}, 0.00025),
    ({"x-ratelimit-reset-tokens": "900ns"}, 0.0000009),
    ({"x-ratelimit-reset-requests": "6m0", "x-ratelimit-reset-tokens": "abc"}, None),
    ({"x-ratelimit-reset-requests": "-1s", "x-ratelimit-reset-tokens": "s"}, None),
    ({"x-ratelimit-reset-requests": "1s2", "x-ratelimit-reset-tokens": "1d"}, None),
    # Retry-After, when given, is the wait.
    ({"retry-after": "2", "x-ratelimit-remaining-tokens": "0", "x-ratelimit-reset-tokens": "6m0s"}, 2),
])
def test_an_openai_rate_limit_without_a_retry_after_waits_until_the_limit_it_hit_resets(classify, headers, wait):
    failure = classify("openai", 429, headers, OPENAI_RATE_LIMIT)
    assert failure.code == "rate_limit" and failure.retryable
    if wait is None:
        assert failure.retry_after is None
    else:
        assert failure.retry_after == pytest.approx(wait)


def test_a_requests_limit_that_resets_in_a_second_is_retried_after_it(classify, plan):
    # OpenAI's documented headers: the requests limit reads 0 and resets in 1 s; the token limit, not hit, resets in 6 min.
    failure = classify("openai", 429, OPENAI_REQUESTS_EXHAUSTED, OPENAI_RATE_LIMIT)
    for stage, remaining in (("proposal", 590), ("synthesis", 590), ("synthesis", 450)):
        recovered = plan(stage, "openai", failure, remaining=remaining)
        assert (recovered.retry, recovered.delay_seconds, recovered.fallback_provider) == (True, 1, None)
    # Per-minute limits: requests exhausted for 2 s while 20,000 tokens are left until a reset in 48 s. A proposal with
    # 300 s left fits the 2 s wait, where a 48 s one would not.
    per_minute = classify("openai", 429, {"x-ratelimit-remaining-requests": "0", "x-ratelimit-reset-requests": "2s",
                                          "x-ratelimit-remaining-tokens": "20000", "x-ratelimit-reset-tokens": "48s"}, OPENAI_RATE_LIMIT)
    assert fits("proposal", 300, 2) and not fits("proposal", 300, 48)
    recovered = plan("proposal", "openai", per_minute, remaining=300)
    assert (recovered.retry, recovered.delay_seconds, recovered.fallback_provider) == (True, 2, None)


def test_a_token_limit_that_resets_in_six_minutes_is_never_retried_after_the_requests_limit_resets(classify, plan):
    # The other direction: the token limit is the one exhausted, so its 6 minutes are waited for, never the requests limit's
    # second. With 590 s left a synthesis waits them; with 450 s left it moves at once, and a proposal makes no second call.
    failure = classify("openai", 429, {**OPENAI_REQUESTS_EXHAUSTED, "x-ratelimit-remaining-requests": "59", "x-ratelimit-remaining-tokens": "0"},
                       OPENAI_RATE_LIMIT)
    assert failure.retry_after == 360
    waited = plan("synthesis", "openai", failure, remaining=590)
    assert (waited.retry, waited.delay_seconds, waited.fallback_provider) == (True, 360, None)
    moved = plan("synthesis", "openai", failure, remaining=450)
    assert (moved.retry, moved.delay_seconds, moved.fallback_provider) == (True, 0, "anthropic")
    assert not plan("proposal", "openai", failure, remaining=450).retry


def test_a_reset_in_go_microseconds_is_read_as_go_writes_it():
    # Go writes microseconds with the micro sign, which an HTTP header carries as UTF-8 bytes.
    assert the_pure_classifier("openai", 429, {"x-ratelimit-reset-tokens": "250µs".encode()}, OPENAI_RATE_LIMIT).retry_after == pytest.approx(0.00025)
    assert error_classifier.classify("openai", 429, {"X-RateLimit-Reset-Tokens": "250µs"}, body_of(OPENAI_RATE_LIMIT), now=0).retry_after == pytest.approx(0.00025)


# --- the work done on a response is bounded by its size ------------------------------------------------------------------

#: OpenAI's reset headers, and every response header the classifier reads (written out, so this module still loads where the
#: classifier does not exist).
RESET_HEADERS = ("x-ratelimit-reset-requests", "x-ratelimit-reset-tokens", "x-ratelimit-reset-project-tokens")
HEADERS_READ = ("retry-after", "date", "x-should-retry", "x-ratelimit-remaining-requests", "x-ratelimit-remaining-tokens",
                "x-ratelimit-remaining-project-tokens", *RESET_HEADERS)
#: Values far longer than any vendor sends (a header block may reach httpcore's 100 KiB), in the shapes that make a parser
#: that searches for each part restart at every position: digits with no unit, a fraction or a dot with no unit, a run of
#: valid parts, spaced digits and text.
HOSTILE = {"digits": "1" * 100_000, "zeros": "0" * 100_000, "fraction": "1." + "1" * 100_000 + "x", "dot": "." + "1" * 100_000,
           "parts": "1h" * 50_000, "spaced": "1 " * 50_000, "letters": "a" * 100_000}


@contextmanager
def promptly(seconds=0.5):
    """Fails when the block uses more than ``seconds`` of its thread's CPU time: a classification takes well under a
    millisecond, and one through the adapter a few. It is CPU time, so the load of other processes does not count. On
    POSIX, in the main thread, a timer also stops the block after ten times that in wall time, so a regression fails at
    once rather than holding the suite; the timer is cancelled and the previous handler restored however the block ends."""
    timed = hasattr(signal, "setitimer") and threading.current_thread() is threading.main_thread()
    if timed:
        def expire(*_):
            raise AssertionError(f"still running after {seconds * 10:g} s")
        previous = signal.signal(signal.SIGALRM, expire)
    try:
        if timed:
            signal.setitimer(signal.ITIMER_REAL, seconds * 10)
        began = time.thread_time()
        yield
        spent = time.thread_time() - began
    finally:
        if timed:
            try:
                signal.setitimer(signal.ITIMER_REAL, 0)
            finally:
                signal.signal(signal.SIGALRM, signal.SIG_DFL if previous is None else previous)
    assert spent < seconds, f"used {spent:.3f} s of CPU time"


@pytest.mark.parametrize("shape", sorted(HOSTILE))
def test_a_reset_header_of_any_length_is_read_promptly(classify, shape):
    # The classifier runs after the response has arrived, where the call's total deadline no longer applies, so its work
    # must not grow faster than the response. A value this long names no reset, and the documented rule goes on from there.
    with promptly():
        failure = classify("openai", 429, {reset: HOSTILE[shape] for reset in RESET_HEADERS}, OPENAI_RATE_LIMIT)
    assert verdict(failure) == ("rate_limit", True, None)
    with promptly():
        failure = classify("openai", 429, {**OPENAI_REQUESTS_EXHAUSTED, "x-ratelimit-reset-tokens": HOSTILE[shape]}, OPENAI_RATE_LIMIT)
    assert verdict(failure) == ("rate_limit", True, 1)
    # An exhausted limit whose reset cannot be read leaves the safe default: the longest readable reset of any limit.
    with promptly():
        failure = classify("openai", 429, {**OPENAI_REQUESTS_EXHAUSTED, "x-ratelimit-reset-requests": HOSTILE[shape]}, OPENAI_RATE_LIMIT)
    assert verdict(failure) == ("rate_limit", True, 360)


def test_a_reset_is_read_up_to_64_characters_and_no_further(classify):
    # Go's longest duration has 24 characters (OpenAI's samples are "1s", "6m0s" and "3s").
    assert error_classifier.MAX_DURATION_CHARS == 64
    longest = "0h" * 31 + "1s"
    assert len(longest) == 64
    assert classify("openai", 429, {"x-ratelimit-reset-requests": longest}, OPENAI_RATE_LIMIT).retry_after == 1
    assert classify("openai", 429, {"x-ratelimit-reset-requests": f"  {longest}  "}, OPENAI_RATE_LIMIT).retry_after == 1
    assert classify("openai", 429, {"x-ratelimit-reset-requests": "0h" * 31 + "10s"}, OPENAI_RATE_LIMIT).retry_after is None
    assert classify("openai", 429, {"x-ratelimit-reset-requests": "2562047h47m16.854775807s"}, OPENAI_RATE_LIMIT).retry_after == pytest.approx(9223372036.854775807)


@pytest.mark.parametrize("name", HEADERS_READ)
@pytest.mark.parametrize("provider, status, body", [("openai", 429, OPENAI_RATE_LIMIT), ("anthropic", 529, anthropic_error("overloaded_error")),
                                                    ("google", 429, GEMINI_PER_MINUTE)], ids=["openai-429", "anthropic-529", "google-429"])
def test_every_header_the_classifier_reads_is_read_promptly_at_any_length(classify, name, provider, status, body):
    for shape, value in HOSTILE.items():
        with promptly():
            failure = classify(provider, status, {name: value}, body)
        assert failure.code in ("rate_limit", "transient") and failure.retryable, shape
        assert failure.retry_after is None or (math.isfinite(failure.retry_after) and failure.retry_after >= 0), shape


def test_the_headers_read_promptly_are_every_header_the_classifier_names():
    # A guard on the classifier's source: a header it starts to read must join HEADERS_READ, and so every case above.
    source = Path(error_classifier.__file__).read_text(encoding="utf-8")
    named = {name.lower() for name in re.findall(r"""["']((?:x-[a-z0-9-]+)|retry-after|date)["']""", source, re.IGNORECASE)}
    assert named == set(HEADERS_READ), named ^ set(HEADERS_READ)


#: Error bodies within MAX_ERROR_BYTES, each holding far more of what the classifier looks into than any vendor sends: a
#: RetryInfo delay of 60,000 digits (with and without its unit), a quota id that repeats "per", 1,650 QuotaFailure
#: violations, 800 RetryInfo details, 30,000 nested arrays, a number of 60,000 digits and a message of 60,000 characters.
HOSTILE_BODIES = {
    "retry-delay": ("google", 429, google_error(429, "RESOURCE_EXHAUSTED", retry_info("1" * 60_000 + "s")), ("rate_limit", True, None)),
    "retry-delay-without-unit": ("google", 429, google_error(429, "RESOURCE_EXHAUSTED", retry_info("1." + "1" * 60_000)), ("rate_limit", True, None)),
    "quota-id": ("google", 429, google_error(429, "RESOURCE_EXHAUSTED", quota_failure("per" * 20_000)), ("rate_limit", True, None)),
    # Every violation is searched, and only the last names a daily quota.
    "violations": ("google", 429, google_error(429, "RESOURCE_EXHAUSTED", {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations":
                                                                         [{"quotaId": "PerMinutePerProject"}] * 1_649 + [{"quotaId": "PerDayPerProject"}]}),
                   ("credit_exhausted", False, None)),
    "details": ("google", 503, google_error(503, "UNAVAILABLE", *[retry_info("1s")] * 800), ("transient", True, 1)),
    "nesting": ("openai", 429, b'{"error": ' + b"[" * 30_000 + b"]" * 30_000 + b"}", ("credit_exhausted", False, None)),
    "number": ("anthropic", 529, b'{"type": "error", "error": {"type": "overloaded_error", "code": ' + b"9" * 60_000 + b"}}", ("transient", True, None)),
    "message": ("openai", 429, openai_error("rate_limit_exceeded", "requests", "x" * 60_000), ("rate_limit", True, None)),
}


@pytest.mark.parametrize("shape", sorted(HOSTILE_BODIES))
def test_an_error_body_up_to_its_bound_is_read_promptly_whatever_it_holds(classify, shape):
    provider, status, body, expected = HOSTILE_BODIES[shape]
    assert len(body_of(body)) <= 64 * 1024
    with promptly():
        failure = classify(provider, status, {}, body)
    assert verdict(failure) == expected


def test_reset_headers_name_no_wait_outside_an_openai_rate_limit(classify):
    resets = {"x-ratelimit-remaining-requests": "0", "x-ratelimit-reset-requests": "45s", "x-ratelimit-reset-tokens": "6m0s"}
    assert classify("openai", 503, resets, openai_error("server_is_overloaded", "service_unavailable_error")).retry_after is None
    assert classify("anthropic", 429, resets, ANTHROPIC_RATE_LIMIT).retry_after is None


@pytest.mark.parametrize("value", ["false", "False", " FALSE "])
@pytest.mark.parametrize("provider, status, body, code", [
    ("anthropic", 500, anthropic_error("api_error"), "transient"), ("anthropic", 529, anthropic_error("overloaded_error"), "transient"),
    ("anthropic", 429, ANTHROPIC_RATE_LIMIT, "rate_limit"), ("openai", 408, openai_error(None, "requests"), "timeout"),
    ("openai", 503, openai_error("server_is_overloaded", "service_unavailable_error"), "transient")])
def test_a_vendor_that_says_not_to_retry_is_not_retried(classify, plan, value, provider, status, body, code):
    failure = classify(provider, status, {"x-should-retry": value, "retry-after": "3"}, body)
    assert verdict(failure) == (code, False, None) and failure.retry_declined
    assert not plan("proposal", provider, failure).retry
    # A moderator role moves to its fallback provider at once, as for any request its own provider would only refuse again.
    moved = plan("synthesis", provider, failure)
    assert (moved.retry, moved.delay_seconds, moved.fallback_provider) == (True, 0, next(name for name in PROVIDERS if name != provider))


def test_a_vendor_that_says_to_retry_changes_nothing(classify):
    retried = classify("anthropic", 529, {"x-should-retry": "true", "retry-after": "4"}, anthropic_error("overloaded_error"))
    assert verdict(retried) == ("transient", True, 4) and not retried.retry_declined
    rejected = classify("openai", 400, {"x-should-retry": "true"}, openai_error("invalid_value", "invalid_request_error"))
    assert verdict(rejected) == ("provider_rejected_request", False, None) and not rejected.retry_declined


def test_a_failure_that_is_never_retried_keeps_its_own_recovery_when_the_vendor_also_says_not_to_retry(classify, plan):
    # x-should-retry marks only a failure that would otherwise be retried: a rejected request still stays with its
    # provider (no other vendor is asked to evade it), and an exhausted quota still moves a moderator as before.
    rejected = classify("openai", 400, {"x-should-retry": "false"}, openai_error("invalid_value", "invalid_request_error"))
    assert verdict(rejected) == ("provider_rejected_request", False, None) and not rejected.retry_declined
    assert not plan("synthesis", "openai", rejected).retry
    quota = classify("openai", 429, {"x-should-retry": "false"}, openai_error("insufficient_quota", "insufficient_quota"))
    assert verdict(quota) == ("credit_exhausted", False, None) and not quota.retry_declined
    moved = plan("synthesis", "openai", quota)
    assert (moved.retry, moved.delay_seconds, moved.fallback_provider) == (True, 0, "anthropic")


@pytest.mark.parametrize("status, code, retryable", [(400, "provider_rejected_request", False), (401, "authentication", False), (402, "credit_exhausted", False),
                                                     (403, "authentication", False), (404, "model_unavailable", False), (408, "timeout", True),
                                                     (409, "transient", True), (418, "provider_rejected_request", False), (500, "transient", True),
                                                     (502, "transient", True), (503, "transient", True), (504, "transient", True), (529, "transient", True)])
def test_every_other_status_keeps_its_class(classify, status, code, retryable):
    for provider in PROVIDERS:
        failure = classify(provider, status, {"retry-after": "7"}, {"error": {"message": "Synthetic error."}})
        # A wait is read only for a failure that may be retried.
        assert (failure.code, failure.retryable, failure.retry_after) == (code, retryable, 7 if retryable else None)


def test_the_codes_keep_their_meaning_everywhere_they_are_read():
    # An exhausted credit is never retried, by the circuit's count or by the owner's Retry; a rate limit is both.
    assert "credit_exhausted" not in TRANSIENT and "credit_exhausted" not in MANUAL_RETRY_CODES
    assert "rate_limit" in TRANSIENT and "rate_limit" in MANUAL_RETRY_CODES


# --- properties ---------------------------------------------------------------------------------------------------------

#: The properties take the classifier and the planner as parameters too. Those fixtures return module functions and hold
#: no state, so every example of one test may share them, which is what this health check guards.
SHARED_FIXTURES = [HealthCheck.function_scoped_fixture]

#: The documented rate-limit markers, restated independently of providers/error_classifier.py.
def names_a_rate_limit(provider, document) -> bool:
    error = document.get("error") if isinstance(document, dict) else None
    if not isinstance(error, dict):
        return False
    if provider == "openai":
        billing = {"insufficient_quota", "credit_balance_exhausted", "organization_spend_limit_exceeded", "project_spend_limit_exceeded",
                   "api_key_spend_limit_exceeded", "organization_usage_limit_exceeded"}
        return error.get("code") in ("rate_limit_exceeded", "slow_down") and error.get("type") not in billing
    if provider == "anthropic":
        details = error.get("details", None)
        code = details.get("error_code") if isinstance(details, dict) else None if details is None else "malformed"
        return error.get("type") == "rate_limit_error" and code in (None, "ramp_limit_exceeded")
    code = error.get("code")
    if isinstance(code, str):
        return code in ("rate_limit_exceeded", "too_many_requests")
    long_quota = any(isinstance(item, dict) and item.get("@type") == "type.googleapis.com/google.rpc.QuotaFailure"
                     and any(isinstance(violation, dict) and any(word in str(violation.get(name, "")).lower()
                                                                for word in ("perday", "per_day", "per-day", "perweek", "per_week", "per-week",
                                                                             "permonth", "per_month", "per-month", "peryear", "per_year", "per-year")
                                                                for name in ("quotaId", "quotaMetric", "quota_id", "quota_metric") if isinstance(violation.get(name), str))
                             for violation in (item.get("violations") if isinstance(item.get("violations"), list) else []))
                     for item in (error.get("details") if isinstance(error.get("details"), list) else []))
    return error.get("status") == "RESOURCE_EXHAUSTED" and not long_quota


MARKERS = st.sampled_from([None, "rate_limit_exceeded", "slow_down", "too_many_requests", "quota_exceeded", "insufficient_quota", "requests", "tokens",
                           "rate_limit_error", "overloaded_error", "ramp_limit_exceeded", "enforced_spend_limit_reached", "RESOURCE_EXHAUSTED",
                           "UNAVAILABLE", "credit_balance_exhausted", "api_error", 429, 0, True, "", "RATE_LIMIT_EXCEEDED"])
QUOTA_IDS = st.sampled_from(["GenerateRequestsPerMinutePerProjectPerModel", "GenerateRequestsPerDayPerProjectPerModel-FreeTier", "TokensPerMonth",
                             "requests_per_day", "InputTokensPerModelPerMinute", "per-week-quota", "PerDayish", "", 7])
DETAIL = st.one_of(
    st.builds(lambda delay: retry_info(delay), st.sampled_from(["37s", "0.5s", "-1s", "37", 37, None])),
    st.builds(lambda quota: {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [{"quotaId": quota}]}, QUOTA_IDS),
    st.builds(lambda quota: {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [{"quotaMetric": quota}]}, QUOTA_IDS),
    st.just({"@type": "type.googleapis.com/google.rpc.Help", "links": []}), st.just("not-an-object"))
ERRORS = st.fixed_dictionaries({}, optional={
    "code": MARKERS, "type": MARKERS, "status": MARKERS, "message": st.text(max_size=20),
    "details": st.one_of(st.lists(DETAIL, max_size=3), st.fixed_dictionaries({}, optional={"error_code": MARKERS}), st.none(), st.just("details"))})
DOCUMENTS = st.one_of(st.fixed_dictionaries({"error": ERRORS}, optional={"type": st.just("error")}), st.fixed_dictionaries({"error": MARKERS}),
                      st.lists(st.integers(), max_size=2), st.text(max_size=12), st.none())


@settings(max_examples=600, deadline=None, derandomize=True, suppress_health_check=SHARED_FIXTURES)
@given(provider=st.sampled_from(PROVIDERS), document=DOCUMENTS, hinted=st.booleans())
def test_a_429_is_retried_only_when_its_vendor_names_a_rate_limit(classify, provider, document, hinted):
    body = None if document is None else json.dumps(document).encode()
    failure = classify(provider, 429, {"retry-after": "5"} if hinted else {}, body)
    if names_a_rate_limit(provider, document):
        assert failure.code == "rate_limit" and failure.retryable
    else:
        assert verdict(failure) == ("credit_exhausted", False, None)


@settings(max_examples=300, deadline=None, derandomize=True, suppress_health_check=SHARED_FIXTURES)
@given(milliseconds=st.integers(min_value=0, max_value=10 ** 12), whole=st.booleans(),
       status=st.sampled_from([408, 409, 429, 500, 502, 503, 504, 529]))
def test_any_wait_in_seconds_is_kept_whole(classify, milliseconds, whole, status):
    value = str(milliseconds) if whole else f"{milliseconds // 1000}.{milliseconds % 1000:03d}"
    body = OPENAI_RATE_LIMIT if status == 429 else openai_error("server_error", "server_error")
    failure = classify("openai", status, {"retry-after": value}, body)
    assert failure.retryable and failure.retry_after == float(value)


@settings(max_examples=300, deadline=None, derandomize=True, suppress_health_check=SHARED_FIXTURES)
@given(offset=st.integers(min_value=-10 ** 6, max_value=10 ** 8), sent=st.integers(min_value=0, max_value=3 * 10 ** 9))
def test_any_http_date_is_measured_from_the_response_that_sent_it(classify, offset, sent):
    moment = datetime.fromtimestamp(sent, timezone.utc)
    headers = {"date": format_datetime(moment, usegmt=True), "retry-after": format_datetime(moment + timedelta(seconds=offset), usegmt=True)}
    assert classify("anthropic", 429, headers, ANTHROPIC_RATE_LIMIT).retry_after == max(0, offset)


@settings(max_examples=500, deadline=None, derandomize=True, suppress_health_check=SHARED_FIXTURES)
@given(stage=st.sampled_from(STAGES), remaining=st.floats(min_value=0, max_value=700),
       hint=st.one_of(st.none(), st.floats(min_value=0, max_value=1e7), st.sampled_from([0.0, 2.5, 270.0, 1e300])))
def test_recovery_never_retries_sooner_than_the_vendor_allows(plan, stage, remaining, hint):
    """Over every stage, time left and wait: a retry on the same provider is planned exactly when it still fits after the
    whole wait, and then after that wait; otherwise a moderator moves to its fallback at once when that fits, and any other
    role, or a failure that named no wait, makes no second call."""
    failure = ProviderFailure("rate_limit", retryable=True, retry_after=hint)
    recovered = plan(stage, "openai", failure, remaining=remaining, synthesizer="anthropic")
    wait = 2.5 if hint is None else hint
    if fits(stage, remaining, wait):
        assert (recovered.retry, recovered.delay_seconds, recovered.fallback_provider) == (True, wait, None)
    elif hint is not None and stage in MODERATORS and fits(stage, remaining, 0):
        assert (recovered.retry, recovered.delay_seconds) == (True, 0)
        assert recovered.fallback_provider not in (None, "openai") and (stage != "audit" or recovered.fallback_provider != "anthropic")
    else:
        assert not recovered.retry


@settings(max_examples=200, deadline=None, derandomize=True, suppress_health_check=SHARED_FIXTURES)
@given(stage=st.sampled_from(STAGES), remaining=st.floats(min_value=0, max_value=700), body=st.sampled_from([body for _, body in QUOTA_SHAPES]))
def test_an_exhausted_quota_is_never_retried_on_its_own_provider(classify, plan, stage, remaining, body):
    provider = next(name for name, shape in QUOTA_SHAPES if shape is body)
    failure = classify(provider, 429, {"retry-after": "1"}, body)
    recovered = plan(stage, provider, failure, remaining=remaining)
    assert recovered.fallback_provider != provider
    assert not recovered.retry or (stage in MODERATORS and recovered.delay_seconds == 0 and fits(stage, remaining, 0))


#: Values for the property below, with their seconds restated independently of providers/error_classifier.py.
RESET_SECONDS = {"0s": 0, "1s": 1, "3s": 3, "20ms": 0.02, "45s": 45, "6m0s": 360, "1h2m3.5s": 3723.5}
REMAINING_VALUES = st.one_of(st.none(), st.sampled_from(["0", " 0 ", "0.0", "1", "59", "149984", "-1", "-0", "", "abc", "nan", "0x0"]))
RESET_VALUES = st.one_of(st.none(), st.sampled_from([*RESET_SECONDS, "abc", "-1s", ""]))


@settings(max_examples=500, deadline=None, derandomize=True, suppress_health_check=SHARED_FIXTURES)
@given(limits=st.tuples(*(st.tuples(REMAINING_VALUES, RESET_VALUES) for _ in range(3))))
def test_an_openai_rate_limit_waits_only_for_the_limits_it_exhausted(classify, limits):
    """Over the remaining and reset headers of OpenAI's three limits (requests, tokens, project tokens): the wait is the
    longest reset among the limits whose remaining reads 0, when every one of them has a readable reset; otherwise the
    longest readable reset of any limit (the safe default); None when no reset is readable. It is never shorter than the
    reset of a limit known to be exhausted, and never longer than the longest reset."""
    headers = {}
    for name, (remaining, reset) in zip(("requests", "tokens", "project-tokens"), limits):
        if remaining is not None:
            headers[f"x-ratelimit-remaining-{name}"] = remaining
        if reset is not None:
            headers[f"x-ratelimit-reset-{name}"] = reset
    resets = [RESET_SECONDS.get(reset) for _, reset in limits]
    exhausted = [index for index, (remaining, _) in enumerate(limits) if remaining is not None and remaining.strip() in ("0", "0.0")]
    readable = [seconds for seconds in resets if seconds is not None]
    if exhausted and all(resets[index] is not None for index in exhausted):
        expected = max(resets[index] for index in exhausted)
    else:
        expected = max(readable) if readable else None
    waited = classify("openai", 429, headers, OPENAI_RATE_LIMIT).retry_after
    if expected is None:
        assert waited is None
        return
    assert waited == pytest.approx(expected)
    known = [resets[index] for index in exhausted if resets[index] is not None]
    assert waited >= max(known, default=0) - 1e-9 and waited <= max(readable) + 1e-9


#: Retryable failures in each vendor's shape, each of which its vendor may decline to have retried.
DECLINABLE = [(529, "anthropic", anthropic_error("overloaded_error")), (500, "anthropic", anthropic_error("api_error")),
              (429, "anthropic", ANTHROPIC_RATE_LIMIT), (429, "openai", OPENAI_RATE_LIMIT),
              (503, "openai", openai_error("server_is_overloaded", "service_unavailable_error")), (408, "openai", openai_error(None, "requests")),
              (429, "google", GEMINI_PER_MINUTE), (503, "google", google_error(503, "UNAVAILABLE", message="The model is overloaded."))]


@settings(max_examples=300, deadline=None, derandomize=True, suppress_health_check=SHARED_FIXTURES)
@given(stage=st.sampled_from(STAGES), remaining=st.floats(min_value=0, max_value=700), declined=st.sampled_from(DECLINABLE))
def test_a_retry_the_vendor_declined_is_never_sent_to_its_own_provider(classify, plan, stage, remaining, declined):
    """Over every stage, time left and retryable failure whose vendor said not to retry it (x-should-retry: false): no
    call goes to that provider again; a moderator moves to its fallback at once exactly when a call sent at once fits,
    never auditing its own synthesis, and any other role makes no second call."""
    status, provider, body = declined
    failure = classify(provider, status, {"x-should-retry": "false", "retry-after": "1"}, body)
    assert failure.retry_declined and not failure.retryable
    synthesizer = "google" if provider != "google" else "openai"
    recovered = plan(stage, provider, failure, remaining=remaining, synthesizer=synthesizer)
    assert recovered.fallback_provider != provider
    if stage in MODERATORS and fits(stage, remaining, 0):
        assert (recovered.retry, recovered.delay_seconds) == (True, 0)
        assert recovered.fallback_provider not in (None, provider) and (stage != "audit" or recovered.fallback_provider != synthesizer)
    else:
        assert not recovered.retry


# --- whole meetings through the real adapters ---------------------------------------------------------------------------

@pytest.fixture
def meeting(tmp_path, monkeypatch):
    """One funded live meeting whose vendors are the real adapters over MockTransport (register_support.http_advisers);
    ``respond(provider, stage, n)`` may answer a vendor's n-th call of a stage instead. Returns what the run saved and the
    calls each vendor received."""
    allow_live_configuration(monkeypatch)
    made = []

    def run(respond, suffix):
        factory = make_factory(tmp_path / suffix)
        made.append(factory)
        run_id = seed(factory, suffix=suffix, config=vendor_configuration())
        fund(factory)
        calls = []

        def answer(provider, stage, n):
            calls.append((provider, stage))
            return respond(provider, stage, n)

        drain(factory, http_advisers(vendor_configuration(), answer))
        with factory() as session:
            return SimpleNamespace(
                run=session.get(Run, run_id), calls=calls,
                steps=list(session.scalars(select(Step).where(Step.run_id == run_id))),
                attempts=list(session.scalars(select(Attempt).where(Attempt.run_id == run_id))),
                events=[(event.event_type, event.payload) for event in session.scalars(select(Event).where(Event.run_id == run_id).order_by(Event.sequence))])

    yield run
    for factory in made:
        factory.kw["bind"].dispose()


def only(provider, stage, make, *, times=None):
    """A vendor script: ``make()`` builds the response the vendor sends for ``stage`` (each time a fresh one), for its first
    ``times`` calls of that stage or for all of them."""
    return lambda name, seen, n: make() if (name, seen) == (provider, stage) and (times is None or n <= times) else None


def scheduled(result, kind="step.retry_scheduled"):
    return [payload for event, payload in result.events if event == kind]


def test_an_exhausted_quota_at_synthesis_moves_the_synthesis_to_its_fallback_and_the_meeting_completes(meeting):
    result = meeting(only("openai", "synthesis", lambda: httpx.Response(429, json=openai_error("insufficient_quota", "insufficient_quota"))), "quota")
    synthesis = next(step for step in result.steps if step.stage == "synthesis")
    assert (synthesis.status, synthesis.provider, synthesis.calls) == ("succeeded", "anthropic", 2)
    assert result.calls.count(("openai", "synthesis")) == 1 and result.calls.count(("anthropic", "synthesis")) == 1
    assert [payload["reason"] for payload in scheduled(result, "role.reassigned")] == ["credit_exhausted"]
    assert [(payload["error_code"], payload["retry_after_seconds"]) for payload in scheduled(result)] == [("credit_exhausted", 0)]
    assert result.run.status == "completed"
    # OpenAI's error response stays possibly billed (its references do not say otherwise; LC-5).
    refused = next(attempt for attempt in result.attempts if attempt.step_id == synthesis.id and attempt.provider == "openai")
    assert refused.response_json == {"error_code": "credit_exhausted"} and refused.usage_certainty == "unknown"


def test_a_gemini_proposal_is_retried_after_the_retry_delay_gemini_names(meeting):
    result = meeting(only("google", "proposal", lambda: httpx.Response(429, json=GEMINI_PER_MINUTE), times=1), "retry_delay")
    proposal = next(step for step in result.steps if (step.stage, step.provider) == ("proposal", "google"))
    assert (proposal.status, proposal.calls) == ("succeeded", 2) and result.calls.count(("google", "proposal")) == 2
    assert [(payload["error_code"], payload["retry_after_seconds"]) for payload in scheduled(result)] == [("rate_limit", 37)]
    assert result.run.status == "completed"


def test_an_anthropic_overload_is_retried_after_its_retry_after(meeting):
    result = meeting(only("anthropic", "proposal", lambda: httpx.Response(529, headers={"retry-after": "12"}, json=anthropic_error("overloaded_error")), times=1),
                     "overloaded")
    assert result.calls.count(("anthropic", "proposal")) == 2
    assert [(payload["error_code"], payload["retry_after_seconds"]) for payload in scheduled(result)] == [("transient", 12)]
    assert result.run.status == "completed"


def test_a_synthesis_whose_wait_fits_waits_for_its_own_provider(meeting):
    result = meeting(only("openai", "synthesis", lambda: httpx.Response(429, headers={"retry-after": "30"}, json=OPENAI_RATE_LIMIT), times=1), "waited")
    synthesis = next(step for step in result.steps if step.stage == "synthesis")
    assert (synthesis.status, synthesis.provider) == ("succeeded", "openai") and result.calls.count(("openai", "synthesis")) == 2
    assert [(payload["error_code"], payload["retry_after_seconds"]) for payload in scheduled(result)] == [("rate_limit", 30)]
    assert not scheduled(result, "role.reassigned") and result.run.status == "completed"


def test_a_synthesis_whose_wait_does_not_fit_moves_to_its_fallback_at_once(meeting):
    result = meeting(only("openai", "synthesis", lambda: httpx.Response(429, headers={"retry-after": "3600"}, json=OPENAI_RATE_LIMIT)), "moved")
    synthesis = next(step for step in result.steps if step.stage == "synthesis")
    assert (synthesis.status, synthesis.provider) == ("succeeded", "anthropic") and result.calls.count(("openai", "synthesis")) == 1
    assert [(payload["error_code"], payload["retry_after_seconds"]) for payload in scheduled(result)] == [("rate_limit", 0)]
    assert [payload["reason"] for payload in scheduled(result, "role.reassigned")] == ["rate_limit"]
    assert result.run.status == "completed"


@pytest.mark.parametrize("make", [lambda: httpx.Response(429, headers={"retry-after": "3600"}, json=GEMINI_PER_MINUTE),
                                  lambda: httpx.Response(429, json=google_error(429, "RESOURCE_EXHAUSTED",
                                                                                quota_failure("GenerateRequestsPerDayPerProjectPerModel-FreeTier"), retry_info("9s")))],
                         ids=["wait-too-long", "daily-quota"])
def test_a_proposal_that_cannot_be_retried_in_time_is_skipped_at_once_and_the_meeting_goes_on(meeting, make):
    result = meeting(only("google", "proposal", make), "skipped")
    proposal = next(step for step in result.steps if (step.stage, step.provider) == ("proposal", "google"))
    assert proposal.status == "failed" and proposal.calls == 1 and result.calls.count(("google", "proposal")) == 1
    assert not scheduled(result) and not scheduled(result, "role.reassigned")
    # Two proposals still make the quorum, and the meeting reaches its synthesis.
    assert any(step.stage == "synthesis" and step.status == "succeeded" for step in result.steps)


def test_an_intake_429_that_names_no_rate_limit_moves_the_intake_to_its_fallback(meeting):
    result = meeting(only("openai", "intake", lambda: httpx.Response(429, headers={"retry-after": "1"}, content=b"<html>Too Many Requests</html>")), "ambiguous")
    intake = next(step for step in result.steps if step.stage == "intake")
    assert (intake.status, intake.provider) == ("succeeded", "anthropic") and result.calls.count(("openai", "intake")) == 1
    assert [payload["reason"] for payload in scheduled(result, "role.reassigned")] == ["credit_exhausted"]
    assert result.run.status == "completed"


def test_an_openai_proposal_whose_requests_limit_resets_in_a_second_is_retried_after_it(meeting):
    # OpenAI's documented headers: the requests limit reads 0 and resets in 1 s; the token limit, not hit, resets in 6 min.
    result = meeting(only("openai", "proposal", lambda: httpx.Response(429, headers=OPENAI_REQUESTS_EXHAUSTED, json=OPENAI_RATE_LIMIT), times=1), "reset")
    proposal = next(step for step in result.steps if (step.stage, step.provider) == ("proposal", "openai"))
    assert (proposal.status, proposal.calls) == ("succeeded", 2) and result.calls.count(("openai", "proposal")) == 2
    assert [(payload["error_code"], payload["retry_after_seconds"]) for payload in scheduled(result)] == [("rate_limit", 1)]
    assert not scheduled(result, "role.reassigned") and result.run.status == "completed"


def test_a_synthesis_whose_retry_its_vendor_declined_moves_to_its_fallback_at_once(meeting):
    declined = lambda: httpx.Response(503, headers={"x-should-retry": "false", "retry-after": "1"},  # noqa: E731
                                      json=openai_error("server_is_overloaded", "service_unavailable_error"))
    result = meeting(only("openai", "synthesis", declined), "declined")
    synthesis = next(step for step in result.steps if step.stage == "synthesis")
    assert (synthesis.status, synthesis.provider, synthesis.calls) == ("succeeded", "anthropic", 2)
    assert result.calls.count(("openai", "synthesis")) == 1 and result.calls.count(("anthropic", "synthesis")) == 1
    assert [payload["reason"] for payload in scheduled(result, "role.reassigned")] == ["transient"]
    assert [(payload["error_code"], payload["retry_after_seconds"]) for payload in scheduled(result)] == [("transient", 0)]
    assert result.run.status == "completed"
