"""Actual loopback TLS evidence for model-provider absolute deadlines."""

import json
import os
import ssl
import time

import httpx
import pytest

from backend.tests.test_fetcher_transport import pin_fixture_connection, tls_files, tls_server
from backend.tests.test_providers import configuration, packet
from round_robin.providers.base import ProviderFailure
from round_robin.providers.http import HTTPProvider
from round_robin.providers.transport import DeadlineHTTPTransport


pytestmark = pytest.mark.skipif(os.environ.get("ROUND_ROBIN_TEST_ALLOW_LOOPBACK") != "1", reason="Actual provider TLS checks require the explicit loopback-only profile")


def fixture_transport(monkeypatch, port, certificate_path):
    destinations = pin_fixture_connection(monkeypatch, port, certificate_path)
    def addresses(host, requested_port, deadline):
        assert host == "example.com" and requested_port == 443
        return ["127.0.0.1"]
    monkeypatch.setattr("round_robin.providers.transport._addresses", addresses)
    context = ssl.create_default_context()
    return destinations, context


def test_provider_transport_actual_tls_preserves_identity_and_complete_body(monkeypatch, tls_files):
    with tls_server(tls_files) as (port, observed, expected):
        destinations, context = fixture_transport(monkeypatch, port, tls_files[0])
        with httpx.Client(transport=DeadlineHTTPTransport(time.monotonic() + 2, ssl_context=context), trust_env=False) as client:
            response = client.get("https://example.com/facts", headers={"Accept-Encoding": "identity"})
    assert response.status_code == 200 and response.content == expected
    assert observed["sni"] == ["example.com"] and observed["host"] == ["example.com"]
    assert destinations == [("127.0.0.1", 443)]


@pytest.mark.parametrize("mode", ["slow_headers", "slow_body"])
def test_model_call_total_deadline_survives_actual_tls_drip(monkeypatch, tls_files, mode):
    from dataclasses import replace
    with tls_server(tls_files, mode=mode) as (port, observed, _):
        destinations, context = fixture_transport(monkeypatch, port, tls_files[0])
        monkeypatch.setattr("round_robin.providers.http.DeadlineHTTPTransport", lambda deadline: DeadlineHTTPTransport(deadline, ssl_context=context))
        adapter = HTTPProvider("openai", configuration("openai"), api_key="synthetic")
        original_payload = adapter._payload
        def local_payload(request):
            _, headers, payload = original_payload(request)
            return "https://example.com/facts", headers, payload
        monkeypatch.setattr(adapter, "_payload", local_payload)
        began = time.monotonic()
        with pytest.raises(ProviderFailure) as error:
            adapter.generate(replace(packet(), timeout_seconds=.25))
        elapsed = time.monotonic() - began
    assert error.value.code == "timeout" and error.value.may_have_sent
    assert .15 <= elapsed < .9, f"A 250 ms total deadline took {elapsed:.3f} seconds"
    assert destinations == [("127.0.0.1", 443)] and observed["connections"] == 1


def test_a_rate_limit_whose_reset_headers_fill_a_header_block_returns_within_its_total_deadline(monkeypatch, tls_files):
    """The classifier reads an error response after it has arrived, where the transport's total deadline no longer applies
    (providers/error_classifier.py; real-llm-robustness-10). Three x-ratelimit-reset-* headers of 30,000 digits each, about
    90 KB and inside httpcore's 100 KiB header limit, must not hold a call with a 2 s total deadline past it."""
    from dataclasses import replace
    body = json.dumps({"error": {"message": "Rate limit reached for requests.", "type": "requests", "param": None, "code": "rate_limit_exceeded"}}).encode()
    resets = b"".join(f"{name}: {'1' * 30_000}\r\n".encode() for name in ("x-ratelimit-reset-requests", "x-ratelimit-reset-tokens", "x-ratelimit-reset-project-tokens"))
    response = (b"HTTP/1.1 429 Too Many Requests\r\nContent-Type: application/json\r\n" + resets
                + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
    assert 90_000 < len(response) - len(body) < 100 * 1024
    with tls_server(tls_files, response=response) as (port, observed, _):
        destinations, context = fixture_transport(monkeypatch, port, tls_files[0])
        monkeypatch.setattr("round_robin.providers.http.DeadlineHTTPTransport", lambda deadline: DeadlineHTTPTransport(deadline, ssl_context=context))
        adapter = HTTPProvider("openai", configuration("openai"), api_key="synthetic")
        original_payload = adapter._payload
        def local_payload(request):
            _, headers, payload = original_payload(request)
            return "https://example.com/facts", headers, payload
        monkeypatch.setattr(adapter, "_payload", local_payload)
        began = time.monotonic()
        with pytest.raises(ProviderFailure) as error:
            adapter.generate(replace(packet(), timeout_seconds=2))
        elapsed = time.monotonic() - began
    assert (error.value.code, error.value.retryable, error.value.retry_after) == ("rate_limit", True, None)
    assert elapsed < 2, f"A call with a 2 s total deadline returned after {elapsed:.1f} seconds"
    assert destinations == [("127.0.0.1", 443)] and observed["connections"] == 1
