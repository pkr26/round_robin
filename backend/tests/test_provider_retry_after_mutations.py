"""Provider rate-limit waits and HTTP failures use explicit policy (real-llm-robustness-10; docs/adr/0019)."""

import httpx
import pytest
from round_robin.providers.base import ProviderFailure
from round_robin.providers.http import HTTPProvider

OPENAI_RATE_LIMIT = {"error": {"message": "Rate limit reached for requests.", "type": "requests", "param": None, "code": "rate_limit_exceeded"}}


@pytest.mark.parametrize(
    ("header", "expected"),
    [(None, None), ("not-a-number", None), ("-0.01", None), ("0", 0), ("0.5", 0.5),
     ("7", 7), ("600", 600), ("600.5", 600.5), ("601", 601), ("3600", 3600), ("inf", None), ("nan", None)],
)
def test_text_provider_rate_limit_retry_after_is_kept_whole_or_absent(header, expected):
    # The vendor's wait is never clipped to a default: recovery decides whether it fits (orchestration/policies.py). A
    # value that is neither seconds nor a date names no wait, and recovery then waits its own 2.5 s.
    response = httpx.Response(429, headers={} if header is None else {"retry-after": header}, json=OPENAI_RATE_LIMIT)
    adapter = object.__new__(HTTPProvider)
    adapter.provider = "openai"
    with pytest.raises(ProviderFailure) as error:
        adapter._http_failure(response)
    assert error.value.code == "rate_limit" and error.value.retryable is True
    assert error.value.retry_after == expected


def test_a_text_provider_429_that_names_no_rate_limit_is_an_exhausted_quota():
    adapter = object.__new__(HTTPProvider)
    adapter.provider = "openai"
    with pytest.raises(ProviderFailure) as error:
        adapter._http_failure(httpx.Response(429, headers={"retry-after": "7"}, content=b"synthetic-private-response"))
    assert (error.value.code, error.value.retryable, error.value.retry_after) == ("credit_exhausted", False, None)


@pytest.mark.parametrize(
    ("status", "code", "retryable"),
    [(400, "provider_rejected_request", False), (401, "authentication", False),
     (402, "credit_exhausted", False), (403, "authentication", False),
     (404, "model_unavailable", False), (408, "timeout", True), (409, "transient", True),
     (500, "transient", True), (503, "transient", True)],
)
def test_text_provider_http_failure_categories_do_not_disclose_response(status, code, retryable):
    response = httpx.Response(status, content=b"synthetic-private-response")
    adapter = object.__new__(HTTPProvider)
    with pytest.raises(ProviderFailure) as error:
        adapter._http_failure(response)
    assert (error.value.code, error.value.retryable) == (code, retryable)
    assert "synthetic-private-response" not in str(error.value)
