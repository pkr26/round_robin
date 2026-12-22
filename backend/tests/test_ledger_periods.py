"""Every amount counts in its own period; the open-liability cap bounds what is unresolved (budget-admission-1, tests-slice-5-3).

The audit's fix #15 (IMPROVEMENT_PLAN 4.7 and 7.4; docs/adr/0011). operations_exposure counted every reserved, unknown
or held row at its full bound in every daily and monthly window, whatever its date, so unknown calls that a deployment
could not clear turned its "daily" caps into lifetime caps: on the audit's live path every owner's meetings were refused
after about 60 meetings, while real spend was 2.6% of the cap. Its feeders: OpenAI successes that reported cached tokens
(priced since x-prompt-context-engineering-12), every HTTP error and connection failure (may_have_sent defaulted to
True), every successful public search (reconciled unknown by design) and finish holds kept until the run ended.

Now each settled, reserved or unknown amount counts in the UTC day and month it was authorized in, and a finish hold,
which may still be spent, counts in the current period while it is held. Unresolved exposure of every period is bounded
by the deployment's open-liability cap (5 USD unless the operator file sets another), which refuses only a new meeting,
before it spends anything. An error response that its vendor's published billing rules do not charge (Google's 4xx and
5xx, with Google's own error body) settles at zero as not billed; a connection that was never made settles as not sent;
a completed search settles at its frozen per-request price; the unusable remainder of a finish hold is released once no
final role can draw on it; and the vendor's final statement for a closed period releases the unresolved calls no
per-request receipt can. OpenAI's and Anthropic's error responses stay possibly billed: their references do not say.

Offline: private SQLite databases, the real worker, controller and ledger, and the real HTTPProvider (bound, request,
response parsing, cost and failure classification) over httpx.MockTransport in place of each vendor; answers are the
deterministic simulator's for the same request.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import math
from types import SimpleNamespace

from hypothesis import given, settings, strategies as st
import httpcore
import httpx
import pytest
from sqlalchemy import select

from backend.tests.hang_guard import HANG_GUARD_SECONDS
from backend.tests.register.register_support import (OWNER, PROVIDERS, ScriptedAdviser, allow_live_configuration, drain, factory,  # noqa: F401
                                                     fund, live_configuration, ref_for, seed)
from backend.tests.test_deep_operator import execute, operator  # noqa: F401 - operator is a fixture
from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_providers import configuration as single_provider_configuration, packet
from backend.tests.test_research_service import PageFixture, research_run  # noqa: F401 - research_run is a fixture
from round_robin.database.models import Attempt, BudgetOperation, Run, Step
from round_robin.database.services import lock_policies
from round_robin.operations.recovery import OperationError, book_statement
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import (DEFAULT_OPEN_LIABILITY_USD, BudgetDenied, _policy_checks, authorize_operation,
                                              checked_finish_hold, open_liability, operations_exposure)
from round_robin.providers import transport
from round_robin.providers.base import ProviderFailure
from round_robin.providers.http import NOT_BILLED_ERRORS, SYSTEM, HTTPProvider, _wire_output_schema
from round_robin.providers.simulated import SimulatedProvider
from round_robin.schemas.provider_configuration import ProviderConfiguration

#: The audit probe's prices (USD per million tokens) and the flagship ones (IMPROVEMENT_PLAN 4.8's presets; Claude Opus 5.5
#: at its list price of 4 and 20, the others representative).
PRICES = {"openai": ("1.25", "10"), "anthropic": ("3", "15"), "google": ("1.25", "10")}
FLAGSHIP = {"openai": ("5", "40"), "anthropic": ("4", "20"), "google": ("4", "24")}
BUDGET_STOPS = ("budget_exhausted", "open_liability_cap_reached", "finish_money_reserve", "spending_locked")
#: OpenAI caches a repeated prefix of at least 1,024 tokens by default, and every request here starts with the same strict
#: schema and system text (about 1,850 tokens): the audit's p1 probe reports the cached part in 128-token steps.
PREFIX_TOKENS = math.ceil((len(json.dumps(_wire_output_schema("openai"), separators=(",", ":")).encode()) + len(SYSTEM.encode())) / 4)
CACHED_TOKENS = 1024 + 128 * ((PREFIX_TOKENS - 1024) // 128)


def wire_configuration(prices=PRICES, *, finish_usd="0.40", per_run_usd="2") -> dict:
    """A funded live run configuration whose three providers are priced as ``prices`` (USD per million input and output tokens)."""
    configuration = live_configuration(anthropic_api_version="2023-06-01",
                                       models={provider: f"wire-{provider}-model" for provider in PROVIDERS},
                                       capabilities={provider: {"structured_text": True, "context_window_tokens": 400_000} for provider in PROVIDERS},
                                       pricing={provider: {"version": "wire-prices-v1", "input_usd_per_million": price[0], "output_usd_per_million": price[1],
                                                           "billable_output_bound_tokens": 4096, "reasoning_exposure_bounded": True}
                                                for provider, price in prices.items()})
    configuration["limits"] = {**configuration["limits"], "per_run_usd": per_run_usd}
    configuration["finish_policy"] = {**configuration["finish_policy"], "reserved_usd": finish_usd}
    return configuration


def google_error(status: int) -> httpx.Response:
    names = {400: "INVALID_ARGUMENT", 401: "UNAUTHENTICATED", 403: "PERMISSION_DENIED", 404: "NOT_FOUND", 429: "RESOURCE_EXHAUSTED",
             500: "INTERNAL", 503: "UNAVAILABLE", 504: "DEADLINE_EXCEEDED"}
    return httpx.Response(status, json={"error": {"code": status, "message": "Synthetic Gemini API error.", "status": names.get(status, "UNKNOWN")}})


def anthropic_error(status: int, kind: str) -> httpx.Response:
    return httpx.Response(status, headers={"request-id": f"req_synthetic_{status}"},
                          json={"type": "error", "error": {"type": kind, "message": "Synthetic error."}, "request_id": f"req_synthetic_{status}"})


def openai_error(status: int, code: str) -> httpx.Response:
    return httpx.Response(status, headers={"x-request-id": f"req_synthetic_{status}"}, json={"error": {"message": "Synthetic error.", "type": code, "code": code}})


class WireAdviser(HTTPProvider):
    """The real HTTPProvider for one vendor, with an httpx.MockTransport in place of the vendor.

    The answer to each request is the deterministic simulator's, in the vendor's response shape, with token counts derived
    from the request's bytes (about four per token). A meeting's first OpenAI call reports no cached tokens and each later
    one reports the shared prefix as cached, as OpenAI's default caching does. ``fault(provider, request, attempt)`` may
    return an httpx.Response or raise to replace an answer; ``attempt`` counts this run's calls of the stage, from 1.
    """

    def __init__(self, provider, configuration, *, fault=None):
        super().__init__(provider, configuration, transport=httpx.MockTransport(self._answer), api_key="wire-test-key")
        self.simulated, self.fault, self.current = SimulatedProvider(provider), fault, None
        self.attempts, self.openai_calls = Counter(), Counter()

    def generate(self, request):
        self.current = request
        return super().generate(request)

    def _answer(self, wire: httpx.Request) -> httpx.Response:
        request = self.current
        self.attempts[(request.run_id, request.stage)] += 1
        if self.fault is not None:
            replaced = self.fault(self.provider, request, self.attempts[(request.run_id, request.stage)])
            if isinstance(replaced, BaseException):
                raise replaced
            if replaced is not None:
                return replaced
        text = self.simulated.generate(request).output.model_dump_json()
        tokens_in, tokens_out = math.ceil(len(wire.content) / 4), math.ceil(len(text.encode()) / 4) + 400
        if self.provider == "openai":
            cached = CACHED_TOKENS if self.openai_calls[request.run_id] else 0
            self.openai_calls[request.run_id] += 1
            body = {"id": f"resp_{request.step_id}", "object": "response", "status": "completed", "model": self.model,
                    "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}],
                    "usage": {"input_tokens": tokens_in, "input_tokens_details": {"cached_tokens": cached}, "output_tokens": tokens_out,
                              "output_tokens_details": {"reasoning_tokens": 400}, "total_tokens": tokens_in + tokens_out}}
            return httpx.Response(200, headers={"x-request-id": f"req_{request.step_id}"}, json=body)
        if self.provider == "anthropic":
            body = {"id": f"msg_{request.step_id}", "type": "message", "model": self.model, "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": text}],
                    "usage": {"input_tokens": tokens_in, "output_tokens": tokens_out, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}}
            return httpx.Response(200, headers={"request-id": f"req_{request.step_id}"}, json=body)
        body = {"responseId": f"g_{request.step_id}", "modelVersion": self.model, "candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": tokens_in, "candidatesTokenCount": tokens_out - 400, "thoughtsTokenCount": 400,
                                  "totalTokenCount": tokens_in + tokens_out}}
        return httpx.Response(200, json=body)


def cite(provider, request, n):
    """A substantive scripted answer: proposals, synthesis and audit cite option A's quote."""
    if request.stage == "intake":
        return None
    return {"recommendation_option_id": "option_a", "reference_ids": [ref_for(request, "option_a")]}


