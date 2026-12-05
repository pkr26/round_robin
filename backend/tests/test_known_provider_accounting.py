"""Complete provider receipts settle once; ambiguous responses retain exposure."""

from decimal import Decimal, localcontext
import json

import httpx
import pytest
from sqlalchemy import select

from backend.tests.test_finish_reserve_preflight import native_workflow
from backend.tests.test_providers import response_for
from round_robin.database.models import Attempt, BudgetOperation, Event, Step
from round_robin.orchestration.budget import operations_exposure
from round_robin.providers.simulated import SimulatedProvider


def _proposal(flow, provider):
    assert flow.quote()["blockers"] == []
    accepted = flow.start()
    assert accepted.status_code == 202, accepted.text
    flow.until("proposal")
    with flow.factory() as session:
        return session.scalar(select(Step).where(
            Step.run_id == flow.run_id, Step.stage == "proposal", Step.provider == provider,
        )).id


def _receipt(flow, step_id):
    with flow.factory() as session:
        step = session.get(Step, step_id)
        attempts = list(session.scalars(select(Attempt).where(Attempt.step_id == step_id)))
        assert len(attempts) == step.calls == 1
        operation = session.get(BudgetOperation, attempts[0].id)
        assert operation is not None and attempts[0].completed_at is not None
        return step, attempts[0], operation


def _error_body(provider, status):
    message = "PRIVATE_REJECTION_SENTINEL"
    if provider == "openai":
        return {"error": {"type": "server_error" if status >= 500 else "invalid_request_error",
                          "message": message, "code": "synthetic_error"}}
    if provider == "anthropic":
        kind = {401: "authentication_error", 403: "permission_error",
                404: "not_found_error", 429: "rate_limit_error",
                503: "api_error", 529: "overloaded_error"}[status]
        return {"type": "error", "error": {"type": kind, "message": message}}
    kind = {401: "UNAUTHENTICATED", 403: "PERMISSION_DENIED", 404: "NOT_FOUND",
            429: "RESOURCE_EXHAUSTED", 503: "UNAVAILABLE"}[status]
    return {"error": {"code": status, "status": kind, "message": message}}


@pytest.mark.parametrize("provider,status", [
    ("openai", 401), ("openai", 429), ("openai", 503),
    ("anthropic", 403), ("anthropic", 429), ("anthropic", 529),
    ("google", 404), ("google", 429), ("google", 503),
])
def test_complete_vendor_error_has_zero_settlement_without_hidden_resend(
    tmp_path, monkeypatch, provider, status,
):
    with native_workflow(tmp_path, monkeypatch, flagged=False, cheap=True) as flow:
        step_id = _proposal(flow, provider)
        seen = []

        def reject(wire):
            seen.append(wire)
            return httpx.Response(
                status, headers={"x-request-id": "synthetic-unbilled-receipt", "retry-after": "600"},
                json=_error_body(provider, status),
            )

        flow.registry[provider].http.transport = httpx.MockTransport(reject)
        flow.execute(step_id)
        step, attempt, operation = _receipt(flow, step_id)
        assert len(seen) == 1
        assert attempt.status == "failed"
        assert attempt.usage_certainty != "unknown"
        assert Decimal(attempt.settled_usd) == 0
        assert operation.status == "settled" and Decimal(operation.settled_usd) == 0
        assert operations_exposure([operation]) == 0
        assert Decimal(operation.reserved_usd) > 0
        with flow.factory() as session:
            saved = {
                "response": attempt.response_json,
                "step": step.result_json,
                "events": [row.payload for row in session.scalars(
                    select(Event).where(Event.run_id == flow.run_id),
                )],
            }
        assert "PRIVATE_REJECTION_SENTINEL" not in json.dumps(saved, default=str)


@pytest.mark.parametrize("provider", ["openai", "anthropic", "google"])
def test_cache_read_success_settles_at_full_input_rate_and_never_resends(
    tmp_path, monkeypatch, provider,
):
    with native_workflow(tmp_path, monkeypatch, flagged=False, cheap=True) as flow:
        step_id = _proposal(flow, provider)
        adapter = flow.registry[provider]
        seen = []

        def reply(wire):
            seen.append(wire)
            content = SimulatedProvider(provider).generate(adapter.pending).output.model_dump(mode="json")
            raw = response_for(provider, content)
            if provider == "openai":
                raw["usage"] = {"input_tokens": 2048, "output_tokens": 50,
                                "input_tokens_details": {"cached_tokens": 1536}}
            elif provider == "anthropic":
                raw["usage"] = {"input_tokens": 512, "output_tokens": 50,
                                "cache_read_input_tokens": 1536, "cache_creation_input_tokens": 0}
            else:
                raw["usageMetadata"] = {
                    "promptTokenCount": 2048, "totalTokenCount": 2098,
                    "cachedContentTokenCount": 1536,
                }
            return httpx.Response(200, headers={"x-request-id": "synthetic-cache-receipt"}, json=raw)

        adapter.http.transport = httpx.MockTransport(reply)
        flow.execute(step_id)
        step, attempt, operation = _receipt(flow, step_id)
        pricing = adapter.configuration["pricing"][provider]
        with localcontext() as context:
            context.prec = 128
            expected = (Decimal(2048) * Decimal(pricing["input_usd_per_million"])
                        + Decimal(50) * Decimal(pricing["output_usd_per_million"])) / 1_000_000
        assert step.status == attempt.status == "succeeded"
        assert attempt.usage_certainty != "unknown"
        assert operation.status == "settled"
        assert Decimal(attempt.settled_usd) == Decimal(operation.settled_usd) == expected
        flow.execute(step_id)
        repeated_step, repeated_attempt, repeated_operation = _receipt(flow, step_id)
        assert len(seen) == 1 and repeated_step.calls == 1
        assert repeated_attempt.id == attempt.id and repeated_operation.id == operation.id


class _TruncatedError(httpx.SyncByteStream):
    def __iter__(self):
        yield b'{"error":{"message":"incomplete'
        raise httpx.ReadError("synthetic incomplete error stream")


@pytest.mark.parametrize("provider", ["openai", "anthropic", "google"])
@pytest.mark.parametrize("failure", ["html-error", "partial-error", "read-timeout"])
def test_incomplete_or_ambiguous_failure_is_not_forgiven_as_zero(
    tmp_path, monkeypatch, provider, failure,
):
    with native_workflow(tmp_path, monkeypatch, flagged=False, cheap=True) as flow:
        step_id = _proposal(flow, provider)
        seen = []

        def uncertain(wire):
            seen.append(wire)
            if failure == "read-timeout":
                raise httpx.ReadTimeout("synthetic ambiguous response timeout")
            if failure == "partial-error":
                return httpx.Response(429, stream=_TruncatedError(), headers={"retry-after": "600"})
            return httpx.Response(503, content=b"<html>upstream gateway unavailable</html>")

        flow.registry[provider].http.transport = httpx.MockTransport(uncertain)
        flow.execute(step_id)
        _, attempt, operation = _receipt(flow, step_id)
        assert len(seen) == 1
        assert attempt.status == attempt.usage_certainty == operation.status == "unknown"
        assert attempt.settled_usd is None and operation.settled_usd is None
        assert operations_exposure([operation]) == Decimal(operation.reserved_usd) > 0
