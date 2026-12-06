"""Independent offline wire boundaries for receipt provenance (Round3 tester)."""
from dataclasses import replace
from decimal import Decimal
import json

import httpx
import pytest

from backend.tests.test_providers import configuration, output, packet, response_for
from round_robin.providers.base import ProviderFailure
from round_robin.providers.http import HTTPProvider

PROVIDERS = ("openai", "anthropic", "google")
REQUESTED = {"openai": "gpt-5-mini", "anthropic": "claude-opus-4-6", "google": "gemini-2.5-flash-lite"}


def observed_body(provider, *, model="edge-served-v3", response_id="edge-response-v3", count=0):
    body = response_for(provider)
    body["modelVersion" if provider == "google" else "model"] = model
    body["responseId" if provider == "google" else "id"] = response_id
    if provider == "google":
        body["usageMetadata"].update(candidatesTokenCount=50, thoughtsTokenCount=count)
    else:
        body["usage"]["output_tokens_details"] = {"thinking_tokens" if provider == "anthropic" else "reasoning_tokens": count}
    return body


def sse_bytes(events):
    return b"".join(b"data: " + json.dumps(event).encode("utf-8") + b"\r\n\r\n" for event in events)


def wire_sequence(provider, body):
    if provider == "openai":
        return [{"type": "response.completed", "response": body}]
    if provider == "google":
        return [body]
    return [
        {"type": "message_start", "message": {"id": body["id"], "model": body["model"], "usage": {"input_tokens": 100, "output_tokens": 0}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": body["content"][0]["text"]}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": body["usage"]},
        {"type": "message_stop"},
    ]


class SegmentedBody(httpx.SyncByteStream):
    def __init__(self, data, stride, failure=False):
        self.data, self.stride, self.failure = data, stride, failure
    def __iter__(self):
        for offset in range(0, len(self.data), self.stride):
            yield self.data[offset:offset + self.stride]
        if self.failure:
            raise httpx.ReadError("synthetic interrupted body")


def execute(provider, body=None, *, stream=False, data=None, stride=17, failure=False, headers=None):
    sent = []
    config = configuration(provider)
    config["models"][provider] = REQUESTED[provider]
    config["pricing"][provider]["billable_output_bound_tokens"] = 16384
    def send(request):
        sent.append(request)
        if data is None:
            return httpx.Response(200, json=body, headers=headers or {})
        return httpx.Response(200, stream=SegmentedBody(data, stride, failure), headers=headers or {})
    request = packet()
    if stream:
        request = replace(request, stage="synthesis", stream=True, reasoning_effort="medium", timeout_seconds=150)
    adapter = HTTPProvider(provider, config, api_key="synthetic-round3-offline", transport=httpx.MockTransport(send))
    try:
        return adapter.generate(request), sent
    except ProviderFailure as error:
        error.test_sent_count = len(sent)
        raise


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("count", [0, 2 ** 63 - 1, 2 ** 63, -1, True], ids=["zero", "max-int64", "overflow", "negative", "boolean"])
def test_reasoning_count_integer_boundary_does_not_change_accepted_content(provider, count):
    result, sent = execute(provider, observed_body(provider, count=count))
    expected = count if type(count) is int and 0 <= count <= 2 ** 63 - 1 else None
    assert result.reasoning_tokens == expected
    assert result.requested_model == REQUESTED[provider]
    assert result.reported_model == result.actual_model == "edge-served-v3"
    assert result.output.model_dump(mode="json") == output() and len(sent) == 1
    # Counter observations are independent of conservative cost acceptance.
    assert result.cost_usd == Decimal("0.0007")


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("stride", [1, 17])
def test_identifier_maximum_bytes_survive_split_crlf_sse(provider, stride):
    model, response_id, request_id = "M" * 256, "R" * 256, "H" * 256
    body = observed_body(provider, model=model, response_id=response_id)
    result, sent = execute(provider, stream=True, data=sse_bytes(wire_sequence(provider, body)), stride=stride,
                           headers={"x-request-id": request_id, "request-id": "secondary-header"})
    assert len(sent) == 1 and result.output.model_dump(mode="json") == output()
    assert result.reported_model == result.actual_model == model
    assert result.provider_response_id == response_id
    assert result.provider_request_id == request_id and result.provider_request_id_source == "x-request-id"
    assert result.requested_model == REQUESTED[provider] and result.reasoning_tokens == 0
    assert result.cost_usd == Decimal("0.0007")


@pytest.mark.parametrize("provider", PROVIDERS)
def test_read_error_after_model_prefix_does_not_create_unparsed_body_identity(provider):
    prefix = b'{"model":"partial-model","modelVersion":"partial-model","id":"partial-id","responseId":"partial-id",'
    with pytest.raises(ProviderFailure) as captured:
        execute(provider, data=prefix, stride=7, failure=True, headers={"request-id": "known-http-request"})
    error = captured.value
    assert error.code == "transport_failure" and error.retryable and error.may_have_sent
    assert error.test_sent_count == 1 and error.cost_usd is None
    assert error.requested_model == REQUESTED[provider]
    assert error.reported_model is None and error.reasoning_tokens is None and error.provider_response_id is None
    assert error.provider_request_id == "known-http-request" and error.provider_request_id_source == "request-id"


@pytest.mark.parametrize("conflict", [False, True])
def test_google_malformed_trailer_cannot_repair_prior_model_conflict(conflict):
    body = observed_body("google")
    prefix = [{"responseId": "edge-response-v3", "modelVersion": "earlier-other-version"}] if conflict else []
    data = sse_bytes(prefix + [body]) + b"data: {broken-json}\r\n\r\n"
    result, sent = execute("google", stream=True, data=data, stride=11)
    assert len(sent) == 1 and result.output.model_dump(mode="json") == output()
    assert result.reported_model == result.actual_model == (None if conflict else "edge-served-v3")
    assert result.requested_model == REQUESTED["google"]
    assert result.provider_response_id == "edge-response-v3" and result.reasoning_tokens == 0
    assert result.cost_usd is None and result.usage == {}