def back_one_day(factory) -> None:
    """Move every ledger row one day into the past: how the period windows see the next morning (the audit's probes)."""
    with factory.begin() as session:
        for operation in session.scalars(select(BudgetOperation)):
            operation.authorized_at = operation.authorized_at - timedelta(days=1)


def ledger(factory) -> list:
    with factory() as session:
        return list(session.scalars(select(BudgetOperation)))


def certainty(factory) -> dict:
    with factory() as session:
        return {attempt.id: (attempt.provider, attempt.usage_certainty, attempt.response_json.get("error_code") if isinstance(attempt.response_json, dict) else None)
                for attempt in session.scalars(select(Attempt))}


# --- acceptance (1): 30 simulated days of live meetings -----------------------------------------------------------------

def test_thirty_days_of_three_live_meetings_a_day_are_never_refused_for_money(factory, monkeypatch):
    """Acceptance (1): three live meetings a day for 30 simulated days, with cached-prefix OpenAI successes and the
    ordinary failures of real vendors: a timeout before any response header, Anthropic 529s, OpenAI 429s, Google 503s and
    a refused connection. No meeting is refused for money, settled spend stays under half of each cap, nothing unresolved
    is carried into a later day, and the open liability counts every unresolved call once."""
    allow_live_configuration(monkeypatch)
    fund(factory)

    def fault(provider, request, attempt):
        day, meeting = request.run_id.split("_")[-2:]
        day, meeting = int(day), int(meeting)
        if request.stage != "proposal" or attempt != 1:
            return None
        if provider == "openai" and meeting == 0 and day % 5 == 0:
            return httpx.ReadTimeout("synthetic timeout before any response header")
        if provider == "openai" and meeting == 1 and day % 6 == 0:
            return openai_error(429, "rate_limit_exceeded")
        if provider == "anthropic" and meeting == 1 and day % 3 == 0:
            return anthropic_error(529, "overloaded_error")
        if provider == "google" and meeting == 2 and day % 4 == 0:
            return google_error(503)
        if provider == "google" and meeting == 0 and day % 7 == 0:
            return httpx.ConnectError("synthetic connection refused")
        return None

    configuration = wire_configuration()
    registry = {provider: WireAdviser(provider, configuration, fault=fault) for provider in PROVIDERS}
    denied, carried, daily_settled = [], [], []
    for day in range(1, 31):
        if day > 1:
            back_one_day(factory)
        before = operations_exposure(ledger(factory), period="daily")
        if before:
            carried.append((day, before))
        for meeting in range(3):
            run_id = seed(factory, suffix=f"ba1_{day}_{meeting}", config=configuration)
            drain(factory, registry)
            with factory() as session:
                run = session.get(Run, run_id)
                if run.status not in {"completed", "completed_with_limitations"} or any(stop in run.stop_reason for stop in BUDGET_STOPS):
                    denied.append((day, meeting, run.status, run.stop_reason))
        daily_settled.append(operations_exposure([operation for operation in ledger(factory) if operation.status == "settled"], period="daily"))
    assert denied == [], denied
    assert carried == [], f"Unresolved amounts carried into a later day: {carried}"
    # Half of the default 10 USD daily and 50 USD monthly caps.
    assert max(daily_settled) < Decimal("5"), daily_settled
    operations = ledger(factory)
    assert operations_exposure(operations, period="monthly") < Decimal("25")
    unknown = [operation for operation in operations if operation.status == "unknown"]
    outcomes = Counter(certainty(factory).values())
    # The ordinary failures: OpenAI timeouts and 429s and Anthropic 529s stay possibly billed (their vendors' references do
    # not say), Google's 503s are not billed and the refused connections were never sent.
    assert outcomes[("openai", "unknown", "timeout")] == 6 and outcomes[("openai", "unknown", "rate_limit")] == 5
    assert outcomes[("anthropic", "unknown", "transient")] == 10
    assert outcomes[("google", "not_billed", "transient")] == 7 and outcomes[("google", "proven_not_sent", "connection_failure")] == 4
    assert len(unknown) == 21
    # Each unknown call counts in its own day, and once in the open liability, which stays under the 5 USD cap.
    for operation in unknown:
        assert operations_exposure([operation], now=operation.authorized_at, period="daily") == Decimal(operation.reserved_usd)
    assert open_liability(operations) == sum((Decimal(operation.reserved_usd) for operation in unknown), Decimal("0")) < Decimal(DEFAULT_OPEN_LIABILITY_USD)
    # Every successful OpenAI call settled as reported, cached prefix or not.
    with factory() as session:
        cached = [attempt for attempt in session.scalars(select(Attempt).where(Attempt.provider == "openai", Attempt.status == "succeeded"))]
    assert cached and all(attempt.usage_certainty == "reported" for attempt in cached)


