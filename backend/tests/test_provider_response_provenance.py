"""Offline wire witnesses for separately requested and reported provenance."""

from dataclasses import replace
from decimal import Decimal
import json
from types import SimpleNamespace

import httpx
import pytest
from hypothesis import given, settings, strategies as st

from backend.tests.test_providers import configuration, output, packet, response_for
from round_robin.providers import base as provider_base
from round_robin.providers.base import ProviderFailure
from round_robin.providers.http import HTTPProvider


MODELS = {"openai": "gpt-5-mini", "anthropic": "claude-opus-4-6", "google": "gemini-2.5-flash-lite"}


def receipt(provider, *, model, reasoning):
    raw = response_for(provider)
    raw["responseId" if provider == "google" else "id"] = "response-owned-16"
    if model is not None:
        raw["modelVersion" if provider == "google" else "model"] = model
    if provider == "google":
        raw["usageMetadata"].update(candidatesTokenCount=50 - (reasoning or 0))
        if reasoning is not None:
            raw["usageMetadata"]["thoughtsTokenCount"] = reasoning
    elif reasoning is not None:
        raw["usage"]["output_tokens_details"] = {
            "thinking_tokens" if provider == "anthropic" else "reasoning_tokens": reasoning,
        }
    return raw


def frames(events):
    return b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)


def wire_events(provider, raw):
    if provider == "openai":
        return [{"type": "response.completed", "response": raw}]
    if provider == "google":
        return [raw]
    message = {key: value for key, value in raw.items() if key in {"id", "model"}}
    message.update(content=[], usage={"input_tokens": 100, "output_tokens": 1})
    return [
        {"type": "message_start", "message": message},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "text_delta", "text": raw["content"][0]["text"]}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": raw["stop_reason"]}, "usage": raw["usage"]},
        {"type": "message_stop"},
    ]


def adapter_result(provider, raw, *, stream, headers=None, events=None):
    config = configuration(provider)
    config["models"][provider] = MODELS[provider]
    config["pricing"][provider]["billable_output_bound_tokens"] = 16384
    calls = []

    def send(request):
        calls.append(request)
        if stream:
            return httpx.Response(200, headers={"content-type": "text/event-stream", **(headers or {})},
                                  content=frames(events if events is not None else wire_events(provider, raw)))
        return httpx.Response(200, headers=headers or {}, json=raw)

    request = packet()
    if stream:
        request = replace(request, stage="synthesis", stream=True, reasoning_effort="medium", timeout_seconds=150)
    adapter = HTTPProvider(provider, config, transport=httpx.MockTransport(send), api_key="synthetic-metadata-only")
    return adapter.generate(request), calls


@pytest.mark.parametrize("provider", MODELS)
@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
@pytest.mark.parametrize("reported", ["alias", "snapshot", "missing"])
@pytest.mark.parametrize("reasoning", [None, 0, 17], ids=["missing-reasoning", "zero-reasoning", "reported-reasoning"])
def test_wire_result_separates_requested_reported_model_and_reported_reasoning(provider, stream, reported, reasoning):
    model = MODELS[provider] if reported == "alias" else f"{provider}-served-20261201" if reported == "snapshot" else None
    result, calls = adapter_result(provider, receipt(provider, model=model, reasoning=reasoning), stream=stream)
    assert getattr(result, "requested_model", None) == MODELS[provider]
    assert getattr(result, "reported_model", None) == model
    assert result.actual_model == model
    assert getattr(result, "reasoning_tokens", None) == reasoning
    assert result.cost_usd == Decimal("0.0007") and result.output.model_dump(mode="json") == output()
    assert len(calls) == 1


@pytest.mark.parametrize("provider", MODELS)
@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
@pytest.mark.parametrize("header", [None, "x-request-id", "request-id"])
def test_request_receipt_compatibility_retains_separate_response_identity_and_source(provider, stream, header):
    result, calls = adapter_result(provider, receipt(provider, model="served-version", reasoning=0), stream=stream,
                                   headers={header: "http-request-owned-16"} if header else {})
    source = header or ("response.responseId" if provider == "google" else "response.id")
    assert result.provider_request_id == ("http-request-owned-16" if header else "response-owned-16")
    assert getattr(result, "provider_response_id", None) == "response-owned-16"
    assert getattr(result, "provider_request_id_source", None) == source
    assert provider_base.receipt_provenance(result) == {
        "requested_model": MODELS[provider], "reported_model": "served-version", "reasoning_tokens": 0,
        "provider_request_id": result.provider_request_id, "provider_response_id": "response-owned-16",
        "provider_request_id_source": source,
    }
    assert len(calls) == 1


@pytest.mark.parametrize("provider", MODELS)
@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
def test_observed_provenance_survives_unusable_structured_content(provider, stream):
    raw = receipt(provider, model="served-invalid-content", reasoning=11)
    if provider == "openai":
        raw["output"][0]["content"][0]["text"] = "not structured JSON"
    elif provider == "anthropic":
        raw["content"][0]["text"] = "not structured JSON"
    else:
        raw["candidates"][0]["content"]["parts"][0]["text"] = "not structured JSON"
    with pytest.raises(ProviderFailure, match="schema_invalid") as error:
        adapter_result(provider, raw, stream=stream, headers={"x-request-id": "http-failed-16"})
    assert provider_base.receipt_provenance(error.value) == {
        "requested_model": MODELS[provider], "reported_model": "served-invalid-content", "reasoning_tokens": 11,
        "provider_request_id": "http-failed-16", "provider_response_id": "response-owned-16",
        "provider_request_id_source": "x-request-id",
    }
    assert error.value.cost_usd == Decimal("0.0007")


