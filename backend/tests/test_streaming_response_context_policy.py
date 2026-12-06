"""Large final-role streams retain complete output and terminal billing."""

from decimal import Decimal
import hashlib
import json

import httpx
import pytest

from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.providers.base import ProviderFailure, ProviderOutput, ProviderRequest, contribution_footprint
from round_robin.providers.http import HTTPProvider
from round_robin.providers.inference import INFERENCE_POLICY, inference_settings


_MODELS = {"openai": "gpt-6.2-sol", "anthropic": "claude-opus-5-5", "google": "gemini-4-carbon"}
_REQUEST_ID = "streaming-context-response"
_TERMINAL_COST = Decimal("0.005724")


def _frozen_stream_policy(monkeypatch, enabled):
    monkeypatch.setenv("ROUND_ROBIN_REAL_MODEL_V0", "1" if enabled else "0")
    configuration = run_configuration(Settings(), "simulated")
    return {key: configuration[key] for key in ("real_model_policy",) if key in configuration}


def _funded_stream_configuration(provider, policy):
    return {
        "mode": "live", "funded": True, "inference_policy": INFERENCE_POLICY,
        "models": {provider: _MODELS[provider]}, "anthropic_api_version": "2026-10-21",
        "capabilities": {provider: {"structured_text": True, "context_window_tokens": 2000000}},
        "pricing": {provider: {
            "version": "streaming-context-v1", "input_usd_per_million": "2",
            "output_usd_per_million": "10", "billable_output_bound_tokens": 32768,
            "reasoning_exposure_bounded": True,
        }},
        **policy,
    }


def _stream_request(provider, configuration, policy):
    brief = {
        "options": [{"id": f"candidate_{index:012x}"} for index in range(7)],
        "hard_requirements": [{"id": f"requirement_{index:032x}"} for index in range(13)],
    }
    references = [
        "evidence_" + hashlib.sha256(f"stream-source-{index}".encode()).hexdigest()[:40]
        for index in range(5)
    ]
    issues = [
        "objection_" + hashlib.sha256(f"stream-issue-{index}".encode()).hexdigest()[:48]
        for index in range(17)
    ]
    controls = inference_settings(configuration, provider, "synthesis")
    assert controls.reasoning_effort == "medium" and controls.stream
    assert controls.max_output_tokens == 16384 and controls.timeout_seconds == 150
    return ProviderRequest(
        "run_streaming_context", "step_streaming_context", "synthesis", provider, brief,
        [{"id": reference, "text": "Confirmed source input.", "verification_status": "user_supplied"}
         for reference in references],
        [], frozenset(references), controls.max_output_tokens, controls.timeout_seconds,
        open_objections=tuple({"id": issue, "severity": "material", "status": "open"} for issue in issues),
        reasoning_effort=controls.reasoning_effort, stream=controls.stream, **policy,
    )


def _stream_output(request):
    references = sorted(request.allowed_reference_ids)
    options, requirements = request.brief["options"], request.brief["hard_requirements"]
    reason = ('Offer scope: café 🫖; schedule uncertain.\t"quoted"\\ path\n' * 10)[:487]
    cells = [
        {
            "option_id": option["id"], "requirement_id": requirement["id"], "result": "unknown",
            "reason": reason, "basis_refs": [references[(option_index + requirement_index) % 5]],
        }
        for option_index, option in enumerate(options)
        for requirement_index, requirement in enumerate(requirements)
    ]
    cells = list(reversed(cells[11:] + cells[:11]))
    return ProviderOutput(
        summary=("Cited supplier comparison. Résumé 🫖\n" * 33)[:1307],
        recommendation_option_id=options[-1]["id"], reference_ids=list(reversed(references)),
        questions=[], assumptions=[f"{index}: " + reason for index in range(7)], constraints=cells,
        audit_passed=None, critical_defects=[reason] * 3, dissent=[reason] * 4,
        claims=[
            {
                "alias": f"new_claim_{index + 1}", "proposition": reason, "kind": "assumption",
                "evidence_status": "not_checked", "reference_ids": [references[index % 5]],
            }
            for index in range(7)
        ],
        proposed_changes=[],
        objections=[
            {
                "alias": f"new_objection_{index + 1}", "concern": reason, "severity": "material",
                "option_id": options[index % len(options)]["id"],
                "requirement_id": requirements[-1]["id"], "reference_ids": [references[index % 5]],
            }
            for index in range(5)
        ],
        objection_responses=[
            {
                "objection_id": issue["id"], "disposition": "answered", "response": f"{index}: " + reason,
                "reference_ids": [references[index % 5]],
            }
            for index, issue in enumerate(reversed(request.open_objections))
        ],
    ).model_dump(mode="json")


