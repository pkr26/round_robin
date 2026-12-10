"""Generated retry settings must change a funded provider request at most once."""

from dataclasses import replace
import json

import httpx
import pytest
from hypothesis import given, settings, strategies as st

from backend.tests.test_orchestration import factory as factory
from backend.tests.test_providers import configuration, packet
from backend.tests.test_reasoning_truncation_retry import (
    _observe_token_limit_retry, _wire_result, makes_room, output_budget, token_limit_response,
)
from round_robin.providers.base import ProviderFailure
from round_robin.providers.http import HTTPProvider
from round_robin.providers.inference import INFERENCE_POLICY, inference_settings, next_inference_retry


_MODELS = (
    ("openai", "gpt-5-mini"), ("anthropic", "claude-opus-4-6"),
    ("anthropic", "claude-opus-5"), ("google", "gemini-2.5-flash-lite"), ("google", "gemini-4-carbon"),
)
_STAGES = ("intake", "proposal", "critique", "evidence_review", "revision", "synthesis", "audit")


@settings(max_examples=55, deadline=None)
@given(model_pair=st.sampled_from(_MODELS), stage=st.sampled_from(_STAGES),
       billable=st.one_of(st.sampled_from([4096, 8192, 12288, 16384, 24576]), st.integers(4096, 65536)),
       hidden=st.one_of(st.none(), st.sampled_from([0, 59, 60, 61, 100]), st.integers(0, 100)))
def test_every_funded_truncation_retry_changes_the_wire_budget(model_pair, stage, billable, hidden):
    provider, model = model_pair
    config = configuration(provider)
    config["models"][provider] = model
    config["capabilities"][provider]["context_window_tokens"] = 400_000
    config["pricing"][provider]["billable_output_bound_tokens"] = billable
    config["inference_policy"] = INFERENCE_POLICY
    sent = []

    def send(request):
        sent.append(output_budget(provider, json.loads(request.content)))
        return httpx.Response(429)

    adapter = HTTPProvider(provider, config, transport=httpx.MockTransport(send), api_key="synthetic-retry-key")

    def request_for(chosen, *, repeated=False):
        return replace(packet(stage), max_output_tokens=chosen.max_output_tokens,
                       timeout_seconds=chosen.timeout_seconds, reasoning_effort=chosen.reasoning_effort,
                       stream=chosen.stream, truncation_retry=repeated)

    initial = inference_settings(config, provider, stage)
    original = request_for(initial)
    with pytest.raises(ProviderFailure, match="rate_limit"):
        adapter.generate(original)
    assert sent[0][0] == initial.max_output_tokens <= billable

    usage = {} if hidden is None else {"output_tokens": 100, "reasoning_tokens": hidden}
    adjustment = next_inference_retry(config, provider, stage, original, usage)
    if adjustment is None:
        assert initial.reasoning_effort == "low" and initial.max_output_tokens == billable
        return

    second = inference_settings(config, provider, stage, retry=adjustment)
    repeated = request_for(second, repeated=True)
    with pytest.raises(ProviderFailure, match="rate_limit"):
        adapter.generate(repeated)
    assert len(sent) == 2 and makes_room(*sent)
    assert sent[1][0] == second.max_output_tokens <= billable
    if initial.reasoning_effort == "medium" and hidden is not None and hidden >= 60:
        assert second.reasoning_effort == "low" and second.max_output_tokens == initial.max_output_tokens
    elif initial.max_output_tokens < billable:
        assert second.max_output_tokens == min(billable, initial.max_output_tokens * 3 // 2)
    assert next_inference_retry(config, provider, stage, repeated, usage) is None


@pytest.mark.parametrize("incoming,retained,code", [
    pytest.param("max_output_tokens", "max_output_tokens", "truncated", id="max_output_tokens-max_output_tokens"),
    pytest.param("content_filter", "content_filter", "refusal", id="content_filter-content_filter"),
    pytest.param("vendor-private-text", None, "provider_rejected_request", id="vendor-private-text-None"),
])
def test_openai_incomplete_reason_retains_only_known_codes(incoming, retained, code):
    raw = token_limit_response("openai", 4096)
    raw["incomplete_details"]["reason"] = incoming
    config = configuration("openai")
    config["models"]["openai"] = "gpt-5-mini"
    adapter = HTTPProvider("openai", config, api_key="synthetic-retry-key",
                           transport=httpx.MockTransport(lambda request: _wire_result("openai", request, raw)))
    with pytest.raises(ProviderFailure, match=code) as caught:
        adapter.generate(packet())
    assert getattr(caught.value, "incomplete_reason", None) == retained
    assert caught.value.token_limit is (incoming == "max_output_tokens")
    assert caught.value.retryable is (incoming == "max_output_tokens")
    assert str(caught.value) == code


def test_openai_truncation_retains_reason_and_counts_in_attempt_receipt(factory, tmp_path, monkeypatch):
    _observe_token_limit_retry(factory, tmp_path, monkeypatch, "openai", "synthesis", verify_diagnostics=True)