@pytest.mark.parametrize("provider", MODELS)
def test_rejection_before_response_keeps_requested_model_without_claiming_reported(provider):
    config = configuration(provider)
    adapter = HTTPProvider(provider, config, api_key="synthetic", transport=httpx.MockTransport(
        lambda request: httpx.Response(401, headers={"request-id": "rejection-http-id"}, json={"error": {"type": "authentication_error"}})))
    with pytest.raises(ProviderFailure) as error:
        adapter.generate(packet())
    saved = provider_base.receipt_provenance(error.value)
    assert saved["requested_model"] == "operator-configured-model"
    assert saved["reported_model"] is None and saved["reasoning_tokens"] is None
    assert saved["provider_response_id"] is None
    assert saved["provider_request_id"] == "rejection-http-id" and saved["provider_request_id_source"] == "request-id"


@pytest.mark.parametrize("models", [["version-a", "version-b"], ["version-a", "version-a"]])
def test_gemini_stream_model_conflict_is_unknown_without_losing_content_or_receipt(models):
    raw = receipt("google", model=models[1], reasoning=12)
    text = raw["candidates"][0]["content"]["parts"][0]["text"]
    raw["candidates"][0]["content"]["parts"][0]["text"] = text[50:]
    first = {"modelVersion": models[0], "responseId": "response-owned-16",
             "candidates": [{"content": {"parts": [{"text": text[:50]}]}}]}
    result, calls = adapter_result("google", raw, stream=True, events=[first, raw])
    assert getattr(result, "reported_model", "missing") == (models[0] if len(set(models)) == 1 else None)
    assert result.actual_model == result.reported_model
    assert result.cost_usd == Decimal("0.0007") and result.output.model_dump(mode="json") == output()
    assert result.reasoning_tokens == 12 and result.provider_response_id == "response-owned-16"
    assert len(calls) == 1


@pytest.mark.parametrize("bad", ["", "x\x00y", "x\ud800y", "x" * 257, {"model": "untrusted"}])
def test_provenance_helper_bounds_text_without_claiming_legacy_actual_model(bad):
    legacy = SimpleNamespace(actual_model="configured-alias", provider_request_id="legacy-receipt")
    assert provider_base.receipt_provenance(legacy) == {}
    assert provider_base.receipt_provenance(legacy, requested_model="requested-model") == {
        "requested_model": "requested-model", "reported_model": None, "reasoning_tokens": None,
        "provider_request_id": "legacy-receipt", "provider_response_id": None, "provider_request_id_source": None,
    }
    unsafe = SimpleNamespace(requested_model="requested-model", reported_model=bad, reasoning_tokens=True,
                             provider_request_id=bad, provider_response_id=bad, provider_request_id_source=bad)
    assert provider_base.receipt_provenance(unsafe) == {
        "requested_model": "requested-model", "reported_model": None, "reasoning_tokens": None,
        "provider_request_id": None, "provider_response_id": None, "provider_request_id_source": None,
    }


def test_new_result_fields_preserve_existing_nine_positional_arguments():
    result = provider_base.ProviderResult(None, None, {}, False, "openai", "legacy-model", "receipt", "text", ())
    assert result.actual_model == "legacy-model" and result.provider_request_id == "receipt"
    assert provider_base.receipt_provenance(result) == {}


@settings(max_examples=40, deadline=None)
@given(provider=st.sampled_from(tuple(MODELS)), stream=st.booleans(),
       model=st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._:/-", min_size=1, max_size=256),
       reasoning=st.one_of(st.none(), st.integers(min_value=0, max_value=50)))
def test_arbitrary_reported_names_and_optional_reasoning_keep_request_and_content(provider, stream, model, reasoning):
    result, calls = adapter_result(provider, receipt(provider, model=model, reasoning=reasoning), stream=stream)
    assert getattr(result, "requested_model", None) == MODELS[provider]
    assert getattr(result, "reported_model", None) == model and result.actual_model == model
    assert getattr(result, "reasoning_tokens", None) == reasoning
    assert result.output.model_dump(mode="json") == output() and result.cost_usd == Decimal("0.0007")
    assert len(calls) == 1


@pytest.mark.parametrize("provider", ["anthropic", "google"])
def test_stream_reasoning_metadata_survives_untrusted_other_usage_fields(provider):
    raw = receipt(provider, model="served-version", reasoning=11)
    usage = raw["usageMetadata" if provider == "google" else "usage"]
    usage["promptTokenCount" if provider == "google" else "input_tokens"] = "malformed"
    result, calls = adapter_result(provider, raw, stream=True)
    assert result.reasoning_tokens == 11
    assert result.cost_usd is None and result.usage == {}
    assert result.output.model_dump(mode="json") == output() and result.reported_model == "served-version"
    assert len(calls) == 1