# --- A0b.4: sixteen flagship meetings -----------------------------------------------------------------------------------

def test_sixteen_flagship_meetings_with_cached_openai_tokens_leave_no_unknown_exposure(factory, monkeypatch):
    """A0b.4 (IMPROVEMENT_PLAN Phase 0b), offline: sixteen consecutive meetings at flagship prices, whose later OpenAI calls
    report the cached prefix, leave no unknown exposure, and each cached call costs no more than it would uncached."""
    allow_live_configuration(monkeypatch)
    fund(factory, limit="50")
    configuration = wire_configuration(FLAGSHIP, finish_usd="1.00", per_run_usd="5")
    registry = {provider: WireAdviser(provider, configuration) for provider in PROVIDERS}
    outcomes = []
    for meeting in range(16):
        run_id = seed(factory, suffix=f"flagship_{meeting}", config=configuration)
        drain(factory, registry)
        with factory() as session:
            run = session.get(Run, run_id)
            outcomes.append((run.status, run.stop_reason))
    assert set(outcomes) == {("completed", "protocol_complete")}, Counter(outcomes)
    operations = ledger(factory)
    assert [operation.id for operation in operations if operation.status in {"reserved", "unknown"}] == []
    assert open_liability(operations) == 0
    assert registry["openai"].openai_calls and min(registry["openai"].openai_calls.values()) >= 2
    with factory() as session:
        attempts = list(session.scalars(select(Attempt).where(Attempt.provider == "openai")))
    assert attempts and all(attempt.usage_certainty == "reported" for attempt in attempts)
    # Each OpenAI call settles at no more than its tokens cost uncached; the cached ones were read from the shared prefix.
    input_rate, output_rate = (Decimal(rate) for rate in FLAGSHIP["openai"])
    cached = 0
    for attempt in attempts:
        usage = attempt.response_json["usage"]
        uncached = (usage["input_tokens"] * input_rate + usage["output_tokens"] * output_rate) / Decimal(1_000_000)
        assert Decimal(attempt.settled_usd) <= uncached
        cached += usage["input_tokens_details"]["cached_tokens"] > 0
    assert cached == len(attempts) - 16


# --- acceptance (2): error responses settle by each vendor's billing rules ----------------------------------------------

def adapter_failure(provider, answer) -> ProviderFailure:
    adapter = HTTPProvider(provider, single_provider_configuration(provider), transport=httpx.MockTransport(answer), api_key="synthetic-key")
    with pytest.raises(ProviderFailure) as raised:
        adapter.generate(packet())
    return raised.value


@pytest.mark.parametrize("status", [400, 401, 403, 404, 408, 409, 429, 500, 502, 503, 504, 529])
@pytest.mark.parametrize("provider", PROVIDERS)
def test_an_error_response_is_not_billed_only_where_its_vendor_says_so(provider, status):
    """Acceptance (2). Google's billing FAQ says an HTTP 4xx or 5xx error bills nothing, so a Google error carrying Google's
    own error body settles at zero as not billed. OpenAI's and Anthropic's references do not say, so their errors stay
    possibly billed. How each failure is classified and retried does not change."""
    # A 429 carries each vendor's documented rate-limit body, so it stays a rate limit (real-llm-robustness-10).
    body = {"google": lambda: google_error(status), "anthropic": lambda: anthropic_error(status, "rate_limit_error" if status == 429 else "api_error"),
            "openai": lambda: openai_error(status, "rate_limit_exceeded" if status == 429 else "server_error")}[provider]
    failure = adapter_failure(provider, lambda request: body())
    expected = {408: "timeout", 409: "transient", 429: "rate_limit", 401: "authentication", 403: "authentication", 404: "model_unavailable"}.get(
        status, "transient" if status >= 500 else "provider_rejected_request")
    assert failure.code == expected and failure.may_have_sent is True
    assert failure.not_billed is (provider == "google")
    assert (NOT_BILLED_ERRORS[provider] is None) is (provider != "google")


@pytest.mark.parametrize("body", [b"<html>502 Bad Gateway</html>", b"{}", b'{"error": "overloaded"}', b'{"error": {"code": 500, "status": "INTERNAL"}}',
                                  b'{"error": {"code": "503", "status": "UNAVAILABLE", "message": "x"}}', b'[1, 2]', b'{"error": {"code": 503, "message": "x"}}'])
def test_a_google_error_without_googles_own_error_body_stays_possibly_billed(body):
    """Only the vendor's own well-formed error counts: an intermediary's page, or a body of another shape, stays unknown."""
    failure = adapter_failure("google", lambda request: httpx.Response(503, content=body))
    assert failure.code == "transient" and failure.not_billed is False


