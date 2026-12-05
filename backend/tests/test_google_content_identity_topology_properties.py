"""Public provenance contracts while streamed content acquires an identity."""

from dataclasses import replace
import json

import httpx
import pytest
from hypothesis import given, settings, strategies as st

from backend.tests.test_providers import configuration, output, packet, response_for
from round_robin.providers.http import HTTPProvider


MAX_REASONING = 9223372036854775807
OWN_ID = "topology-content"
HEADER_ID = "topology-header"
REQUESTED_MODEL = "gemini-2.5-flash-lite"
BASE_MODEL = "topology-base-model"


def field_strategy():
    return st.tuples(
        st.sampled_from(["omitted", "base", "other", "invalid"]),
        st.sampled_from([None, True, 7, "", "not a model", "x" * 257]),
        st.booleans(), st.booleans(),
        st.one_of(st.integers(min_value=0, max_value=64),
                  st.sampled_from([MAX_REASONING - 1, MAX_REASONING]),
                  st.sampled_from([None, True, False, -1, MAX_REASONING + 1, 7.0, "7", [], {}])),
    )


def metadata_strategy():
    return st.tuples(st.sampled_from(["same", "foreign", "missing"]), field_strategy())


def fields(specification, *, require_usage=False):
    model_kind, invalid_model, has_usage, has_count, count = specification
    result = {}
    if model_kind != "omitted":
        result["modelVersion"] = (BASE_MODEL if model_kind == "base" else
                                  "topology-other-model" if model_kind == "other" else invalid_model)
    if has_usage or require_usage:
        result["usageMetadata"] = {"thoughtsTokenCount": count} if has_count and has_usage else {}
    return result


def metadata(specification, *, before_terminal):
    identity, values = specification
    # Usage-bearing preterminal metadata cannot seed the legacy content-ID path.
    row = fields(values, require_usage=before_terminal)
    if identity != "missing":
        row["responseId"] = OWN_ID if identity == "same" else "topology-foreign"
    return row


def expected_provenance(observations, content_identity_known):
    model = None
    model_trusted = True
    reason = None
    reason_trusted = True
    highest = None
    for row, terminal, unidentified_prefix in observations:
        bound = terminal if not content_identity_known else (
            not unidentified_prefix and (terminal or row.get("responseId") == OWN_ID)
        )
        if not bound:
            continue
        if "modelVersion" in row:
            value = row["modelVersion"]
            valid_model = isinstance(value, str) and value in {BASE_MODEL, "topology-other-model"}
            if not valid_model or (model is not None and model != value):
                model_trusted = False
            elif model is None:
                model = value
        if "usageMetadata" not in row:
            continue
        usage = row["usageMetadata"]
        if "thoughtsTokenCount" not in usage:
            reason = None
            continue
        count = usage["thoughtsTokenCount"]
        valid_count = type(count) is int and 0 <= count <= MAX_REASONING
        if not valid_count or (highest is not None and count < highest):
            reason_trusted = False
            reason = None
        else:
            highest = count
            reason = count if reason_trusted else None
    return model if model_trusted else None, reason


def timeline(prefix_identified, terminal_identified, preamble, prefixes, before, terminal_fields, after):
    text = response_for("google")["candidates"][0]["content"]["parts"][0]["text"]
    observations = []
    for specification in preamble:
        observations.append((metadata(specification, before_terminal=True), False, False))
    pieces = len(prefixes) + 1
    start = 0
    for index, (later_identified, specification) in enumerate(prefixes):
        end = len(text) * (index + 1) // pieces
        row = fields(specification)
        identified = prefix_identified and (index == 0 or later_identified)
        if identified:
            row["responseId"] = OWN_ID
        row["candidates"] = [{"index": 0, "content": {"parts": [{"text": text[start:end]}]}}]
        observations.append((row, False, not identified))
        start = end
    for specification in before:
        observations.append((metadata(specification, before_terminal=True), False, False))
    row = fields(terminal_fields)
    if terminal_identified:
        row["responseId"] = OWN_ID
    row["candidates"] = [{"index": 0, "finishReason": "STOP", "content": {"parts": [{"text": text[start:]}]}}]
    observations.append((row, True, False))
    for specification in after:
        observations.append((metadata(specification, before_terminal=False), False, False))
    known = prefix_identified or terminal_identified
    return [row for row, _, _ in observations], expected_provenance(observations, known)


def invoke(rows, framing_loss):
    events = []
    data = b"".join(b"data: " + json.dumps(row, allow_nan=False).encode() + b"\r\n\r\n" for row in rows)

    class Body(httpx.SyncByteStream):
        def __iter__(self):
            for start in range(0, len(data), 13):
                yield data[start:start + 13]
            events.append("fault-injected")
            if framing_loss == "malformed-frame":
                yield b"data: {broken\r\n\r\n"
            elif framing_loss == "read-error":
                raise httpx.ReadError("synthetic topology postterminal loss")
            else:
                yield b" " * (2 * 1024 * 1024 + 1)

    def send(wire):
        events.append("send")
        return httpx.Response(200, headers={"x-request-id": HEADER_ID}, stream=Body())

    config = configuration("google")
    config["models"]["google"] = REQUESTED_MODEL
    config["pricing"]["google"]["billable_output_bound_tokens"] = 16384
    request = replace(packet(), stage="synthesis", stream=True, reasoning_effort="medium", timeout_seconds=150)
    adapter = HTTPProvider("google", config, transport=httpx.MockTransport(send), api_key="synthetic-topology-key")
    return adapter.generate(request), events


@pytest.mark.parametrize("prefix_identified,terminal_identified", [(False, False), (False, True), (True, False), (True, True)])
@pytest.mark.parametrize("framing_loss", ["malformed-frame", "read-error", "response-byte-limit"])
@settings(max_examples=40, deadline=None)
@given(data=st.data())
def test_content_identity_topology_binds_metadata_independently_after_loss(prefix_identified, terminal_identified, framing_loss, data):
    preamble = data.draw(st.lists(metadata_strategy(), min_size=0, max_size=2), label="preamble")
    prefixes = data.draw(st.lists(st.tuples(st.booleans(), field_strategy()), min_size=1, max_size=3), label="prefixes")
    before = data.draw(st.lists(metadata_strategy(), min_size=0, max_size=2), label="before-terminal")
    terminal_fields = data.draw(field_strategy(), label="terminal-fields")
    after = data.draw(st.lists(metadata_strategy(), min_size=0, max_size=3), label="after-terminal")
    rows, (expected_model, expected_reason) = timeline(
        prefix_identified, terminal_identified, preamble, prefixes, before, terminal_fields, after,
    )
    result, events = invoke(rows, framing_loss)
    assert result.output.model_dump(mode="json") == output()
    assert result.requested_model == REQUESTED_MODEL and result.actual_provider == "google"
    assert result.reported_model == result.actual_model == expected_model
    assert result.reasoning_tokens == expected_reason
    assert result.provider_response_id == (OWN_ID if prefix_identified or terminal_identified else None)
    assert result.provider_request_id == HEADER_ID and result.provider_request_id_source == "x-request-id"
    assert result.cost_usd is None and result.usage == {}
    assert events.count("send") == events.count("fault-injected") == 1
