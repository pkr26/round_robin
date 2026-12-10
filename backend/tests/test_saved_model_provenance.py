"""Provider receipt provenance survives content admission and saved exports."""

import json
from dataclasses import replace
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from backend.tests.test_audit_provider_behavior import (
    PROVIDERS, WireAdviser, _run_for_report, funded_factory,
)
from backend.tests.test_orchestration import factory, seed
from backend.tests.test_providers import configuration, response_for
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, ReportVersion, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import reconcile_operation
from round_robin.orchestration.controller import advance_run
from round_robin.providers.http import HTTPProvider
from round_robin.providers.simulated import SimulatedProvider
from round_robin.reports.exports import render_saved_report
from round_robin.reports.read_adapters import read_runtime_report
from round_robin.research.claims import ClaimRejected
from round_robin.worker.tasks import execute_step


@pytest.mark.parametrize("reported", [True, False])
def test_saved_model_provenance_reaches_immutable_report_and_exports(funded_factory, reported):
    served = {name: f"{name}-served-snapshot" for name in PROVIDERS}
    registry = {name: WireAdviser(name, served_model=served[name] if reported else None)
                for name in PROVIDERS}
    _, report, steps = _run_for_report(funded_factory, registry, f"saved_identity_{str(reported).lower()}")
    assert report["recommendation"]["option_id"] == "option_z"
    assert all(adapter.sent for adapter in registry.values())
    with funded_factory.begin() as session:
        for saved in steps:
            step = session.get(Step, saved.id)
            attempt = session.scalar(select(Attempt).where(Attempt.step_id == step.id))
            assert step.result_json == attempt.response_json
            expected = served[step.provider] if reported else None
            for receipt in (step.result_json, attempt.response_json):
                assert receipt["requested_model"] == registry[step.provider].model
                assert receipt["reported_model"] == expected
                assert receipt["reasoning_tokens"] is None
                assert receipt["provider_request_id"] is None
                assert receipt["provider_response_id"] is None
            coverage = next(item for item in report["coverage"]
                            if item["provider"] == step.provider and item["role"] == step.stage)
            assert coverage["provenance"]["requested_model"] == registry[step.provider].model
            assert coverage["provenance"]["reported_model"] == expected
            assert coverage["provenance"]["reasoning_tokens"] is None
            # The saved report has its own immutable provenance snapshot.
            changed = {**step.result_json, "reported_model": "later-source-change"}
            step.result_json = changed
            attempt.response_json = changed
        row = session.get(ReportVersion, report["id"])
        reread = read_runtime_report(session, row)
        assert reread["coverage"] == report["coverage"]
    content, _ = render_saved_report(reread, "json", title="Saved provenance")
    assert json.loads(content)["coverage"] == report["coverage"]
    markdown, _ = render_saved_report(reread, "markdown", title="Saved provenance")
    assert b"Requested model" in markdown and b"Reported model" in markdown
    assert b"later-source-change" not in markdown


