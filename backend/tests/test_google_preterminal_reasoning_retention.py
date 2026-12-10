"""Public Google receipt behavior when accepted terminal content omits usage."""
from dataclasses import replace
import json

import httpx
import pytest

from backend.tests.test_providers import configuration, output, packet, response_for
from round_robin.providers.http import HTTPProvider


CONTENT_ID = "preterminal-content"
MODEL = "preterminal-served-model"
REQUESTED_MODEL = "gemini-2.5-flash-lite"
FAULTS = ("malformed-frame", "read-error", "response-byte-limit")


def content_rows(prefix_identified, terminal_identified):
    text = response_for("google")["candidates"][0]["content"]["parts"][0]["text"]
    prefix = {"candidates": [{"content": {"parts": [{"text": text[:47]}]}}]}
    terminal = {"modelVersion": MODEL, "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": text[47:]}]}}]}
    if prefix_identified:
        prefix.update(responseId=CONTENT_ID, modelVersion=MODEL)
    if terminal_identified:
        terminal["responseId"] = CONTENT_ID
    return prefix, terminal


def measured(count, *, identity=CONTENT_ID):
    row = {"usageMetadata": {"thoughtsTokenCount": count}}
    if identity is not None:
        row["responseId"] = identity
    return row


def invoke(rows, fault):
    events = []
    wire = b"".join(b"data: " + json.dumps(row).encode() + b"\r\n\r\n" for row in rows)

    class Body(httpx.SyncByteStream):
        def __iter__(self):
            for offset in range(0, len(wire), 11):
                yield wire[offset:offset + 11]
            events.append("loss-injected")
            if fault == "read-error":
                raise httpx.ReadError("synthetic postterminal disconnect")
            if fault == "response-byte-limit":
                yield b" " * (4 * 1024 * 1024)
            else:
                yield b"data: {broken}\r\n\r\n"

        def close(self):
            events.append("body-closed")

    def send(request):
        events.append("send")
        return httpx.Response(200, headers={"request-id": "preterminal-http-request"}, stream=Body())

    config = configuration("google")
    config["models"]["google"] = REQUESTED_MODEL
    config["pricing"]["google"]["billable_output_bound_tokens"] = 16384
    request = replace(packet(), stage="synthesis", stream=True, reasoning_effort="medium", timeout_seconds=150)
    adapter = HTTPProvider("google", config, transport=httpx.MockTransport(send), api_key="synthetic-preterminal-retention")
    return adapter.generate(request), events


def assert_public_receipt(result, events, expected_reasoning):
    assert result.output.model_dump(mode="json") == output()
    assert events.count("send") == 1 and "loss-injected" in events and "body-closed" in events
    assert result.reasoning_tokens == expected_reasoning
    assert result.requested_model == REQUESTED_MODEL and result.actual_provider == "google"
    assert result.reported_model == result.actual_model == MODEL
    assert result.provider_response_id == CONTENT_ID
    assert result.provider_request_id == "preterminal-http-request"
    assert result.provider_request_id_source == "request-id"
    assert result.cost_usd is None and result.usage == {}


@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("count", [0, 7])
@pytest.mark.parametrize("source_kind,prefix_identified,terminal_identified", [
    ("prefix", True, False),
    ("prefix", True, True),
    ("metadata", False, True),
], ids=["prefix-to-idless-terminal", "prefix-to-identified-terminal", "metadata-to-terminal-id"])
def test_absent_terminal_usage_retains_bound_preterminal_reasoning(source_kind, prefix_identified, terminal_identified, count, fault):
    prefix, terminal = content_rows(prefix_identified, terminal_identified)
    rows = [prefix]
    if source_kind == "prefix":
        prefix["usageMetadata"] = {"thoughtsTokenCount": count}
    else:
        rows.append(measured(count))
    rows.append(terminal)
    assert "usageMetadata" not in terminal
    result, events = invoke(rows, fault)
    assert_public_receipt(result, events, count)


@pytest.mark.parametrize("scenario,fault", [
    ("explicit-usage-empty", "malformed-frame"),
    ("invalid-count-cannot-heal", "malformed-frame"),
    ("regressing-count-cannot-heal", "read-error"),
    ("overflow-count-cannot-heal", "response-byte-limit"),
    ("foreign-count-cannot-donate", "read-error"),
    ("unbound-count-cannot-donate", "response-byte-limit"),
])
def test_unknown_or_untrusted_preterminal_reasoning_stays_unknown(scenario, fault):
    if scenario == "invalid-count-cannot-heal":
        # Present null or malformed usage taints the same identified response,
        # both before and at terminal content; a later valid counter cannot heal it.
        observations = [
            ("preterminal", {"thoughtsTokenCount": True}),
            ("preterminal", None),
            ("preterminal", []),
            ("terminal", None),
            ("terminal", []),
        ]
        for placement, invalid_usage in observations:
            prefix, terminal = content_rows(True, True)
            prefix["usageMetadata"] = {"thoughtsTokenCount": 7}
            rows = [prefix]
            if placement == "preterminal":
                rows.append({"responseId": CONTENT_ID, "usageMetadata": invalid_usage})
            else:
                terminal["usageMetadata"] = invalid_usage
            rows.extend([terminal, measured(7)])
            result, events = invoke(rows, fault)
            assert_public_receipt(result, events, None)
        return
    if scenario == "explicit-usage-empty":
        prefix, terminal = content_rows(True, True)
        prefix["usageMetadata"] = {"thoughtsTokenCount": 7}
        terminal["usageMetadata"] = {}
        result, events = invoke([prefix, terminal], fault)
        assert_public_receipt(result, events, None)
        # Empty usage makes the current observation unknown without tainting it.
        result, events = invoke([prefix, terminal, measured(7)], fault)
        assert_public_receipt(result, events, 7)
        return
    if scenario in {"foreign-count-cannot-donate", "unbound-count-cannot-donate"}:
        for own_count in (None, 7):
            prefix, terminal = content_rows(own_count is not None or scenario.startswith("foreign"), True)
            if own_count is not None:
                prefix["usageMetadata"] = {"thoughtsTokenCount": own_count}
            donor_id = "foreign-response" if scenario.startswith("foreign") else None
            # Foreign/unbound counters cannot donate or taint the content response.
            donor = measured(7 if own_count is None else True, identity=donor_id)
            result, events = invoke([prefix, donor, terminal], fault)
            assert_public_receipt(result, events, own_count)
        return
    prefix, terminal = content_rows(True, True)
    prefix["usageMetadata"] = {"thoughtsTokenCount": 7}
    count = 6 if scenario == "regressing-count-cannot-heal" else 2 ** 63
    result, events = invoke([prefix, measured(count), terminal, measured(7)], fault)
    assert_public_receipt(result, events, None)
