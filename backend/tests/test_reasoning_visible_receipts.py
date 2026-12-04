"""Profiled provider receipts must account for visible structured content."""

from dataclasses import replace
from decimal import Decimal

import httpx
import pytest

from backend.tests.test_providers import configuration, response_for
from backend.tests.test_reasoning_streaming import MODELS, _adapter, _output, _request, _success_events
from round_robin.providers.http import HTTPProvider
from round_robin.providers.inference import INFERENCE_POLICY


@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
@pytest.mark.parametrize(("provider", "total", "reasoning", "expected_cost"), [
    ("openai", 0, 0, None),
    ("openai", 10, 10, None),
    ("openai", 10, 9, Decimal("0.0003")),
    ("anthropic", 0, None, None),
    ("anthropic", 10, None, Decimal("0.0003")),
])
def test_visible_profiled_answer_preserves_output_when_receipt_cannot_pay_for_it(
    provider, total, reasoning, expected_cost, stream,
):
    output = _output()
    text = output.model_dump_json()
    usage = {"input_tokens": 100, "output_tokens": total}
    if reasoning is not None:
        usage["output_tokens_details"] = {"reasoning_tokens": reasoning}

    calls = []
    request = _request()
    if stream:
        events = _success_events(provider, text)
        if provider == "openai":
            events[-1]["response"]["usage"] = usage
        else:
            for event in events:
                if event["type"] == "message_delta":
                    event["usage"] = usage
        adapter = _adapter(provider, events, calls)
    else:
        raw = response_for(provider, output.model_dump(mode="json"))
        raw["usage"] = usage
        config = configuration(provider)
        config["models"][provider] = MODELS[provider]
        config["pricing"][provider]["billable_output_bound_tokens"] = 32_768
        config["inference_policy"] = INFERENCE_POLICY

        def send(message):
            calls.append(message)
            return httpx.Response(200, json=raw)

        adapter = HTTPProvider(provider, config, transport=httpx.MockTransport(send), api_key="synthetic-receipt-key")
        request = replace(request, stream=False, timeout_seconds=90)

    result = adapter.generate(request)
    assert result.output == output
    assert result.cost_usd == expected_cost
    assert len(calls) == 1


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
def test_old_pinned_request_keeps_legacy_accounting(provider):
    output = _output()
    raw = response_for(provider, output.model_dump(mode="json"))
    raw["usage"] = {"input_tokens": 100, "output_tokens": 0}
    adapter = HTTPProvider(provider, configuration(provider), api_key="synthetic-receipt-key",
                           transport=httpx.MockTransport(lambda request: httpx.Response(200, json=raw)))
    request = replace(_request(), stream=False, timeout_seconds=90, reasoning_effort=None, max_output_tokens=4096)

    result = adapter.generate(request)
    assert result.output == output and result.cost_usd == Decimal("0.0002")
