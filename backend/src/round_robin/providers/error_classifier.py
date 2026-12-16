"""What a vendor's HTTP error response is, and how long it asks the caller to wait (real-llm-robustness-10; docs/adr/0019).

``classify`` is pure: it reads the provider, the HTTP status, the response headers, the body (at most MAX_ERROR_BYTES,
or None when it could not be read whole) and the current time it is given, and does no I/O of its own. It returns an
ErrorClass: the failure's code, whether one retry on the same provider may succeed, the seconds the vendor asks the
caller to wait first, and whether the vendor declined a retry. providers/http.py ``HTTPProvider._http_failure`` reads
the body and raises the ProviderFailure this returns; rd-11's gateway/recovery.py reuses it unchanged.

- **A 429 is a rate limit only when the vendor's own error body says so**: OpenAI ``error.code`` ``rate_limit_exceeded``
  or ``slow_down``; Anthropic ``error.type`` ``rate_limit_error`` with no ``error.details.error_code`` or with
  ``ramp_limit_exceeded``; Gemini ``RESOURCE_EXHAUSTED`` without a quota of a day or longer in its QuotaFailure, or the
  Interactions API's string codes ``rate_limit_exceeded`` and ``too_many_requests``. Every other 429 is
  ``credit_exhausted``: an exhausted balance or a spend, usage or daily quota limit (OpenAI ``insufficient_quota``,
  ``credit_balance_exhausted`` and the ``*_spend_limit_exceeded`` and ``organization_usage_limit_exceeded`` codes;
  Anthropic ``enforced_spend_limit_reached``; Gemini's daily QuotaFailure and the Interactions API's ``quota_exceeded``),
  and also a 429 whose body names none of these, a code the vendor does not document, an unreadable body or another
  vendor's. Retrying such an error cannot restore access, so it is never retried on the same provider, and a moderator
  role moves to its fallback provider (orchestration/policies.py).
- **The wait a vendor asks for is returned whole, never capped**: the ``retry-after`` header in seconds or as an HTTP date
  (relative to the response's own ``Date`` header when it has one), and Gemini's ``RetryInfo.retryDelay``; the longer when
  both are given, since each is a minimum. An OpenAI rate limit that names neither is waited out by its ``x-ratelimit-*``
  headers, which describe each of its limits (requests, tokens and project tokens) on its own: the wait is the reset of
  the limit whose ``x-ratelimit-remaining-*`` reads 0, the one the request exhausted (the longest such reset when several
  read 0), and a limit that was not hit is never waited for. When no limit reads 0, or one that does has no readable
  reset, the headers do not say when the limit that refused the request resets, and the wait is the longest readable
  reset of any limit, by which every limit whose reset can be read is back to its initial state (the safe default).
  Recovery decides whether the wait fits the time left (orchestration/policies.py ``plan_recovery``); nothing here clips
  it to a default.
- **``x-should-retry: false``** makes a retryable failure not retryable and marks it ``retry_declined``: the vendor says a
  retry would not succeed, so the request is not sent to that provider again, and a moderator role moves to its fallback
  provider at once. ``x-should-retry: true`` never makes a failure retryable that is not.
- Every other status keeps its class: 401 and 403 ``authentication``, 402 ``credit_exhausted``, 404 ``model_unavailable``,
  408 ``timeout``, 409 and 5xx (Anthropic's 529 included) ``transient``, and anything else ``provider_rejected_request``.
- **A vendor's refusal of the output schema** is told apart by ``schema_rejection``, also pure: a 400 whose error body is
  the vendor refusing the schema itself (OpenAI's code ``invalid_json_schema``, Anthropic's documented "Schema is too
  complex for compilation", a Gemini INVALID_ARGUMENT whose message names the schema and a state-machine limit), with the
  vendor's message. providers/http.py raises it as ``provider_schema_rejected`` for a run frozen with
  ROUND_ROBIN_REAL_MODEL_V0 (gap-vendor-schema-1 and -2; docs/adr/0021); any other 400 keeps its class.
- **The work is bounded by what arrived.** A response is classified after it has arrived, where the call's total deadline
  no longer applies, so nothing here may cost more than a pass over what it reads. The body is read only up to
  MAX_ERROR_BYTES, and none of it is used when it broke off before its end (providers/http.py
  ``HTTPProvider._error_body``). Every header value is read in one pass, by anchored patterns (each part of a reset
  matched where the previous one ended) or by the standard library's date parser. An ``x-ratelimit-reset-*`` value
  longer than MAX_DURATION_CHARS names no reset, after which the rule above goes on without it. No header block a
  transport accepts (httpcore takes up to 100 KiB) can then hold the worker past its deadline.

Sources, read 2026-12-16:
- OpenAI: developers.openai.com/api/docs/guides/error-codes (429 rate_limit_exceeded, slow_down, credit_balance_exhausted,
  organization_spend_limit_exceeded, project_spend_limit_exceeded, api_key_spend_limit_exceeded,
  organization_usage_limit_exceeded, error.type insufficient_quota on billing errors, 503 server_is_overloaded; "Retrying
  billing, spend, or quota errors won't restore API access") and /guides/rate-limits: Retry-After is "The minimum number
  of seconds to wait before retrying a temporary rate-limit error, when present", on a 429 rate limit or a 503 overload;
  x-ratelimit-remaining-requests is "The remaining number of requests that are permitted before exhausting the rate
  limit" and x-ratelimit-reset-requests "The time until the rate limit (based on requests) resets to its initial state",
  and the same for tokens and for "the project-scoped token rate limit" ("Project-token headers may be present when a
  project-scoped token limit applies"), with the sample resets "1s", "6m0s" and "3s", Go durations (below; the page
  gives no other format for a reset value); "Rate limits can be hit across any of the options depending on what occurs
  first"; "If Retry-After is missing, increase the delay between retries and add a small random delay"; "The API also
  returns 429 for billing errors" and "Check error.code even if the SDK raises a rate limit exception". error.type is
  read only for a billing signal: neither page documents a type that names the limit hit. Neither page mentions
  x-should-retry; openai-python's _base_client.py (_should_retry and _http_stop_reason) follows it, "false" meaning the
  response is not retryable.
- Anthropic: the claude-api skill (shared/error-codes.md) and platform.claude.com/docs/en/api/errors, /api/rate-limits and
  /api/$shared (ErrorDetails): a 429 rate_limit_error is a rate limit, the usage tier's monthly spend cap or a spend limit
  on the Claude Code workspace; on the Messages API the spend cap carries error.details.error_code
  enforced_spend_limit_reached and no retry-after; a ramp limit carries ramp_limit_exceeded and a retry-after;
  contract_spend_limit_reached, linked_organization_spend_limit_reached and linked_organization_billing_unavailable name
  other spend or billing limits; retry-after is "the number of seconds to wait"; 529 overloaded_error; "Don't retry if
  the response's x-should-retry header is false", and "If the response has an x-should-retry header (true or false), the
  SDK follows it". Its rule for a code it does not list ("If an error has no code or has a code that you don't
  recognize, handle it by its type or HTTP status") cannot settle a 429, whose type and status the rate limit shares with
  the spend limits, so an unknown code under rate_limit_error takes the safe default (docs/adr/0019).
- Google: aistudio.google.com/docs/troubleshooting (429 RESOURCE_EXHAUSTED is retried with backoff; a 402, do not retry),
  /docs/api-errors ("a reference for all Interactions API error codes": rate_limit_exceeded and too_many_requests are
  per-minute or per-second limits and quota_exceeded the daily quota, in a string error.code; the adapter's
  generateContent answers with google.rpc.Status and an integer code instead, so these are read only if such a body
  arrives), /docs/rate-limits (requests per day reset at midnight Pacific time) and googleapis
  google/rpc/error_details.proto (RetryInfo.retry_delay: "Clients should wait at least this long between retrying the
  same request"; QuotaFailure violations with quota_metric and quota_id) with protobuf's duration.proto (a Duration in
  JSON is a string such as "3s").
- RFC 9110 10.2.3: Retry-After is an HTTP-date or a number of seconds after the response was received.
- Go: pkg.go.dev/time (Duration.String "returns a string representing the duration in the form "72h3m0.5s"", "Leading
  zero units are omitted", a duration under a second uses ms, µs or ns, and "The representation limits the largest
  representable duration to approximately 290 years") and go.dev/src/time/time.go (maxDuration is 1<<63 - 1
  nanoseconds, which String writes as "2562047h47m16.854775807s", 24 characters, into a 32-byte buffer).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
import json
import math
import re


#: The most of an error body that is read; a longer body is not classified by its content (providers/http.py).
MAX_ERROR_BYTES = 64 * 1024

OPENAI_RATE_LIMIT_CODES = frozenset({"rate_limit_exceeded", "slow_down"})
#: OpenAI's billing, spend and usage-limit signals (error.type or error.code), which no retry clears. Any 429 outside
#: OPENAI_RATE_LIMIT_CODES is treated the same way; these are named so that a body which also carries a rate-limit code
#: is still read as what it is.
OPENAI_QUOTA_SIGNALS = frozenset({"insufficient_quota", "credit_balance_exhausted", "organization_spend_limit_exceeded",
                                  "project_spend_limit_exceeded", "api_key_spend_limit_exceeded", "organization_usage_limit_exceeded"})
#: The Anthropic error codes under a 429 rate_limit_error that a wait can clear: none (an ordinary rate limit) or a ramp limit.
ANTHROPIC_RATE_LIMIT_CODES = frozenset({None, "ramp_limit_exceeded"})
#: The Interactions API's string error codes ({"error": {"code": "<snake_case>"}}) for a per-minute or per-second limit.
#: generateContent, which the adapter calls, answers with google.rpc.Status and an integer code; these are read only if a
#: body of the Interactions API's shape arrives.
GOOGLE_RATE_LIMIT_CODES = frozenset({"rate_limit_exceeded", "too_many_requests"})
#: A Gemini QuotaFailure violation whose quota id or metric names a period of a day or longer (for example
#: GenerateRequestsPerDayPerProjectPerModel-FreeTier) is a quota that resets long after any meeting has ended.
GOOGLE_LONG_PERIOD = re.compile(r"per[_-]?(day|week|month|year)", re.IGNORECASE)
GOOGLE_QUOTA_FIELDS = ("quotaId", "quotaMetric", "quota_id", "quota_metric")
#: OpenAI's rate-limit headers, as (remaining, reset) for each of its limits, read for a rate limit that names no
#: Retry-After: the requests limit, the tokens limit and the project-scoped token limit.
OPENAI_LIMIT_HEADERS = (("x-ratelimit-remaining-requests", "x-ratelimit-reset-requests"),
                        ("x-ratelimit-remaining-tokens", "x-ratelimit-reset-tokens"),
                        ("x-ratelimit-remaining-project-tokens", "x-ratelimit-reset-project-tokens"))

_SECONDS = re.compile(r"\d+(?:\.\d+)?")
_PROTOBUF_DURATION = re.compile(r"\d+(?:\.\d{1,9})?s")
_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ns|us|µs|ms|s|m|h)")
_DURATION_UNITS = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 1e-3, "us": 1e-6, "µs": 1e-6, "ns": 1e-9}
#: The longest x-ratelimit-reset-* value that is read, in characters (after surrounding whitespace is stripped); a longer
#: value names no reset. OpenAI's samples are "1s", "6m0s" and "3s", and the longest duration Go writes
#: ("2562047h47m16.854775807s") has 24 characters, so every real value fits, while the work on any other stays small.
MAX_DURATION_CHARS = 64
#: A vendor's refusal of the output schema itself (schema_rejection; gap-vendor-schema-1 and -2, docs/adr/0021). Only an
#: HTTP 400 whose error body says so counts. Sources, read 2026-12-16:
#: - OpenAI: developers.openai.com/api/docs/guides/structured-outputs, "Root objects must not be anyOf and must be an
#:   object": its Go, Java and Ruby examples expect a strict schema the API refuses to fail with status 400 and error code
#:   ``invalid_json_schema``.
#: - Anthropic: platform.claude.com/docs/en/build-with-claude/structured-outputs, "Schema complexity limits": a schema
#:   over the internal grammar limits gets "a 400 error with the message 'Schema is too complex for compilation.'" Its
#:   400 for an unsupported keyword has no documented code or text, so it keeps its class.
#: - Gemini: aistudio.google.com/docs/structured-output, "Simplifying complex schemas": a schema over the state machine's
#:   "limits on total states, branching paths, and nesting depth" is refused with 400 INVALID_ARGUMENT. The message is not
#:   documented; the refusal in the audit's evidence reads "The specified schema produces a constraint that has too many
#:   states for serving", so an INVALID_ARGUMENT counts only when its message names the schema and one of those limits.
OPENAI_SCHEMA_REJECTION_CODES = frozenset({"invalid_json_schema"})
ANTHROPIC_SCHEMA_REJECTION = "schema is too complex for compilation"
GOOGLE_SCHEMA_LIMITS = ("too many states", "nesting depth", "branching", "too complex")
#: The most of a vendor's message kept with a schema rejection, in characters.
MAX_VENDOR_MESSAGE_CHARS = 300


@dataclass(frozen=True)
class ErrorClass:
    """The failure an HTTP error response is: its ProviderFailure code, whether one retry on the same provider may
    succeed, the seconds the vendor asks the caller to wait first (None when it names no wait), and whether the vendor
    declined a retry of a failure that is otherwise retried (``x-should-retry: false``), which moves a moderator role to
    its fallback provider at once (orchestration/policies.py ``plan_recovery``)."""

    code: str
    retryable: bool
    retry_after: float | None = None
    retry_declined: bool = False


def classify(provider: str | None, status: int, headers: Mapping[str, str], body: bytes | None, *, now: float) -> ErrorClass:
    """The class of a vendor's HTTP error response (status 300 or above).

    ``headers`` are the response's headers (any mapping; names are matched case-insensitively), ``body`` at most
    MAX_ERROR_BYTES of its body or None, and ``now`` the current time in seconds since the epoch, against which an HTTP-date
    ``retry-after`` is measured when the response carries no usable ``Date`` header.
    """
    fields = {str(name).lower(): value for name, value in headers.items()}
    error = _error_object(body)
    if status == 429:
        rate_limited = {"openai": _openai_rate_limit, "anthropic": _anthropic_rate_limit, "google": _google_rate_limit}.get(provider)
        if rate_limited is None or not rate_limited(error):
            return ErrorClass("credit_exhausted", False)
        code, retryable = "rate_limit", True
    else:
        code, retryable = _status_class(status)
    if not retryable:
        return ErrorClass(code, False)
    if _text(fields.get("x-should-retry")).strip().lower() == "false":
        return ErrorClass(code, False, None, True)
    return ErrorClass(code, True, _wait(provider, status, fields, error, now))


def schema_rejection(provider: str | None, status: int, body: bytes | None) -> str | None:
    """The vendor's own message when an HTTP error response is its refusal of the output schema, else None.

    Only a 400 counts, and only when the body (at most MAX_ERROR_BYTES, or None) says so in the vendor's documented terms:
    OpenAI's error code ``invalid_json_schema``; an Anthropic ``invalid_request_error`` whose message is the documented
    "Schema is too complex for compilation"; a Gemini ``INVALID_ARGUMENT`` whose message names the schema and a limit of
    its state machine (GOOGLE_SCHEMA_LIMITS). The message comes back as one line of at most MAX_VENDOR_MESSAGE_CHARS
    printable characters, possibly empty. Any other response gives None and keeps its class (``classify``).
    """
    if status != 400:
        return None
    error = _error_object(body)
    if error is None:
        return None
    message = _text(error.get("message"))
    lowered = message.lower()
    if provider == "openai":
        code = error.get("code")
        matched = isinstance(code, str) and code in OPENAI_SCHEMA_REJECTION_CODES
    elif provider == "anthropic":
        matched = error.get("type") == "invalid_request_error" and ANTHROPIC_SCHEMA_REJECTION in lowered
    elif provider == "google":
        matched = error.get("status") == "INVALID_ARGUMENT" and "schema" in lowered and any(limit in lowered for limit in GOOGLE_SCHEMA_LIMITS)
    else:
        matched = False
    return _vendor_message(message) if matched else None


def _vendor_message(message: str) -> str:
    """A vendor's message as one line of at most MAX_VENDOR_MESSAGE_CHARS printable characters: every control character,
    unpaired surrogate or other unprintable character becomes a space, and runs of spaces collapse. Only the first four
    times that many characters are read, so the work stays bounded."""
    text = "".join(character if character.isprintable() else " " for character in message[:4 * MAX_VENDOR_MESSAGE_CHARS])
    return " ".join(text.split())[:MAX_VENDOR_MESSAGE_CHARS]


def _status_class(status: int) -> tuple[str, bool]:
    if status in {401, 403}:
        return "authentication", False
    if status == 402:
        return "credit_exhausted", False
    if status == 404:
        return "model_unavailable", False
    # A request timeout (408) and a conflict (409) are transient, like a server error (IMPROVEMENT_PLAN 4.6; docs/adr/0008).
    if status == 408:
        return "timeout", True
    if status == 409 or status >= 500:
        return "transient", True
    return "provider_rejected_request", False


def _text(value) -> str:
    return value if isinstance(value, str) else ""


def _error_object(body: bytes | None) -> dict | None:
    """The body's top-level ``error`` object, or None when the body is absent, longer than MAX_ERROR_BYTES, not JSON or
    without one."""
    if body is None or len(body) > MAX_ERROR_BYTES:
        return None
    try:
        document = json.loads(body)
    except (ValueError, RecursionError):
        return None
    error = document.get("error") if isinstance(document, dict) else None
    return error if isinstance(error, dict) else None


def _openai_rate_limit(error: dict | None) -> bool:
    if error is None:
        return False
    code, kind = error.get("code"), error.get("type")
    signals = {value for value in (code, kind) if isinstance(value, str)}
    return isinstance(code, str) and code in OPENAI_RATE_LIMIT_CODES and not signals & OPENAI_QUOTA_SIGNALS


def _anthropic_rate_limit(error: dict | None) -> bool:
    if error is None or error.get("type") != "rate_limit_error":
        return False
    details = error.get("details")
    if details is None:
        return True
    if not isinstance(details, dict):
        return False
    code = details.get("error_code")
    return (code is None or isinstance(code, str)) and code in ANTHROPIC_RATE_LIMIT_CODES


def _google_rate_limit(error: dict | None) -> bool:
    if error is None:
        return False
    code = error.get("code")
    if isinstance(code, str):
        return code in GOOGLE_RATE_LIMIT_CODES
    return error.get("status") == "RESOURCE_EXHAUSTED" and not _long_period_quota(error)


def _google_details(error: dict, kind: str) -> list[dict]:
    details = error.get("details")
    if not isinstance(details, list):
        return []
    return [item for item in details if isinstance(item, dict) and item.get("@type") == f"type.googleapis.com/google.rpc.{kind}"]


def _long_period_quota(error: dict) -> bool:
    for failure in _google_details(error, "QuotaFailure"):
        violations = failure.get("violations")
        for violation in violations if isinstance(violations, list) else ():
            if isinstance(violation, dict) and any(GOOGLE_LONG_PERIOD.search(_text(violation.get(name))) for name in GOOGLE_QUOTA_FIELDS):
                return True
    return False


def _wait(provider: str | None, status: int, fields: dict, error: dict | None, now: float) -> float | None:
    """The seconds the vendor asks the caller to wait before retrying, uncapped, or None when it names none."""
    sent = _http_date(_text(fields.get("date")))
    hints = [_retry_after(fields.get("retry-after"), now if sent is None else sent)]
    if provider == "google" and error is not None:
        hints.append(_retry_delay(error))
    hints = [hint for hint in hints if hint is not None]
    if hints:
        return max(hints)
    if provider == "openai" and status == 429:
        return _openai_reset_wait(fields)
    return None


def _openai_reset_wait(fields: dict) -> float | None:
    """The wait an OpenAI rate limit with no Retry-After implies, from its x-ratelimit-* headers, uncapped.

    Each limit's headers describe that limit alone, and "Rate limits can be hit across any of the options depending on
    what occurs first" (developers.openai.com/api/docs/guides/rate-limits). So the wait is the reset of each limit whose
    remaining reads 0, the longest when several do; a limit that was not hit is not waited for. When no limit reads 0 (no
    remaining headers, or a token limit that refused a request larger than what it has left), or a limit that reads 0 has
    no readable reset, the headers do not say when the limit that refused resets, and the wait is the safe default: the
    longest readable reset of any limit, by which every limit whose reset can be read is back to its initial state. None
    when no reset can be read."""
    resets = {reset: _go_duration(fields.get(reset)) for _, reset in OPENAI_LIMIT_HEADERS}
    exhausted = [reset for remaining, reset in OPENAI_LIMIT_HEADERS if _reads_zero(fields.get(remaining))]
    if exhausted and all(resets[reset] is not None for reset in exhausted):
        return max(resets[reset] for reset in exhausted)
    readable = [seconds for seconds in resets.values() if seconds is not None]
    return max(readable) if readable else None


def _reads_zero(value) -> bool:
    """Whether an x-ratelimit-remaining-* value says its limit is exhausted: a non-negative decimal number equal to 0. An
    absent, empty, signed, non-numeric or positive value says no such thing."""
    value = _text(value).strip()
    return bool(_SECONDS.fullmatch(value)) and float(value) == 0


def _retry_after(value, reference: float) -> float | None:
    """A ``retry-after`` value in seconds: a non-negative decimal number, or an HTTP date measured from ``reference``
    (zero once it has passed). None when it is absent or neither."""
    value = _text(value).strip()
    if _SECONDS.fullmatch(value):
        seconds = float(value)
        return seconds if math.isfinite(seconds) else None
    moment = _http_date(value)
    return None if moment is None else max(0.0, moment - reference)


def _http_date(value: str) -> float | None:
    """An HTTP date as seconds since the epoch (a date without a zone is GMT, as HTTP dates are), or None."""
    if not value or not any(character.isalpha() for character in value):
        return None
    try:
        moment = parsedate_to_datetime(value)
        return (moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)).timestamp()
    except (TypeError, ValueError, IndexError, OverflowError, AttributeError):
        return None


def _retry_delay(error: dict) -> float | None:
    """The longest RetryInfo.retryDelay in a Google error's details, in seconds, or None."""
    delays = [float(value[:-1]) for value in (info.get("retryDelay") for info in _google_details(error, "RetryInfo"))
              if isinstance(value, str) and _PROTOBUF_DURATION.fullmatch(value)]
    delays = [delay for delay in delays if math.isfinite(delay)]
    return max(delays) if delays else None


def _go_duration(value) -> float | None:
    """A duration such as "1s", "6m0s", "20ms" or "1h2m3.5s" (OpenAI's x-ratelimit-reset-* format), in seconds, or None.

    A value longer than MAX_DURATION_CHARS is not read, and each part is matched where the previous one ended, never
    searched for further on: a search restarts at every position of a value with no unit, which costs time that grows
    with the square of its length (docs/adr/0019)."""
    value = _text(value).strip()
    if not value or len(value) > MAX_DURATION_CHARS:
        return None
    total, position = 0.0, 0
    while position < len(value):
        part = _DURATION_PART.match(value, position)
        if part is None:
            return None
        total += float(part.group(1)) * _DURATION_UNITS[part.group(2)]
        position = part.end()
    return total if math.isfinite(total) else None