def test_a_google_error_body_is_read_only_up_to_its_bound():
    from round_robin.providers.http import MAX_ERROR_BYTES
    padded = json.dumps({"error": {"code": 503, "message": "x" * MAX_ERROR_BYTES, "status": "UNAVAILABLE"}}).encode()
    assert adapter_failure("google", lambda request: httpx.Response(503, content=padded)).not_billed is False
    assert adapter_failure("google", lambda request: google_error(503)).not_billed is True


@pytest.mark.parametrize(("raised", "sent"), [(httpx.ConnectError, False), (httpx.ConnectTimeout, False), (httpx.ReadTimeout, True),
                                              (httpx.WriteTimeout, True), (httpx.ReadError, True), (httpx.RemoteProtocolError, True)])
def test_only_a_connection_that_was_never_made_is_proven_not_sent(raised, sent):
    def answer(request):
        raise raised("synthetic transport failure", request=request)
    failure = adapter_failure("openai", answer)
    assert failure.may_have_sent is sent and failure.not_billed is False and failure.retryable


def test_the_deadline_transport_reports_every_connection_phase_failure_as_a_connect_error(monkeypatch):
    """DNS, TCP and TLS failures, and a deadline that runs out before the connection is made, surface as httpx.ConnectError
    or httpx.ConnectTimeout, which the adapter settles as not sent; a deadline that runs out afterwards stays a read timeout."""
    import time
    with pytest.raises(httpcore.ConnectTimeout):
        transport._connect_remaining(time.monotonic() - 1)
    with pytest.raises(httpcore.ReadTimeout):
        transport._remaining(time.monotonic() - 1)
    # transport.py's clock stands still for these two reads, so the cap and what is left of the deadline decide exactly.
    with monkeypatch.context() as stopped:
        stopped.setattr(transport, "time", SimpleNamespace(monotonic=lambda: 100.0))
        assert transport._connect_remaining(110.0, 2.0) == 2.0
        assert transport._connect_remaining(101.5, 2.0) == 1.5
    with pytest.raises(httpx.ConnectTimeout):
        with transport._httpx_errors():
            raise httpcore.ConnectTimeout("synthetic")
    with pytest.raises(httpx.ConnectError):
        with transport._httpx_errors():
            raise httpcore.ConnectError("synthetic")
    with pytest.raises(httpx.TimeoutException) as later:
        with transport._httpx_errors():
            raise httpcore.ReadTimeout("synthetic")
    assert not isinstance(later.value, httpx.ConnectTimeout)
    # End to end through the real transport: a refused TCP connection, and a deadline that has already passed.
    monkeypatch.setattr(transport, "_addresses", lambda host, port, deadline: ["192.0.2.1"])

    def refuse(self, host, port, timeout=None, local_address=None, socket_options=None):
        raise httpcore.ConnectError("synthetic refusal")

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", refuse)
    for deadline in (time.monotonic() + HANG_GUARD_SECONDS, time.monotonic() - 1):
        adapter = HTTPProvider("openai", single_provider_configuration("openai"), transport=transport.DeadlineHTTPTransport(deadline), api_key="synthetic-key")
        with pytest.raises(ProviderFailure) as raised:
            adapter.generate(packet())
        assert raised.value.may_have_sent is False and raised.value.code in {"connection_failure", "timeout"}


def test_a_live_meeting_settles_unbilled_and_unsent_calls_at_zero_and_keeps_the_rest_unknown(factory, monkeypatch):
    """Through the real worker: Google's 503 settles at zero as not billed, a refused connection as not sent, and an
    Anthropic 529 stays unknown at its bound, in its own day and in the open liability."""
    allow_live_configuration(monkeypatch)
    fund(factory)

    def fault(provider, request, attempt):
        if request.stage != "proposal" or attempt != 1:
            return None
        return {"google": google_error(503), "anthropic": anthropic_error(529, "overloaded_error"),
                "openai": httpx.ConnectError("synthetic connection refused")}[provider]

    configuration = wire_configuration()
    run_id = seed(factory, suffix="feeders", config=configuration)
    drain(factory, {provider: WireAdviser(provider, configuration, fault=fault) for provider in PROVIDERS})
    with factory() as session:
        run = session.get(Run, run_id)
        assert run.status == "completed", (run.status, run.stop_reason)
        failed = {attempt.provider: attempt for attempt in session.scalars(select(Attempt).where(Attempt.status != "succeeded"))}
        rows = {provider: session.get(BudgetOperation, attempt.id) for provider, attempt in failed.items()}
    assert (failed["google"].usage_certainty, failed["google"].settled_usd, rows["google"].status, rows["google"].settled_usd) == ("not_billed", "0", "settled", "0")
    assert (failed["openai"].usage_certainty, rows["openai"].status, rows["openai"].settled_usd) == ("proven_not_sent", "settled", "0")
    assert (failed["anthropic"].usage_certainty, rows["anthropic"].status, failed["anthropic"].provider_request_id) == ("unknown", "unknown", "req_synthetic_529")
    assert open_liability(ledger(factory)) == Decimal(rows["anthropic"].reserved_usd)


# --- acceptance (3): searches settle at their frozen price ---------------------------------------------------------------

class SearchTransport:
    """Brave's search endpoint: answers ``status`` with ``body``, or raises ``failure``."""

    def __init__(self, status=200, body=b'{"web": {"results": [{"title": "Quote", "url": "https://example.com/quote"}]}}', failure=None):
        self.status, self.body, self.failure, self.calls = status, body, failure, 0

    def get(self, target, **kwargs):
        from round_robin.research.fetcher import FetchResponse
        self.calls += 1
        if self.failure:
            raise self.failure
        return FetchResponse(self.status, {"content-type": "application/json"}, self.body)


@pytest.mark.parametrize(("case", "billing"), [("answered", "billed"), ("error_status", "not_billed"), ("rate_limited", "not_billed"),
                                               ("broken_body", "billed"), ("no_credentials", "not_sent"), ("no_destination", "not_sent"),
                                               ("transport_failure", "unknown")])
