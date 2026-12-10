"""Offline response-scoped metadata witnesses for reconstructed provider streams."""

from decimal import Decimal

import pytest
from hypothesis import given, settings, strategies as st

from backend.tests.test_provider_response_provenance import MODELS, adapter_result, receipt
from backend.tests.test_providers import output


def response_event(provider, raw):
    return {"type": "response.completed", "response": raw} if provider == "openai" else raw


def satellite(provider, *, response_id, model, reasoning):
    if provider == "openai":
        envelope = {"model": model}
        if response_id is not None:
            envelope["id"] = response_id
        return {"type": "response.created", "response": envelope}
    usage = {"promptTokenCount": 100, "candidatesTokenCount": 50 - (reasoning or 0), "totalTokenCount": 150}
    if reasoning is not None:
        usage["thoughtsTokenCount"] = reasoning
    event = {"modelVersion": model, "usageMetadata": usage}
    if response_id is not None:
        event["responseId"] = response_id
    return event


def binding_case(provider, identity, order, *, response_id="response-A", model="reported-satellite", reasoning=11):
    raw = receipt(provider, model=None, reasoning=reasoning)
    raw["id" if provider == "openai" else "responseId"] = response_id
    if provider == "google":
        raw.pop("usageMetadata")
    metadata_id = response_id if identity == "same" else response_id + "-foreign" if identity == "foreign" else None
    secondary = satellite(provider, response_id=metadata_id, model=model, reasoning=reasoning)
    terminal = response_event(provider, raw)
    events = [secondary, terminal] if order == "before" else [terminal, secondary]
    result, calls = adapter_result(provider, raw, stream=True, events=events)
    return result, calls


def expected_metadata(provider, identity, order, *, model, reasoning):
    can_inherit = identity == "same" and (provider == "google" or order == "before")
    reported_model = model if can_inherit else None
    reported_reasoning = reasoning if provider == "openai" or identity == "same" else None
    cost = Decimal("0.0007") if provider == "openai" or (order == "after" and identity != "foreign") else None
    return reported_model, reported_reasoning, cost


@pytest.mark.parametrize("provider", ["openai", "google"])
@pytest.mark.parametrize("identity", ["same", "foreign", "missing"])
@pytest.mark.parametrize("order", ["before", "after"])
def test_secondary_model_and_reasoning_require_the_accepted_response_identity(provider, identity, order):
    result, calls = binding_case(provider, identity, order)
    model, reasoning, cost = expected_metadata(provider, identity, order, model="reported-satellite", reasoning=11)
    assert result.reported_model == model and result.actual_model == model
    assert result.reasoning_tokens == reasoning
    assert result.provider_response_id == "response-A" and result.provider_request_id == "response-A"
    assert result.requested_model == MODELS[provider]
    assert result.cost_usd == cost
    assert result.output.model_dump(mode="json") == output() and len(calls) == 1


@pytest.mark.parametrize("provider", ["openai", "google"])
@pytest.mark.parametrize("order", ["before", "after"])
def test_foreign_model_cannot_invalidate_metadata_reported_by_the_accepted_terminal(provider, order):
    raw = receipt(provider, model="accepted-terminal-version", reasoning=17)
    raw["id" if provider == "openai" else "responseId"] = "response-A"
    secondary = satellite(provider, response_id="response-B", model="foreign-version", reasoning=17)
    terminal = response_event(provider, raw)
    events = [secondary, terminal] if order == "before" else [terminal, secondary]
    result, calls = adapter_result(provider, raw, stream=True, events=events)
    assert result.reported_model == result.actual_model == "accepted-terminal-version"
    assert result.reasoning_tokens == 17
    assert result.provider_response_id == "response-A"
    # Foreign usage keeps Google's existing conservative accounting outcome.
    assert result.cost_usd == (Decimal("0.0007") if provider == "openai" else None)
    assert result.output.model_dump(mode="json") == output() and len(calls) == 1


@pytest.mark.parametrize("provider", ["openai", "google"])
def test_terminal_local_model_and_zero_reasoning_do_not_require_an_identifier(provider):
    raw = receipt(provider, model="terminal-local-version", reasoning=0)
    raw.pop("id" if provider == "openai" else "responseId")
    result, calls = adapter_result(provider, raw, stream=True, events=[response_event(provider, raw)])
    assert result.reported_model == result.actual_model == "terminal-local-version"
    assert result.reasoning_tokens == 0 and result.provider_response_id is None
    assert result.provider_request_id is None and result.cost_usd == Decimal("0.0007")
    assert result.output.model_dump(mode="json") == output() and len(calls) == 1


@pytest.mark.parametrize("provider", ["openai", "google"])
@pytest.mark.parametrize("model", [None, "terminal-local-version"])
def test_metadata_only_identifier_does_not_identify_unidentified_terminal_content(provider, model):
    raw = receipt(provider, model=model, reasoning=11)
    raw.pop("id" if provider == "openai" else "responseId")
    secondary = ({"type": "response.created", "response": {"id": "metadata-only-B", "model": "foreign-version"}}
                 if provider == "openai" else {"responseId": "metadata-only-B", "modelVersion": "foreign-version"})
    result, calls = adapter_result(provider, raw, stream=True, events=[secondary, response_event(provider, raw)])
    assert result.reported_model == result.actual_model == model
    assert result.reasoning_tokens == 11
    # Preserve the preexisting receipt and monetary behavior independently.
    assert result.provider_response_id == ("metadata-only-B" if provider == "google" else None)
    assert result.cost_usd == Decimal("0.0007")
    assert result.output.model_dump(mode="json") == output() and len(calls) == 1


@settings(max_examples=60, deadline=None)
@given(provider=st.sampled_from(("openai", "google")), identity=st.sampled_from(("same", "foreign", "missing")),
       order=st.sampled_from(("before", "after")),
       response_id=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=1, max_size=32),
       model=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789._-", min_size=1, max_size=64),
       reasoning=st.one_of(st.none(), st.integers(min_value=0, max_value=40)))
def test_stream_provenance_is_bound_to_response_identity_independent_of_metadata_order(
    provider, identity, order, response_id, model, reasoning,
):
    result, calls = binding_case(provider, identity, order, response_id=response_id, model=model, reasoning=reasoning)
    expected_model, expected_reasoning, expected_cost = expected_metadata(provider, identity, order, model=model, reasoning=reasoning)
    assert result.reported_model == result.actual_model == expected_model
    assert result.reasoning_tokens == expected_reasoning
    assert result.provider_response_id == response_id and result.requested_model == MODELS[provider]
    assert result.cost_usd == expected_cost
    assert result.output.model_dump(mode="json") == output() and len(calls) == 1