def _stream_frames(provider, text):
    chunks = [text[offset:offset + 1301] for offset in range(0, len(text), 1301)]
    start = []
    if provider == "openai":
        middle = [{"type": "response.output_text.delta", "delta": chunk} for chunk in chunks]
        terminal = [{"type": "response.completed", "response": {
            "id": _REQUEST_ID, "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}],
            "usage": {"input_tokens": 317, "output_tokens": 509},
        }}]
    elif provider == "anthropic":
        start = [
            {"type": "message_start", "message": {
                "id": _REQUEST_ID, "content": [], "usage": {"input_tokens": 317, "output_tokens": 0},
            }},
            {"type": "content_block_start", "index": 2, "content_block": {"type": "text", "text": ""}},
        ]
        middle = [
            {"type": "content_block_delta", "index": 2, "delta": {"type": "text_delta", "text": chunk}}
            for chunk in chunks
        ] + [{"type": "content_block_stop", "index": 2}]
        terminal = [
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 509}},
            {"type": "message_stop"},
        ]
    else:
        middle = [
            {"responseId": _REQUEST_ID, "candidates": [{"index": 0, "content": {"parts": [{"text": chunk}]}}]}
            for chunk in chunks
        ]
        terminal = [
            {"candidates": [{"index": 0, "finishReason": "STOP"}]},
            {"usageMetadata": {
                "promptTokenCount": 317, "candidatesTokenCount": 509,
                "thoughtsTokenCount": 0, "totalTokenCount": 826,
            }},
        ]

    def encode(events):
        return b"".join(
            b"data: " + json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode() + b"\r\n\r\n"
            for event in events
        )

    prefix = encode(start + middle)
    return prefix + encode(terminal), len(prefix)


class _FragmentedStream(httpx.SyncByteStream):
    def __init__(self, content, fail_at):
        self.content, self.fail_at = content, fail_at
        self.bytes_read = 0
        self.closed = False

    def __iter__(self):
        sizes = (1, 2, 3, 17, 257, 4093)
        index = 0
        while self.bytes_read < len(self.content):
            end = min(len(self.content), self.bytes_read + sizes[index % len(sizes)])
            if self.fail_at is not None:
                end = min(end, self.fail_at)
            block = self.content[self.bytes_read:end]
            self.bytes_read = end
            index += 1
            if block:
                yield block
            if self.fail_at is not None and self.bytes_read >= self.fail_at:
                raise httpx.ReadError("Synthetic interruption before terminal receipt")

    def close(self):
        self.closed = True


class _StreamingTransport(httpx.BaseTransport):
    def __init__(self, body):
        self.body, self.sent, self.closed = body, 0, False

    def handle_request(self, wire):
        self.sent += 1
        assert wire.method == "POST"
        return httpx.Response(
            200, headers={"content-type": "text/event-stream", "x-request-id": _REQUEST_ID},
            stream=self.body, request=wire,
        )

    def close(self):
        self.closed = True


def _assert_stream_closed(body, transport):
    assert transport.sent == 1 and transport.closed and body.closed


def _assert_paid_stream_envelope_failure(failure, text, body, transport):
    assert failure.code == "schema_invalid"
    assert any(item["code"] == "contribution_context_envelope" for item in failure.diagnostics)
    assert failure.cost_usd == _TERMINAL_COST and failure.raw_text == text
    assert failure.may_have_sent and failure.provider_request_id == _REQUEST_ID
    _assert_stream_closed(body, transport)


@pytest.mark.parametrize("provider", ("openai", "anthropic", "google"))
@pytest.mark.parametrize("mode", ("complete", "interrupted", "legacy"))
def test_large_final_role_stream_preserves_content_and_terminal_receipt(monkeypatch, provider, mode):
    policy = _frozen_stream_policy(monkeypatch, mode != "legacy")
    configuration = _funded_stream_configuration(provider, policy)
    request = _stream_request(provider, configuration, policy)
    expected = _stream_output(request)
    assert len(expected["constraints"]) == 91 and len(expected["objection_responses"]) == 17
    assert contribution_footprint(expected) > 8000
    text = json.dumps(expected, ensure_ascii=False, separators=(",", ":"))
    content, terminal_offset = _stream_frames(provider, text)
    assert len(content) > len(content.decode("utf-8")) and b"\xf0\x9f" in content
    body = _FragmentedStream(content, terminal_offset if mode == "interrupted" else None)
    transport = _StreamingTransport(body)
    adapter = HTTPProvider(provider, configuration, api_key="synthetic-offline", transport=transport)

    if mode == "complete":
        try:
            actual = adapter.generate(request)
        except ProviderFailure as failure:
            _assert_paid_stream_envelope_failure(failure, text, body, transport)
            raise
        assert actual.output.model_dump(mode="json") == expected and actual.raw_text == text
        assert actual.cost_usd == _TERMINAL_COST and actual.provider_request_id == _REQUEST_ID
    else:
        with pytest.raises(ProviderFailure) as caught:
            adapter.generate(request)
        if mode == "legacy":
            _assert_paid_stream_envelope_failure(caught.value, text, body, transport)
        else:
            failure = caught.value
            assert failure.code == "transport_failure" and failure.retryable and failure.may_have_sent
            assert failure.cost_usd is None and failure.raw_text is None
            assert failure.provider_request_id == _REQUEST_ID and body.bytes_read == terminal_offset
    _assert_stream_closed(body, transport)