def test_brave_search_records_what_a_search_cost(case, billing):
    """Brave bills only successful requests (its rate-limiting guide): a search that answered costs its price, one Brave
    answered with an error costs nothing, one never sent costs nothing, and a transport failure after sending is unknown."""
    from round_robin.research.fetcher import FetchRejected, FetchUnavailable
    from round_robin.research.search import BraveSearch

    def resolver(host):
        if case == "no_destination":
            raise FetchUnavailable("synthetic DNS failure")
        return ["93.184.216.34"]

    search_transport = {"answered": SearchTransport(), "error_status": SearchTransport(status=503), "rate_limited": SearchTransport(status=429),
                        "broken_body": SearchTransport(body=b"not json"), "no_credentials": SearchTransport(), "no_destination": SearchTransport(),
                        "transport_failure": SearchTransport(failure=FetchUnavailable("synthetic reset after sending"))}[case]
    adapter = BraveSearch(transport=search_transport, resolver=resolver, api_key="" if case == "no_credentials" else "synthetic-key")
    if case == "answered":
        assert [hit.url for hit in adapter.search("approved public terms")] == ["https://example.com/quote"]
        return
    with pytest.raises((FetchRejected, FetchUnavailable)) as raised:
        adapter.search("approved public terms")
    assert getattr(raised.value, "billing", "unknown") == billing
    assert search_transport.calls == (0 if billing == "not_sent" else 1)


@pytest.mark.parametrize(("billing", "status", "settled"), [("billed", "settled", "0.01"), ("not_billed", "settled", "0"), ("not_sent", "settled", "0"),
                                                            ("unknown", "unknown", None)])
def test_each_search_settles_by_what_it_cost_and_leaves_later_periods(research_run, billing, status, settled):
    """Acceptance (3): a search settles at its frozen price when it was answered, at zero when Brave answered with an error
    or it was never sent, and stays unknown at that price only when its outcome is ambiguous. Settled or not, it counts
    only in its own day and month."""
    from round_robin.research.fetcher import FetchUnavailable
    from round_robin.research.search import SearchHit
    from round_robin.research.service import execute_research, schedule_research

    class Search:
        def __init__(self):
            self.queries = []

        def search(self, query, **kwargs):
            self.queries.append(query)
            if billing == "billed":
                return [SearchHit("Public quote", "https://example.com/quote")]
            error = FetchUnavailable("synthetic search failure")
            if billing != "unknown":
                error.billing = billing
            raise error

    with research_run.begin() as session:
        assert schedule_research(session, session.get(Run, "run_local"))
    search = Search()
    execute_research("run_local", session_factory=research_run, search=search, transport=PageFixture(), resolver=lambda host: ["93.184.216.34"])
    with research_run() as session:
        searches = list(session.scalars(select(BudgetOperation).where(BudgetOperation.kind == "public_search")))
    assert len(searches) == len(search.queries) == 3
    assert {(row.status, row.settled_usd) for row in searches} == {(status, settled)}
    if billing == "billed":
        assert {row.metadata_json["pricing_version"] for row in searches} == {"synthetic_price_v1"}
    day = searches[0].authorized_at
    counted = Decimal("0.03") if billing in {"billed", "unknown"} else Decimal("0")
    assert operations_exposure(searches, now=day, period="daily") == counted
    assert operations_exposure(searches, now=day + timedelta(days=1), period="daily") == 0
    assert operations_exposure(searches, now=day + timedelta(days=40), period="monthly") == 0
    assert open_liability(searches) == (Decimal("0.03") if billing == "unknown" else 0)


# --- acceptance (4): the leftover finish hold ---------------------------------------------------------------------------

def test_the_leftover_finish_hold_is_released_once_no_final_role_remains(factory, monkeypatch):
    """Acceptance (4): once the synthesis and the audit have drawn their allocations, what is left of the hold can fund
    nothing, so it is released at once instead of being counted until the meeting ends; a correction still funds a fresh
    allocation."""
    allow_live_configuration(monkeypatch)
    fund(factory)
    run_id = seed(factory, config=live_configuration())
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        from round_robin.orchestration.controller import advance_run
        advance_run(session, run)
        hold = checked_finish_hold(session, run, lock=True)
        assert hold.reserved_usd == "0.40"
        for role in ("synthesis", "audit"):
            session.add(Step(id=f"step_{role}", run_id=run_id, stage=role, role_slot_id=role, provider="openai", status="pending"))
        session.flush()
        authorize_operation(session, run, "synthesis_call", "model", "0.05", step=session.get(Step, "step_synthesis"), finish_role="synthesis")
        assert Decimal(hold.reserved_usd) == Decimal("0.35") and hold.metadata_json["roles_remaining"] == ["audit"]
        authorize_operation(session, run, "audit_call", "model", "0.05", step=session.get(Step, "step_audit"), finish_role="audit")
        assert hold.status == "held" and hold.reserved_usd == "0" and hold.metadata_json["roles_remaining"] == []
        operations = list(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id)))
        assert operations_exposure(operations) == Decimal("0.10")
        # A correction funds its own allocation from the caps.
        from round_robin.orchestration.controller import _reserve_correction
        assert _reserve_correction(session, run)
        assert hold.reserved_usd == "0.40" and hold.metadata_json["roles_remaining"] == ["synthesis", "audit"]
        checked_finish_hold(session, run, lock=True)


# --- the open-liability cap ----------------------------------------------------------------------------------------------

def unresolved_rows(factory, *, total: str, days_ago: int = 3) -> None:
    """``total`` USD of unknown calls from an earlier day, without a provider request identity (a timeout before any header)."""
    with factory.begin() as session:
        session.add(BudgetOperation(id="earlier_unknown", run_id=None, owner_id=OWNER, kind="model", status="unknown", reserved_usd=total,
                                    settled_usd=None, authorized_at=datetime.now(timezone.utc) - timedelta(days=days_ago), metadata_json={"model_call": True}))


