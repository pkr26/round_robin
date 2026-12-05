"""Offline witnesses for the text providers' reasoning and SSE contracts."""

import json
from decimal import Decimal

import httpx
import pytest
from hypothesis import given, settings, strategies as st

from round_robin.fixtures import sample_brief
from round_robin.providers.base import ProviderFailure, ProviderOutput, ProviderRequest
from round_robin.providers.http import HTTPProvider
from round_robin.providers.inference import INFERENCE_POLICY


MODELS = {"openai": "gpt-6.2-sol", "anthropic": "claude-opus-5-5", "google": "gemini-4-carbon"}
CAP = 16_384


def _request():
    return ProviderRequest(
        "run_test", "step_test", "synthesis", "synthesis",
        sample_brief().model_dump(mode="json"), [], [], frozenset(),
        CAP, 150, reasoning_effort="medium", stream=True,
    )


def _output():
    return ProviderOutput(
        summary="Le coût de l’option A remains within the stated budget.",
        recommendation_option_id="option_a", reference_ids=[], questions=[],
        assumptions=[], constraints=[], audit_passed=None, critical_defects=[], dissent=[],
    )


class _FragmentedSSE(httpx.SyncByteStream):
    def __init__(self, events):
        self.events = events

    def __iter__(self):
        for event in self.events:
            name = f"event: {event['type']}\r\n" if "type" in event else ""
            data = json.dumps(event, ensure_ascii=False)
            frame = f"{name}data: {data}\r\n\r\n".encode()
            for start in range(0, len(frame), 11):
                yield frame[start:start + 11]


def _adapter(provider, events, calls, *, model=None):
    def send(request):
        calls.append(request)
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=_FragmentedSSE(events),
        )

    return HTTPProvider(
        provider,
        {
            "mode": "live", "funded": True, "inference_policy": INFERENCE_POLICY,
            "models": {provider: model or MODELS[provider]}, "anthropic_api_version": "2026-10-21",
            "capabilities": {provider: {"structured_text": True}},
            "pricing": {provider: {
                "version": "offline-test-prices", "input_usd_per_million": "2",
                "output_usd_per_million": "10", "billable_output_bound_tokens": 32_768,
                "reasoning_exposure_bounded": True,
            }},
        },
        transport=httpx.MockTransport(send), api_key="offline-test-key",
    )


def _usage(provider, output_tokens, hidden):
    if provider == "google":
        return {
            "promptTokenCount": 100, "candidatesTokenCount": output_tokens - hidden,
            "thoughtsTokenCount": hidden, "totalTokenCount": 100 + output_tokens,
        }
    detail = "reasoning_tokens" if provider == "openai" else "thinking_tokens"
    return {"input_tokens": 100, "output_tokens": output_tokens, "output_tokens_details": {detail: hidden}}


def _openai_event(status, usage, *, text=None, reason=None):
    output = [{"type": "reasoning", "summary": []}]
    if text is not None:
        output.append({"type": "message", "content": [{"type": "output_text", "text": text}]})
    return {
        "type": f"response.{status}",
        "response": {
            "id": "offline_response", "status": status, "output": output, "usage": usage,
            "incomplete_details": {"reason": reason} if reason else None,
        },
    }


def _anthropic_start():
    return {
        "type": "message_start",
        "message": {"id": "offline_response", "content": [], "stop_reason": None,
                    "usage": {"input_tokens": 100, "output_tokens": 1}},
    }


def _anthropic_delta(reason, output_tokens, hidden):
    return {
        "type": "message_delta", "delta": {"stop_reason": reason, "stop_sequence": None},
        "usage": {"output_tokens": output_tokens, "output_tokens_details": {"thinking_tokens": hidden}},
    }


def _success_events(provider, text):
    usage = _usage(provider, 50, 25)
    first, second = text[:47], text[47:]
    if provider == "openai":
        return [
            {"type": "response.output_text.delta", "delta": first},
            {"type": "response.output_text.delta", "delta": second},
            _openai_event("completed", usage, text=text),
        ]
    if provider == "anthropic":
        return [
            _anthropic_start(),
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": first}},
            {"type": "ping"},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": second}},
            {"type": "content_block_stop", "index": 0},
            _anthropic_delta(None, 31, 20),
            _anthropic_delta("end_turn", 50, 25),
            {"type": "message_stop"},
        ]
    return [
        {"responseId": "offline_response", "candidates": [{"index": 0, "content": {"parts": [
            {"text": "Hidden thought summary", "thought": True}, {"text": first},
        ]}}]},
        {"candidates": [{"index": 0, "finishReason": "STOP", "content": {"parts": [{"text": second}]}}],
         "usageMetadata": _usage("google", 31, 20)},
        {"usageMetadata": _usage("google", 42, 22)},
        {"usageMetadata": usage},
    ]


