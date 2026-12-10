"""Public receipt invariants across late Google metadata and framing loss."""

from dataclasses import replace
import json

import httpx
import pytest
from hypothesis import given, settings, strategies as st

from backend.tests.test_providers import configuration, output, packet, response_for
from round_robin.providers.http import HTTPProvider


MAX_REASONING = 9223372036854775807
REQUESTED_MODEL = "gemini-2.5-flash-lite"
BASE_MODEL = "property-base-model"
RESPONSE_ID = "property-response"
HEADER_ID = "property-header"
FRAMING_LOSS = {
    "malformed-json": b"data: {broken\r\n\r\n",
    "unfinished-frame": b'data: {"unfinished":',
    "invalid-utf8": b"data: \xff\r\n\r\n",
}


def observations_and_expected(sequence):
    """Translate observations and apply the independent public receipt contract."""
    rows = []
    model_trusted = True
    reasoning_trusted = True
    highest_reasoning = 7
    reasoning = 7
    for identity, model_kind, invalid_model, has_usage, has_count, count in sequence:
        row = {}
        if identity != "missing":
            row["responseId"] = RESPONSE_ID if identity == "same" else "property-foreign"
        if model_kind != "omitted":
            row["modelVersion"] = (BASE_MODEL if model_kind == "same" else
                                   "property-other-model" if model_kind == "different" else invalid_model)
        if has_usage:
            row["usageMetadata"] = {"thoughtsTokenCount": count} if has_count else {}
        rows.append(row)
        if identity != "same":
            continue
        if model_kind in {"different", "invalid"}:
            model_trusted = False
        if not has_usage:
            continue
        if not has_count:
            reasoning = None
            continue
        valid_count = type(count) is int and 0 <= count <= MAX_REASONING
        if not valid_count or count < highest_reasoning:
            reasoning_trusted = False
            reasoning = None
        else:
            highest_reasoning = count
            reasoning = count if reasoning_trusted else None
    return rows, BASE_MODEL if model_trusted else None, reasoning


def invoke_after_terminal(sequence, framing_loss):
    rows, expected_model, expected_reasoning = observations_and_expected(sequence)
    body = response_for("google")
    body.update(responseId=RESPONSE_ID, modelVersion=BASE_MODEL)
    body["usageMetadata"].update(candidatesTokenCount=43, thoughtsTokenCount=7)
    data = b"".join(b"data: " + json.dumps(row, allow_nan=False).encode() + b"\r\n\r\n"
                    for row in [body, *rows]) + FRAMING_LOSS[framing_loss]
    sends = []

    class Body(httpx.SyncByteStream):
        def __iter__(self):
            for start in range(0, len(data), 13):
                yield data[start:start + 13]

    def send(wire):
        sends.append(wire)
        return httpx.Response(200, headers={"x-request-id": HEADER_ID}, stream=Body())

    config = configuration("google")
    config["models"]["google"] = REQUESTED_MODEL
    config["pricing"]["google"]["billable_output_bound_tokens"] = 16384
    request = replace(packet(), stage="synthesis", stream=True, reasoning_effort="medium", timeout_seconds=150)
    adapter = HTTPProvider("google", config, transport=httpx.MockTransport(send), api_key="synthetic-property-key")
    return adapter.generate(request), sends, expected_model, expected_reasoning


@pytest.mark.parametrize("framing_loss", ["malformed-json", "unfinished-frame", "invalid-utf8"])
@settings(max_examples=80, deadline=None)
@given(sequence=st.lists(st.tuples(
    st.sampled_from(["same", "foreign", "missing"]),
    st.sampled_from(["omitted", "same", "different", "invalid"]),
    st.sampled_from([None, True, 7, "", "not a model", "x" * 257]),
    st.booleans(),
    st.booleans(),
    st.one_of(
        st.integers(min_value=0, max_value=64),
        st.sampled_from([MAX_REASONING - 1, MAX_REASONING]),
        st.sampled_from([None, True, False, -1, MAX_REASONING + 1, 7.0, "7", [], {}]),
    ),
), min_size=1, max_size=6))
def test_late_google_receipt_fields_remain_independent_and_latched_after_framing_loss(framing_loss, sequence):
    result, sends, expected_model, expected_reasoning = invoke_after_terminal(sequence, framing_loss)
    assert result.output.model_dump(mode="json") == output()
    assert result.requested_model == REQUESTED_MODEL and result.actual_provider == "google"
    assert result.reported_model == result.actual_model == expected_model
    assert result.reasoning_tokens == expected_reasoning
    assert result.provider_request_id == HEADER_ID and result.provider_request_id_source == "x-request-id"
    assert result.provider_response_id == RESPONSE_ID
    assert result.cost_usd is None and result.usage == {}
    assert len(sends) == 1