def test_the_open_liability_cap_refuses_a_new_meeting_before_it_spends_anything(factory, monkeypatch):
    """A new meeting starts only while the unresolved exposure of every period, with its finish hold, fits the cap: one that
    does not fit fails at admission with open_liability_cap_reached and nothing spent. Unresolved exposure from earlier
    days counts here and nowhere else."""
    allow_live_configuration(monkeypatch)
    fund(factory)
    unresolved_rows(factory, total="4.70")
    refused = seed(factory, suffix="refused", config=live_configuration())
    drain(factory, {provider: ScriptedAdviser(provider, cite) for provider in PROVIDERS})
    with factory() as session:
        run = session.get(Run, refused)
        assert (run.status, run.stop_reason) == ("failed", "open_liability_cap_reached")
        assert not list(session.scalars(select(Attempt).where(Attempt.run_id == refused)))
        assert [operation.status for operation in session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == refused))] in ([], ["released"])
    # The same unknown 4.70 USD does not touch today's daily window: below the cap a meeting starts and completes.
    with factory.begin() as session:
        session.get(BudgetOperation, "earlier_unknown").reserved_usd = "4.60"
    accepted = seed(factory, suffix="accepted", config=live_configuration())
    drain(factory, {provider: ScriptedAdviser(provider, cite) for provider in PROVIDERS})
    with factory() as session:
        assert session.get(Run, accepted).status in {"completed", "completed_with_limitations"}
    assert operations_exposure(ledger(factory), period="daily") < Decimal("1")


def test_the_open_liability_cap_never_stops_a_meeting_already_running(factory, monkeypatch):
    """A meeting that started under the cap goes on when unknown calls, its own included, push the open liability past it."""
    allow_live_configuration(monkeypatch)
    fund(factory)
    started = {}

    def script(provider, request, n):
        if request.stage == "proposal" and provider == "google" and not started:
            started["pushed"] = True
            with factory.begin() as session:
                session.add(BudgetOperation(id="pushed_unknown", run_id=None, owner_id=OWNER, kind="model", status="unknown", reserved_usd="6",
                                            settled_usd=None, authorized_at=datetime.now(timezone.utc) - timedelta(days=2), metadata_json={"model_call": True}))
            return ProviderFailure("timeout", retryable=False, may_have_sent=True)
        return cite(provider, request, n)

    run_id = seed(factory, suffix="running", config=live_configuration())
    drain(factory, {provider: ScriptedAdviser(provider, script) for provider in PROVIDERS})
    with factory() as session:
        run = session.get(Run, run_id)
        assert run.status in {"completed", "completed_with_limitations"} and "liability" not in run.stop_reason, (run.status, run.stop_reason)
    assert open_liability(ledger(factory)) > Decimal(DEFAULT_OPEN_LIABILITY_USD)
    # The next meeting is refused before it spends anything.
    refused = seed(factory, suffix="next", config=live_configuration())
    drain(factory, {provider: ScriptedAdviser(provider, cite) for provider in PROVIDERS})
    with factory() as session:
        assert session.get(Run, refused).stop_reason == "open_liability_cap_reached"


def test_the_lower_of_the_policy_and_the_frozen_open_liability_cap_applies(factory, monkeypatch):
    allow_live_configuration(monkeypatch)
    fund(factory)
    unresolved_rows(factory, total="1.70")
    for policy_cap, frozen_cap, refused in [(None, None, False), ("2", None, True), (None, "2", True), ("3", "2.10", False), ("2.10", "3", False), ("8", "2", True)]:
        configuration = live_configuration()
        if frozen_cap:
            configuration["aggregate_funding"] = {"deployment_open_liability_usd": frozen_cap}
        run_id = seed(factory, suffix=f"cap_{policy_cap}_{frozen_cap}", config=configuration)
        with factory.begin() as session:
            deployment, _ = lock_policies(session, OWNER)
            metadata = {key: value for key, value in deployment.metadata_json.items() if key != "open_liability_usd"}
            deployment.metadata_json = {**metadata, **({"open_liability_usd": policy_cap} if policy_cap else {})}
        with factory.begin() as session:
            run = lock_work_run(session, run_id)
            if refused:
                with pytest.raises(BudgetDenied, match="^open_liability_cap_reached$"):
                    _policy_checks(session, run, Decimal("0.40"), start=True)
            else:
                _policy_checks(session, run, Decimal("0.40"), start=True)
            # Only a start meets the cap.
            _policy_checks(session, run, Decimal("0.40"))


def test_the_operator_file_sets_the_open_liability_cap_and_spend_lock_records_it(operator, tmp_path, monkeypatch, capsys):
    """aggregate_funding.deployment_open_liability_usd is optional: a file without it keeps its canonical hash, one with it
    must hold at least one finish reserve, and `ops spend-lock --unlock` records it in the deployment policy, or removes a
    recorded one when the file sets none, so the default applies."""
    from dataclasses import replace
    from round_robin import ops
    from round_robin.database.models import PolicyBucket
    from round_robin.database.services import canonical_hash
    raw = synthetic_configuration()
    plain = ProviderConfiguration.model_validate(raw)
    assert "deployment_open_liability_usd" not in plain.model_dump(mode="json")["aggregate_funding"]
    assert canonical_hash(plain.model_dump(mode="json")) == canonical_hash(ProviderConfiguration.model_validate(json.loads(plain.model_dump_json())).model_dump(mode="json"))
    with pytest.raises(ValueError, match="finish reserve"):
        ProviderConfiguration.model_validate({**raw, "aggregate_funding": {**raw["aggregate_funding"], "deployment_open_liability_usd": "0.30"}})
    with pytest.raises(ValueError, match="positive"):
        ProviderConfiguration.model_validate({**raw, "aggregate_funding": {**raw["aggregate_funding"], "deployment_open_liability_usd": "0"}})
    capped = {**raw, "aggregate_funding": {**raw["aggregate_funding"], "deployment_open_liability_usd": "12.5"}}
    assert ProviderConfiguration.model_validate(capped).model_dump(mode="json")["aggregate_funding"]["deployment_open_liability_usd"] == "12.5"
    assert canonical_hash(ProviderConfiguration.model_validate(capped).model_dump(mode="json")) != canonical_hash(plain.model_dump(mode="json"))
    app, settings = operator
    path = tmp_path / "synthetic-funding.json"
    for file, recorded in [(capped, "12.5"), (raw, None)]:
        path.write_text(json.dumps(file))
        monkeypatch.setattr(ops, "Settings", lambda: replace(settings, paid_access_enabled=True, provider_config_file=path))
        assert execute(capsys, "spend-lock", "--unlock", "--owner", "owner_cap")["spending_locked"] is False
        with app.state.session_factory() as session:
            policies = {bucket.key: bucket.metadata_json for bucket in session.scalars(select(PolicyBucket))}
        assert policies["deployment"].get("open_liability_usd") == recorded
        assert "open_liability_usd" not in policies["owner:owner_cap"]