@pytest.mark.parametrize(
    ("provider", "model", "thinking"),
    [
        ("openai", MODELS["openai"], {"effort": "medium"}),
        ("anthropic", MODELS["anthropic"], None),
        ("anthropic", "claude-opus-4-6", {"type": "adaptive", "display": "omitted"}),
        ("google", MODELS["google"], {"thinkingLevel": "MEDIUM"}),
        ("google", "gemini-2.5-flash-lite", {"thinkingBudget": 4096}),
    ],
)
def test_streamed_structured_output_preserves_vendor_controls_and_settles_final_usage(provider, model, thinking):
    output = _output()
    text = output.model_dump_json()
    calls = []
    result = _adapter(provider, _success_events(provider, text), calls, model=model).generate(_request())
    assert result.output == output and result.raw_text == text
    assert result.cost_usd == Decimal("0.0007")
    assert result.usage == _usage(provider, 50, 25)
    assert result.provider_request_id == "offline_response"
    (call,) = calls
    body = json.loads(call.content)
    if provider == "openai":
        assert body["model"] == model and body["stream"] is True and body["store"] is False
        assert body["reasoning"] == thinking and body["max_output_tokens"] == CAP
        assert body["text"]["format"]["strict"] is True
    elif provider == "anthropic":
        assert body["model"] == model and body["stream"] is True
        assert body.get("thinking") == thinking and body["max_tokens"] == CAP
        assert body["output_config"]["effort"] == "medium"
        assert body["output_config"]["format"]["type"] == "json_schema"
    else:
        assert call.url.path.endswith(f"/{model}:streamGenerateContent")
        assert call.url.params["alt"] == "sse"
        generation = body["generationConfig"]
        assert generation["thinkingConfig"] == thinking and generation["maxOutputTokens"] == CAP
        assert generation["responseMimeType"] == "application/json" and generation["responseJsonSchema"]


@pytest.mark.parametrize(
    ("provider", "reason", "token_limit"),
    [
        ("openai", "max_output_tokens", True),
        ("openai", "content_filter", False),
        ("anthropic", "max_tokens", True),
        ("anthropic", "model_context_window_exceeded", False),
        ("google", "MAX_TOKENS", True),
        ("google", "SAFETY", False),
    ],
)
def test_only_explicit_output_cap_stops_are_token_limits(provider, reason, token_limit):
    usage = _usage(provider, CAP, CAP)
    if provider == "openai":
        events = [_openai_event("incomplete", usage, reason=reason)]
    elif provider == "anthropic":
        events = [_anthropic_start(), _anthropic_delta(reason, CAP, CAP), {"type": "message_stop"}]
    else:
        events = [
            {"responseId": "offline_response", "candidates": [{"index": 0, "finishReason": reason}]},
            {"usageMetadata": usage},
        ]
    calls = []
    with pytest.raises(ProviderFailure) as error:
        _adapter(provider, events, calls).generate(_request())
    failure = error.value
    assert failure.token_limit is token_limit
    assert failure.cost_usd == Decimal("0.16404")
    expected_usage = {"output_tokens": CAP} if token_limit else {}
    if token_limit and provider in {"openai", "google"}:
        expected_usage["reasoning_tokens"] = CAP
    assert failure.usage == expected_usage
    assert failure.provider_request_id == "offline_response"
    assert len(calls) == 1


@pytest.mark.parametrize("provider", MODELS)
def test_streamed_json_without_terminal_completion_is_rejected(provider):
    text = _output().model_dump_json()
    events = _success_events(provider, text)
    if provider == "google":
        events[1]["candidates"][0].pop("finishReason")
    else:
        events.pop()
    with pytest.raises(ProviderFailure) as error:
        _adapter(provider, events, []).generate(_request())
    assert error.value.token_limit is False


@pytest.mark.parametrize("receipt", [
    "complete", "omitted_zero_thoughts", "missing_thoughts", "missing_candidates",
    "missing_prompt", "missing_total", "inconsistent_total", "regressing_thoughts", "empty_trailer",
])
@settings(max_examples=20, deadline=None)
@given(inputs=st.integers(1, 1000), visible=st.integers(1, 1000), thoughts=st.integers(2, 1000))
def test_google_stream_settles_only_consistent_cumulative_usage(receipt, inputs, visible, thoughts):
    if receipt == "omitted_zero_thoughts":
        thoughts = 0
    checkpoint = {
        "promptTokenCount": inputs,
        "candidatesTokenCount": 0,
        "thoughtsTokenCount": max(0, thoughts - 1),
        "totalTokenCount": inputs + max(0, thoughts - 1),
    }
    final = {
        "promptTokenCount": inputs,
        "candidatesTokenCount": visible,
        "thoughtsTokenCount": thoughts,
        "totalTokenCount": inputs + visible + thoughts,
    }
    field_to_remove = {
        "omitted_zero_thoughts": "thoughtsTokenCount",
        "missing_thoughts": "thoughtsTokenCount",
        "missing_candidates": "candidatesTokenCount",
        "missing_prompt": "promptTokenCount",
        "missing_total": "totalTokenCount",
    }.get(receipt)
    if field_to_remove:
        final.pop(field_to_remove)
    elif receipt == "inconsistent_total":
        final["totalTokenCount"] += 1
    elif receipt == "regressing_thoughts":
        final["thoughtsTokenCount"] = 0
        final["candidatesTokenCount"] += thoughts
    elif receipt == "empty_trailer":
        final = {}

    output = _output()
    text = output.model_dump_json()
    events = [
        {"responseId": "offline_receipt", "candidates": [{"content": {"parts": [{"text": text[:47]}]}}],
         "usageMetadata": checkpoint},
        {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": text[47:]}]}}],
         "usageMetadata": checkpoint},
        {"usageMetadata": final},
    ]
    calls = []
    result = _adapter("google", events, calls).generate(_request())

    expected_cost = None
    if receipt in {"complete", "omitted_zero_thoughts"}:
        expected_cost = Decimal(2 * inputs + 10 * (visible + thoughts)) / 1_000_000
    assert result.cost_usd == expected_cost
    assert result.output == output and result.raw_text == text
    assert result.provider_request_id == "offline_receipt"
    assert len(calls) == 1
