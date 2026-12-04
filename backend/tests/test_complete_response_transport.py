"""Complete schema-sized responses survive escaped JSON transport intact."""

from decimal import Decimal
import json

import httpx

from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.providers.base import ProviderFailure, ProviderOutput, ProviderRequest, contribution_footprint
from round_robin.providers.http import HTTPProvider
from round_robin.providers.inference import OUTPUT_TOKENS


def _frozen_policy(monkeypatch):
    monkeypatch.setenv("ROUND_ROBIN_REAL_MODEL_V0", "1")
    configuration = run_configuration(Settings(), "simulated")
    return {
        key: configuration[key]
        for key in ("real_model_policy",)
        if key in configuration
    }


def _wide_request(policy):
    brief = {
        "options": [{"id": f"option_{index}"} for index in range(10)],
        "hard_requirements": [{"id": f"requirement_{index}"} for index in range(10)],
    }
    references = frozenset(f"source_{index}" for index in range(4))
    return ProviderRequest(
        "run_complete", "step_complete", "audit", "openai", brief,
        [{"id": reference, "text": "Retain original evidence."} for reference in sorted(references)],
        [], references, OUTPUT_TOKENS["audit"], 60,
        open_objections=tuple({"id": f"objection_{index}"} for index in range(40)),
        **policy,
    )


def _wide_output(request):
    reason = ('🧪e\u0301\n\\"' * 100)[:500]
    reference = sorted(request.allowed_reference_ids)[0]
    requirements = request.brief["hard_requirements"]
    ordered_requirements = requirements[::2] + requirements[1::2]
    return ProviderOutput(
        summary=("Decision evidence 🧪 " * 300)[:4000],
        recommendation_option_id="option_9",
        reference_ids=[reference], questions=[], assumptions=[reason] * 20,
        constraints=[
            {
                "option_id": option["id"], "requirement_id": requirement["id"],
                "result": "unknown", "reason": reason, "basis_refs": [reference],
            }
            for option in reversed(request.brief["options"])
            for requirement in ordered_requirements
        ],
        audit_passed=True, critical_defects=[reason] * 12, dissent=[reason] * 12,
        claims=[
            {
                "alias": f"new_claim_{index + 1}", "proposition": reason,
                "kind": "assumption", "evidence_status": "not_checked", "reference_ids": [reference],
            }
            for index in range(20)
        ],
        proposed_changes=[],
        objections=[
            {
                "alias": f"new_objection_{index + 1}", "concern": reason, "severity": "critical",
                "option_id": "option_9", "requirement_id": "requirement_0", "reference_ids": [reference],
            }
            for index in range(12)
        ],
        objection_responses=[
            {
                "objection_id": f"objection_{index}", "disposition": "resolved",
                "response": reason, "reference_ids": [reference],
            }
            for index in reversed(range(40))
        ],
    )


def _funded_configuration(policy):
    return {
        "mode": "live", "funded": True,
        "models": {"openai": "synthetic-complete-response"},
        "pricing": {"openai": {
            "version": "complete-response-v1", "input_usd_per_million": "2",
            "output_usd_per_million": "10", "reasoning_exposure_bounded": True,
            "billable_output_bound_tokens": 4096,
        }},
        "capabilities": {"openai": {"context_window_tokens": 2000000, "structured_text": True}},
        **policy,
    }


def test_schema_cardinality_and_escaped_unicode_survive_paid_transport(monkeypatch):
    policy = _frozen_policy(monkeypatch)
    request = _wide_request(policy)
    model = _wide_output(request)
    expected = model.model_dump(mode="json")
    assert len(model.constraints) == 100
    assert len(model.objection_responses) == 40
    assert len(model.claims) == 20
    assert len(model.objections) == len(model.critical_defects) == len(model.dissent) == 12
    assert contribution_footprint(expected) > 300000
    sent = []

    def send(wire):
        sent.append(wire)
        return httpx.Response(
            200, headers={"x-request-id": "complete-response"},
            json={
                "status": "completed",
                "output": [{
                    "type": "message",
                    "content": [{"type": "output_text", "text": json.dumps(expected, ensure_ascii=True)}],
                }],
                "usage": {"input_tokens": 93, "output_tokens": 71},
            },
        )

    try:
        actual = HTTPProvider(
            "openai", _funded_configuration(policy), api_key="synthetic-offline",
            transport=httpx.MockTransport(send),
        ).generate(request)
    except ProviderFailure as failure:
        assert len(sent) == 1 and sent[0].method == "POST"
        assert failure.code == "schema_invalid"
        assert any(item["code"] == "contribution_context_envelope" for item in failure.diagnostics)
        assert failure.cost_usd == Decimal("0.000896")
        assert failure.provider_request_id == "complete-response"
        raise

    assert actual.output.model_dump(mode="json") == expected
    assert len(sent) == 1 and sent[0].method == "POST"
    assert actual.provider_request_id == "complete-response"
    assert actual.cost_usd == Decimal("0.000896")