# --- releasing a closed period's unresolved calls -------------------------------------------------------------------------

def statement_file(tmp_path, **changes):
    statement = {"provider": "anthropic", "period": "2026-11", "final": True, "statement_id": "inv_synthetic_2026_11", "total_usd": "0.60",
                 "usage_evidence": {"source": "synthetic vendor statement"}}
    statement.update(changes)
    path = tmp_path / "statement.json"
    path.write_text(json.dumps(statement))
    return path


def booked_ledger(factory):
    """An Anthropic, an OpenAI and a search operation of November 2026, unresolved and settled, and one of December."""
    november, december = datetime(2026, 11, 20, tzinfo=timezone.utc), datetime(2026, 12, 2, tzinfo=timezone.utc)
    run_id = seed(factory, suffix="statement", config=live_configuration())
    rows = [("anthropic_unknown", "model", "unknown", "0.30", None, november, "anthropic"), ("anthropic_stale", "model", "reserved", "0.20", None, november, "anthropic"),
            ("anthropic_settled", "model", "settled", "0.30", "0.25", november, "anthropic"), ("anthropic_december", "model", "unknown", "0.30", None, december, "anthropic"),
            ("openai_unknown", "model", "unknown", "0.40", None, november, "openai"), ("search_unknown", "public_search", "unknown", "0.01", None, november, None)]
    with factory.begin() as session:
        session.add(Step(id="step_statement", run_id=run_id, stage="proposal", role_slot_id="anthropic", provider="anthropic", status="failed"))
        session.flush()
        for identity, kind, status, reserved, settled, at, provider in rows:
            session.add(BudgetOperation(id=identity, run_id=run_id, owner_id=OWNER, kind=kind, status=status, reserved_usd=reserved, settled_usd=settled,
                                        authorized_at=at, metadata_json={"model_call": kind == "model"}))
            if provider:
                session.add(Attempt(id=identity, run_id=run_id, step_id="step_statement", provider=provider, status="unknown", reserved_usd=reserved,
                                    usage_certainty="unknown"))
    return run_id


def test_a_vendor_statement_releases_its_closed_periods_unresolved_calls(factory, tmp_path):
    """The operator's record of a vendor's final statement for a closed month settles that vendor's unknown and stale
    reserved calls of the month at the full amount they already counted, bound to the statement's digest: the month's
    window keeps its total, the open liability falls by exactly that much, and nothing else changes."""
    booked_ledger(factory)
    before = ledger(factory)
    november = datetime(2026, 11, 20, tzinfo=timezone.utc)
    path = statement_file(tmp_path)
    result = book_statement(factory, provider="anthropic", period="2026-11", statement=path, now=datetime(2026, 12, 15, tzinfo=timezone.utc))
    import hashlib
    assert result == {"provider": "anthropic", "period": "2026-11", "statement_sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "booked": 2,
                      "booked_usd": "0.50", "operation_ids": ["anthropic_stale", "anthropic_unknown"]}
    after = {operation.id: operation for operation in ledger(factory)}
    assert (after["anthropic_unknown"].status, after["anthropic_unknown"].settled_usd) == ("settled", "0.30")
    assert (after["anthropic_stale"].status, after["anthropic_stale"].settled_usd) == ("settled", "0.20")
    assert after["anthropic_unknown"].metadata_json["period_statement_sha256"] == result["statement_sha256"]
    assert after["anthropic_unknown"].metadata_json["settled_by"] == "period_statement"
    for untouched in ("anthropic_december", "openai_unknown", "search_unknown"):
        assert after[untouched].status == "unknown"
    assert operations_exposure(list(after.values()), now=november, period="monthly") == operations_exposure(before, now=november, period="monthly")
    assert open_liability(list(after.values())) == open_liability(before) - Decimal("0.50")
    # A search belongs to Brave's statement.
    book_statement(factory, provider="brave_search", period="2026-11-20", statement=statement_file(tmp_path, provider="brave_search", period="2026-11-20", total_usd="0.01"),
                   now=datetime(2026, 12, 15, tzinfo=timezone.utc))
    assert {operation.id: operation.status for operation in ledger(factory)}["search_unknown"] == "settled"


@pytest.mark.parametrize(("change", "now", "reason"), [
    ({}, datetime(2026, 12, 1, 0, 30, tzinfo=timezone.utc), "ended"),
    ({"final": False}, None, "final vendor statement"),
    ({"provider": "openai"}, None, "final vendor statement"),
    ({"period": "2026-10"}, None, "final vendor statement"),
    ({"statement_id": " "}, None, "final vendor statement"),
    ({"usage_evidence": None}, None, "final vendor statement"),
    ({"total_usd": "-1"}, None, "total_usd"),
    ({"total_usd": "1e31"}, None, "total_usd"),
    ({"total_usd": "0.76"}, None, "exceeds"),
])
def test_a_statement_is_refused_unless_final_bound_to_its_period_and_covered(factory, tmp_path, change, now, reason):
    """Refused, changing nothing: before the period has ended and its calls have finished, a statement that is not final or
    names another vendor or period, an invalid total, or a total above everything recorded and reserved for the period
    (0.25 settled and 0.50 unresolved), which settling at those bounds would undercount."""
    booked_ledger(factory)
    before = {operation.id: (operation.status, operation.settled_usd) for operation in ledger(factory)}
    with pytest.raises(OperationError, match=reason):
        book_statement(factory, provider="anthropic", period="2026-11", statement=statement_file(tmp_path, **change), now=now or datetime(2026, 12, 15, tzinfo=timezone.utc))
    assert {operation.id: (operation.status, operation.settled_usd) for operation in ledger(factory)} == before