@pytest.mark.parametrize("outcome", ["success", "refusal", "fenced", "claim_rejected"])
def test_paid_receipt_provenance_survives_content_outcome(funded_factory, monkeypatch, outcome):
    config = run_configuration(Settings(), "simulated")
    config.update(mode="live", funded=True)
    run_id = seed(funded_factory, config=config)
    with funded_factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked = False
            policy.limit_usd = "10"
            policy.metadata_json = {**policy.metadata_json, "daily_usd": "10", "monthly_usd": "50"}
        run = lock_work_run(session, run_id)
        advance_run(session, run)
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))
    assert step_id
    sends = []
    simulator = SimulatedProvider("openai")

    def send(wire):
        sends.append(wire)
        raw = response_for("openai", simulator.generate(active_request[0]).output.model_dump(mode="json"))
        raw.update(model="openai-served-receipt", id="response_saved_receipt")
        raw["usage"]["output_tokens_details"] = {"reasoning_tokens": 7}
        if outcome == "refusal":
            raw["output"][0]["content"] = [{"type": "refusal", "refusal": "Synthetic refusal"}]
        return httpx.Response(200, headers={"x-request-id": "request_saved_receipt"}, json=raw)

    active_request = []
    http = HTTPProvider("openai", configuration("openai"), transport=httpx.MockTransport(send), api_key="synthetic")

    class Adapter:
        model = http.model

        def conservative_bound(self, request):
            return http.conservative_bound(request)

        def generate(self, request):
            active_request.append(request)
            result = http.generate(request)
            if outcome == "fenced":
                with funded_factory.begin() as session:
                    run = session.get(Run, run_id)
                    run.execution_fence += 1
            return result

    if outcome == "claim_rejected":
        def reject(*args, **kwargs):
            raise ClaimRejected("synthetic_rejected_claim")
        monkeypatch.setattr("round_robin.research.reuse.persist_claims", reject)
    result = execute_step(step_id, session_factory=funded_factory, adapter_registry={"openai": Adapter()})
    assert result["status"] == ("late_result_fenced" if outcome == "fenced" else "persisted")
    assert len(sends) == 1
    with funded_factory() as session:
        step = session.get(Step, step_id)
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
        ledger = session.get(BudgetOperation, attempt.id)
        assert attempt.completed_at and attempt.usage_certainty == "reported"
        assert ledger.status == "settled" and ledger.settled_usd == attempt.settled_usd
        receipt = attempt.response_json
        assert receipt["requested_model"] == http.model
        assert receipt["reported_model"] == "openai-served-receipt"
        assert receipt["reasoning_tokens"] == 7
        assert receipt["provider_request_id"] == attempt.provider_request_id == "request_saved_receipt"
        assert receipt["provider_response_id"] == "response_saved_receipt"
        assert receipt["provider_request_id_source"] == "x-request-id"
        if outcome == "success":
            assert step.result_json == receipt and receipt["output"]["summary"]
        else:
            assert step.result_json is None and "output" not in receipt
            if outcome == "fenced":
                assert receipt["content_discarded"] is True
            else:
                assert receipt["error_code"] == ("refusal" if outcome == "refusal" else "claim_integrity_failed")


@pytest.mark.parametrize("later", ["missing", "different"])
def test_late_usage_receipt_preserves_first_observed_provenance(funded_factory, later):
    config = run_configuration(Settings(), "simulated")
    config.update(mode="live", funded=True)
    run_id = seed(funded_factory, config=config)
    with funded_factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked = False
            policy.limit_usd = "10"
            policy.metadata_json = {**policy.metadata_json, "daily_usd": "10", "monthly_usd": "50"}
        advance_run(session, lock_work_run(session, run_id))
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))
    first = {"requested_model": "simulated-openai-v1", "reported_model": "first-observed-model",
             "reasoning_tokens": 7, "provider_request_id": "first-request-id",
             "provider_response_id": "first-response-id", "provider_request_id_source": "x-request-id"}

    class RacingAdapter(SimulatedProvider):
        def conservative_bound(self, request):
            return Decimal("0.12")

        def generate(self, request):
            result = super().generate(request)
            # A durable non-content receipt won the race, while this worker
            # still has a final price to reconcile for the same authorization.
            with funded_factory.begin() as session:
                attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
                attempt.completed_at = utcnow()
                attempt.status, attempt.usage_certainty = "unknown", "unknown"
                attempt.response_json = {"content_discarded": True, **first}
                attempt.provider_request_id = first["provider_request_id"]
                reconcile_operation(session, attempt.id, None, "unknown")
            return replace(result, simulated=False, cost_usd=Decimal("0.04"),
                requested_model=self.model,
                reported_model="later-model" if later == "different" else None,
                reasoning_tokens=8 if later == "different" else None,
                provider_request_id="later-request" if later == "different" else None,
                provider_response_id="later-response" if later == "different" else None,
                provider_request_id_source="request-id" if later == "different" else None)

    adapter = RacingAdapter("openai")
    outcome = execute_step(step_id, session_factory=funded_factory, adapter_registry={"openai": adapter})
    assert outcome["status"] == "late_usage_reconciled" and adapter.calls == 1
    with funded_factory() as session:
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
        ledger = session.get(BudgetOperation, attempt.id)
        assert attempt.response_json == {"content_discarded": True, **first}
        assert attempt.provider_request_id == first["provider_request_id"]
        assert attempt.usage_certainty == "reported" and attempt.settled_usd == "0.04"
        assert ledger.status == "settled" and ledger.settled_usd == "0.04"
        assert session.get(Step, step_id).result_json is None