import pytest


_LARGE_RESPONSE_REQUEST_ID = "complete-large-response"
_LARGE_RESPONSE_COST = Decimal("0.003732")


def _permuted_request(provider, policy):
    references = [f"source_{index:02d}" for index in range(40)]
    brief = {
        "options": [{"id": f"option_{index}"} for index in range(5)],
        "hard_requirements": [{"id": f"requirement_{index}"} for index in range(20)],
    }
    return ProviderRequest(
        "run_permuted", "step_permuted", "audit", provider, brief,
        [{"id": reference, "text": "Confirmed input.", "verification_status": "user_supplied"}
         for reference in references[:24]],
        [], frozenset(references), OUTPUT_TOKENS["audit"], 60,
        calculations=tuple({"id": reference, "output": "1"} for reference in references[24:]),
        open_objections=tuple({"id": f"issue_{index:02d}"} for index in range(40)),
        **policy,
    )


def _permuted_output(request):
    references = sorted(request.allowed_reference_ids)
    text = ('Z\t"\\\r\n𐍈a\u0308' * 80)[:500]
    constraints = []
    for index in range(100):
        position = (index * 37) % 100
        constraints.append({
            "option_id": f"option_{position // 20}", "requirement_id": f"requirement_{position % 20}",
            "result": ("pass", "fail", "unknown", "not_applicable")[index % 4],
            "reason": text, "basis_refs": [references[index % 40]],
        })
    return ProviderOutput(
        summary=("Retain cited concerns 𐍈. " * 200)[:4000],
        recommendation_option_id="option_3", reference_ids=references,
        questions=[], assumptions=[text] * 20, constraints=constraints,
        audit_passed=False, critical_defects=[text] * 12, dissent=[text] * 12,
        claims=[
            {
                "alias": f"new_claim_{index + 1}", "proposition": text,
                "kind": "assumption", "evidence_status": "not_checked",
                "reference_ids": [references[index]],
            }
            for index in range(20)
        ],
        proposed_changes=[],
        objections=[
            {
                "alias": f"new_objection_{index + 1}", "concern": text, "severity": "material",
                "option_id": f"option_{index % 5}", "requirement_id": f"requirement_{index}",
                "reference_ids": [references[index + 20]],
            }
            for index in range(12)
        ],
        objection_responses=[
            {
                "objection_id": f"issue_{(index * 13) % 40:02d}", "disposition": "answered",
                "response": text, "reference_ids": [references[index]],
            }
            for index in range(40)
        ],
    ).model_dump(mode="json")


def _funded_large_configuration(provider, policy):
    return {
        "mode": "live", "funded": True,
        "models": {provider: "synthetic-complete-large"},
        "pricing": {provider: {
            "version": "complete-large-v1", "input_usd_per_million": "2",
            "output_usd_per_million": "10", "reasoning_exposure_bounded": True,
            "billable_output_bound_tokens": 4096,
        }},
        "capabilities": {provider: {"structured_text": True, "context_window_tokens": 2000000}},
        "anthropic_api_version": "2023-06-01",
        **policy,
    }


def _large_response_envelope(provider, expected):
    text = json.dumps(expected, ensure_ascii=True, separators=(",", ":"))
    if provider == "openai":
        return {
            "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}],
            "usage": {"input_tokens": 201, "output_tokens": 333},
        }
    if provider == "anthropic":
        return {
            "stop_reason": "end_turn", "content": [{"type": "text", "text": text}],
            "usage": {"input_tokens": 201, "output_tokens": 333},
        }
    return {
        "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": text}]}}],
        "usageMetadata": {"promptTokenCount": 201, "totalTokenCount": 534},
    }


class _LargeResponseBody(httpx.SyncByteStream):
    def __init__(self, content, mode):
        self.content = content
        self.mode = mode
        self.closed = False
        self.bytes_read = 0

    def __iter__(self):
        for offset in range(0, len(self.content), 8191):
            block = self.content[offset:offset + 8191]
            self.bytes_read += len(block)
            yield block
            if self.mode == "prefix_fault" and self.bytes_read > 65536:
                raise httpx.ReadError("Synthetic large-prefix read failure")

    def close(self):
        self.closed = True


class _LargeResponseTransport(httpx.BaseTransport):
    def __init__(self, body, mode):
        self.body = body
        self.mode = mode
        self.sent = 0
        self.closed = False

    def handle_request(self, wire):
        self.sent += 1
        assert wire.method == "POST"
        return httpx.Response(
            200, headers={"x-request-id": _LARGE_RESPONSE_REQUEST_ID},
            stream=self.body, request=wire,
        )

    def close(self):
        self.closed = True
        if self.mode == "cleanup":
            raise httpx.ReadError("Synthetic connection cleanup failure")


def _large_response_adapter(provider, policy, expected, mode):
    content = json.dumps(_large_response_envelope(provider, expected), ensure_ascii=True).encode()
    body = _LargeResponseBody(content, mode)
    transport = _LargeResponseTransport(body, mode)
    adapter = HTTPProvider(
        provider, _funded_large_configuration(provider, policy), api_key="synthetic-offline",
        transport=transport,
    )
    return adapter, body, transport