def test_a_statement_changes_nothing_when_it_is_not_json_or_meets_an_out_of_contract_amount(factory, tmp_path):
    booked_ledger(factory)
    before = {operation.id: (operation.status, operation.settled_usd) for operation in ledger(factory)}
    garbled = tmp_path / "garbled.json"
    garbled.write_text("not a statement")
    with pytest.raises(OperationError, match="final vendor statement"):
        book_statement(factory, provider="anthropic", period="2026-11", statement=garbled, now=datetime(2026, 12, 15, tzinfo=timezone.utc))
    with factory.begin() as session:
        session.get(BudgetOperation, "anthropic_unknown").reserved_usd = "not-money"
    with pytest.raises(OperationError, match="out of contract"):
        book_statement(factory, provider="anthropic", period="2026-11", statement=statement_file(tmp_path), now=datetime(2026, 12, 15, tzinfo=timezone.utc))
    assert {operation.id: (operation.status, operation.settled_usd) for operation in ledger(factory)} == before


def test_an_operation_whose_time_cannot_be_read_is_never_booked_by_a_statement(factory, tmp_path):
    booked_ledger(factory)
    with factory.begin() as session:
        session.add(BudgetOperation(id="timeless_unknown", run_id=None, owner_id=OWNER, kind="model", status="unknown", reserved_usd="0.10",
                                    authorized_at=None, metadata_json={"model_call": True, "provider": "anthropic"}))
    result = book_statement(factory, provider="anthropic", period="2026-11", statement=statement_file(tmp_path), now=datetime(2026, 12, 15, tzinfo=timezone.utc))
    assert "timeless_unknown" not in result["operation_ids"]
    with factory() as session:
        assert session.get(BudgetOperation, "timeless_unknown").status == "unknown"


def test_an_unresolved_amount_whose_time_cannot_be_read_counts_in_every_window():
    """Conservatively, an unresolved amount without a readable authorization time counts in every day and month; a settled
    charge's time is always read, so one that cannot be read fails the ledger, as before."""
    from types import SimpleNamespace
    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    unknown = SimpleNamespace(status="unknown", authorized_at=None, reserved_usd="0.30", settled_usd=None, metadata_json={})
    assert operations_exposure([unknown], now=now, period="daily") == operations_exposure([unknown], now=now, period="monthly") == Decimal("0.30")
    settled = SimpleNamespace(status="settled", authorized_at=None, reserved_usd="0.30", settled_usd="0.30", metadata_json={})
    with pytest.raises(AttributeError):
        operations_exposure([settled], now=now, period="daily")


@pytest.mark.parametrize("period", ["2026-13", "2026-1", "november", "2026-11-31", "2026/11"])
def test_a_statement_period_is_a_utc_month_or_day(factory, tmp_path, period):
    with pytest.raises(OperationError, match="period"):
        book_statement(factory, provider="anthropic", period=period, statement=statement_file(tmp_path, period=period), now=datetime(2027, 1, 1, tzinfo=timezone.utc))


def test_the_operator_books_a_statement_from_the_command_line(operator, tmp_path, capsys):
    app, _ = operator
    with app.state.session_factory.begin() as session:
        session.add(BudgetOperation(id="google_unknown", run_id=None, owner_id=OWNER, kind="model", status="unknown", reserved_usd="0.12",
                                    authorized_at=datetime(2026, 11, 3, tzinfo=timezone.utc), metadata_json={"model_call": True, "provider": "google"}))
    path = statement_file(tmp_path, provider="google", period="2026-11-03", total_usd="0")
    assert execute(capsys, "usage-book-statement", "--provider", "google", "--period", "2026-11-03", "--statement", str(path))["operation_ids"] == ["google_unknown"]
    with app.state.session_factory() as session:
        assert session.get(BudgetOperation, "google_unknown").status == "settled"
    assert execute(capsys, "usage-book-statement", "--provider", "google", "--period", "2099-01", "--statement", str(path), status=1)["status"] == "blocked"


# --- the rule, as a property ---------------------------------------------------------------------------------------------

STATUSES = ("settled", "reserved", "unknown", "held", "released")


@settings(max_examples=300, deadline=None)
@given(rows=st.lists(st.tuples(st.sampled_from(STATUSES), st.integers(min_value=-70, max_value=0), st.integers(min_value=0, max_value=500),
                               st.integers(min_value=0, max_value=500), st.integers(min_value=0, max_value=500)), max_size=12),
       now_offset=st.integers(min_value=0, max_value=70))
def test_every_amount_counts_once_in_its_own_period_and_only_holds_follow_the_clock(rows, now_offset):
    """For any ledger: a day's or month's window holds exactly the settled, reserved and unknown amounts authorized in it,
    each once at its highest known amount, plus every finish hold still held; nothing unresolved from an earlier period is
    carried; the open liability is every unresolved amount once; and the run's own total is the sum of both."""
    from types import SimpleNamespace
    origin = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
    operations = [SimpleNamespace(status=status, authorized_at=origin + timedelta(days=offset + 70), reserved_usd=str(Decimal(reserved) / 100),
                                  settled_usd=str(Decimal(settled) / 100), metadata_json={"conservative_booking_usd": str(Decimal(booking) / 100)} if booking else {})
                  for status, offset, reserved, settled, booking in rows]
    now = origin + timedelta(days=now_offset + 70)

    def amount(operation):
        if operation.status == "settled":
            return Decimal(operation.settled_usd)
        return max(Decimal(operation.reserved_usd), Decimal(operation.settled_usd), Decimal(operation.metadata_json.get("conservative_booking_usd", "0")))

    for period, same in (("daily", lambda at: at.date() == now.date()), ("monthly", lambda at: (at.year, at.month) == (now.year, now.month))):
        expected = sum((amount(operation) for operation in operations if operation.status != "released" and (operation.status == "held" or same(operation.authorized_at))), Decimal("0"))
        assert operations_exposure(operations, now=now, period=period) == expected
    unresolved = sum((amount(operation) for operation in operations if operation.status in {"reserved", "unknown", "held"}), Decimal("0"))
    assert open_liability(operations) == unresolved
    assert operations_exposure(operations, now=now) == unresolved + sum((amount(operation) for operation in operations if operation.status == "settled"), Decimal("0"))
