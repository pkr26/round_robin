"""Three-case offline postterminal provenance regression proposal."""
from dataclasses import replace

import json

import httpx

import pytest

from backend.tests.test_providers import configuration, output, packet, response_for

from round_robin.providers.base import ProviderFailure

from round_robin.providers.http import HTTPProvider

MODELS = {"openai": "gpt-5-mini", "anthropic": "claude-opus-4-6", "google": "gemini-2.5-flash-lite"}

def envelope(provider):
    body = response_for(provider)
    body["modelVersion" if provider == "google" else "model"] = "composed-served-version"
    body["responseId" if provider == "google" else "id"] = "composed-response"
    if provider == "google":
        body["usageMetadata"].update(candidatesTokenCount=43, thoughtsTokenCount=7)
    else:
        body["usage"]["output_tokens_details"] = {"thinking_tokens" if provider == "anthropic" else "reasoning_tokens": 7}
    return body

def invoke(provider, body, *, pool_error=False, body_error=False, encoding=None, request=None, raw_bytes=None):
    events = []
    class Body(httpx.SyncByteStream):
        def __iter__(self):
            data = raw_bytes if raw_bytes is not None else json.dumps(body).encode()
            for start in range(0, len(data), 13):
                yield data[start:start + 13]
        def close(self):
            events.append("body-close")
            if body_error:
                raise httpx.CloseError("synthetic-body-cleanup")
    class Transport(httpx.BaseTransport):
        def handle_request(self, wire):
            events.append("send")
            headers = {"x-request-id": "composed-header"}
            if encoding:
                headers["content-encoding"] = encoding
            return httpx.Response(200, headers=headers, stream=Body(), request=wire)
        def close(self):
            events.append("pool-close")
            if pool_error:
                raise httpx.ReadError("synthetic-pool-cleanup")
    cfg = configuration(provider)
    cfg["models"][provider] = MODELS[provider]
    cfg["pricing"][provider]["billable_output_bound_tokens"] = 16384
    adapter = HTTPProvider(provider, cfg, api_key="synthetic-offline-composition", transport=Transport())
    try:
        result = adapter.generate(request or packet())
    except ProviderFailure as failure:
        return failure, events
    return result, events

@pytest.mark.parametrize("trailer", ["foreign", "same-conflict", "same-invalid"])
def test_google_completed_content_then_conflicting_trailer_then_framing_loss(trailer):
    body = envelope("google")
    secondary = {"responseId": "foreign-response" if trailer == "foreign" else "composed-response",
                 "modelVersion": None if trailer == "same-invalid" else "other-version"}
    data = b"".join(b"data: " + json.dumps(row).encode() + b"\r\n\r\n" for row in (body, secondary))
    data += b"data: {broken\r\n\r\n"
    request = replace(packet(), stage="synthesis", stream=True, reasoning_effort="medium", timeout_seconds=150)
    result, events = invoke("google", body, request=request, raw_bytes=data)
    assert result.output.model_dump(mode="json") == output()
    assert result.requested_model == MODELS["google"]
    assert result.reported_model == result.actual_model == ("composed-served-version" if trailer == "foreign" else None)
    assert result.reasoning_tokens == 7 and result.provider_response_id == "composed-response"
    assert result.provider_request_id == "composed-header" and result.cost_usd is None and result.usage == {}
    assert events.count("send") == 1