def _assert_large_fixture(request, expected):
    assert len(request.evidence) == 24 and len(request.calculations) == 16
    assert len(expected["reference_ids"]) == 40
    assert len(expected["constraints"]) == 100
    assert len(expected["objection_responses"]) == 40
    assert len(expected["claims"]) == 20
    assert len(expected["objections"]) == len(expected["critical_defects"]) == len(expected["dissent"]) == 12
    assert contribution_footprint(expected) > 300000


def _assert_closed_large_transport(body, transport):
    assert transport.sent == 1 and transport.closed and body.closed


def _complete_large_result(adapter, request, expected, body, transport):
    try:
        actual = adapter.generate(request)
    except ProviderFailure as failure:
        _assert_closed_large_transport(body, transport)
        assert body.bytes_read == len(body.content)
        assert failure.code == "schema_invalid"
        assert any(item["code"] == "contribution_context_envelope" for item in failure.diagnostics)
        assert failure.cost_usd == _LARGE_RESPONSE_COST
        assert failure.provider_request_id == _LARGE_RESPONSE_REQUEST_ID
        raise
    assert actual.output.model_dump(mode="json") == expected
    assert actual.cost_usd == _LARGE_RESPONSE_COST
    assert actual.provider_request_id == _LARGE_RESPONSE_REQUEST_ID
    assert body.bytes_read == len(body.content)
    _assert_closed_large_transport(body, transport)


@pytest.mark.parametrize("provider", ("anthropic", "google"))
def test_complete_permuted_response_survives_other_provider_transport(monkeypatch, provider):
    policy = _frozen_policy(monkeypatch)
    request = _permuted_request(provider, policy)
    expected = _permuted_output(request)
    _assert_large_fixture(request, expected)
    adapter, body, transport = _large_response_adapter(provider, policy, expected, "success")
    _complete_large_result(adapter, request, expected, body, transport)


@pytest.mark.parametrize("provider", ("openai", "anthropic", "google"))
@pytest.mark.parametrize("mode", ("cleanup", "prefix_fault"))
def test_large_response_preserves_billing_and_closes_transport(monkeypatch, provider, mode):
    policy = _frozen_policy(monkeypatch)
    request = _permuted_request(provider, policy)
    expected = _permuted_output(request)
    _assert_large_fixture(request, expected)
    adapter, body, transport = _large_response_adapter(provider, policy, expected, mode)
    if mode == "cleanup":
        _complete_large_result(adapter, request, expected, body, transport)
        return

    with pytest.raises(ProviderFailure) as caught:
        adapter.generate(request)
    failure = caught.value
    assert failure.code == "transport_failure" and failure.retryable and failure.may_have_sent
    assert failure.cost_usd is None
    assert failure.provider_request_id == _LARGE_RESPONSE_REQUEST_ID
    assert 65536 < body.bytes_read < 100000
    _assert_closed_large_transport(body, transport)


@pytest.mark.parametrize("delta", (0, 1))
def test_complete_utf8_response_preserves_exact_transport_byte_limit(monkeypatch, delta):
    from round_robin.providers.streaming import MAX_RESPONSE_BYTES

    provider = "anthropic"
    policy = _frozen_policy(monkeypatch)
    request = _permuted_request(provider, policy)
    expected = _permuted_output(request)
    _assert_large_fixture(request, expected)
    envelope = {
        "stop_reason": "end_turn",
        "content": [{
            "type": "text", "text": json.dumps(expected, ensure_ascii=False, separators=(",", ":")),
        }],
        "usage": {"input_tokens": 201, "output_tokens": 333},
    }
    content = json.dumps(envelope, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(content) < MAX_RESPONSE_BYTES
    content += b" " * (MAX_RESPONSE_BYTES + delta - len(content))
    assert len(content) == MAX_RESPONSE_BYTES + delta
    assert len(content) > len(content.decode("utf-8"))
    body = _LargeResponseBody(content, "success")
    transport = _LargeResponseTransport(body, "success")
    adapter = HTTPProvider(
        provider, _funded_large_configuration(provider, policy), api_key="synthetic-offline",
        transport=transport,
    )
    if delta == 0:
        _complete_large_result(adapter, request, expected, body, transport)
        assert body.bytes_read == MAX_RESPONSE_BYTES
        return

    with pytest.raises(ProviderFailure) as caught:
        adapter.generate(request)
    failure = caught.value
    assert failure.code == "response_limit" and failure.retryable and failure.may_have_sent
    assert failure.cost_usd is None and failure.raw_text is None
    assert failure.provider_request_id == _LARGE_RESPONSE_REQUEST_ID
    assert MAX_RESPONSE_BYTES < body.bytes_read <= MAX_RESPONSE_BYTES + 8191
    _assert_closed_large_transport(body, transport)
