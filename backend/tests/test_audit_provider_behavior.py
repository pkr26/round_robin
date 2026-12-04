from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_orchestration import drain, factory, seed
from backend.tests.test_providers import configuration, output, packet, response_for
from backend.tests.test_simulated_comparable_choices import quoted_brief
from round_robin.api.preflight import run_configuration
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, ReportVersion, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.fixtures import sample_brief
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import BudgetDenied, authorize_operation, reconcile_operation
from round_robin.orchestration.controller import advance_run, resolved_brief
from round_robin.providers.base import ProviderFailure
from round_robin.providers.http import HTTPProvider
from round_robin.providers.simulated import SimulatedProvider

PROVIDERS = ("openai", "anthropic", "google")
INSTALLATION_QUESTION = "Can the supplier confirm installation in writing?"


def _adapter(provider, send, config=None):
    return HTTPProvider(
        provider, config or configuration(provider), api_key="synthetic-transport-key",
        transport=httpx.MockTransport(send),
    )


@pytest.mark.audit_case("prompt-context-engineering-12")
def test_prompt_context_engineering_12():
    misclassified = []
    for provider in PROVIDERS:
        fixture = response_for(provider)
        sent = []

        def send(request):
            sent.append(request)
            return httpx.Response(200, json=fixture)

        adapter = _adapter(provider, send)
        assert adapter.generate(packet()).output.recommendation_option_id == "option_a"
        if provider == "google":
            fixture["candidates"] = [{"finishReason": "SPII"}]
        elif provider == "openai":
            fixture.update(status="incomplete", incomplete_details={"reason": "content_filter"}, output=[])
        else:
            fixture.update(stop_reason="model_context_window_exceeded", content=[])
        with pytest.raises(ProviderFailure) as failure:
            adapter.generate(packet())
        assert len(sent) == 2
        classification = (failure.value.code, failure.value.retryable)
        if classification == ("truncated", True):
            misclassified.append(provider)
        elif provider == "anthropic":
            assert failure.value.code in {"context_overflow", "context_limit"}
        else:
            assert classification == ("refusal", False)
    if misclassified:
        raise AuditBehaviorFailure(
            "prompt-context-engineering-12",
            f"Safety and context stops were classified as retryable truncation for {misclassified}",
        )


@pytest.mark.audit_case("real-llm-robustness-1")
def test_real_llm_robustness_1(monkeypatch):
    brief, _ = resolved_brief(sample_brief().model_dump(mode="json"))
    reference = "evidence_" + "a" * 48
    response = output()
    response["reference_ids"] = [reference]
    cells = [
        {"option_id": option["id"], "requirement_id": requirement["id"], "result": "unknown",
         "reason": "Confirm scope.", "basis_refs": [reference]}
        for option in brief["options"]
        for requirement in brief["hard_requirements"]
        if requirement["metric"] != "total_cost"
    ]
    assert len(cells) == 6
    response["constraints"] = cells
    request = replace(
        packet(), brief=brief, max_output_tokens=3072, allowed_reference_ids=frozenset({reference}),
    )
    sent = []

    def send(wire):
        sent.append(wire)
        return httpx.Response(200, json=response_for("openai", response))

    adapter = _adapter("openai", send)
    assert len(adapter.generate(request).output.constraints) == len(cells)
    for cell in cells:
        cell["reason"] = (
            "The supplied offer describes installation and delivery, but the written commitment "
            "does not establish that both services meet the owner's requirement."
        )
    response["objections"] = [{
        "alias": "new_objection_1", "concern": "Confirm the supplier's installation deadline in writing.",
        "severity": "material", "option_id": cells[0]["option_id"], "reference_ids": [reference],
    }]
    # Historical runs retain their original envelope; the accepted opt-in
    # configuration governs the experimental path, including after restart.
    with pytest.raises(ProviderFailure) as legacy:
        adapter.generate(request)
    assert legacy.value.code == "schema_invalid"
    assert legacy.value.cost_usd == Decimal("0.0007")
    assert any(item["code"] == "contribution_context_envelope" for item in legacy.value.diagnostics)
    monkeypatch.setenv("ROUND_ROBIN_REAL_MODEL_V0", "1")
    configured = run_configuration(Settings(), "simulated")
    policy = {"real_model_policy": configured["real_model_policy"]} if configured.get("real_model_policy") else {}
    request = replace(request, **policy)
    adapter = _adapter("openai", send, {**configuration("openai"), **policy})
    try:
        accepted = adapter.generate(request)
    except ProviderFailure as error:
        assert len(sent) == 3 and error.cost_usd == Decimal("0.0007")
        if error.code == "schema_invalid" and any(
            diagnostic["code"] == "contribution_context_envelope" for diagnostic in error.diagnostics
        ):
            raise AuditBehaviorFailure(
                "real-llm-robustness-1", "A paid, cited full-coverage proposal exceeded the downstream footprint",
            ) from error
        raise
    assert len(sent) == 3 and accepted.cost_usd == Decimal("0.0007")
    assert accepted.output.constraints == [type(accepted.output.constraints[0]).model_validate(cell) for cell in cells]
    assert len(accepted.output.objections) == 1
    assert accepted.output.objections[0].concern == response["objections"][0]["concern"]


class WireAdviser:
    def __init__(self, provider, *, config=None, synthesis_fault=None, served_model=None):
        self.provider = provider
        self.config = config or configuration(provider)
        self.synthesis_fault = synthesis_fault
        self.served_model = served_model
        self.model = self.config["models"][provider]
        self.sent = []
        self.simulator = SimulatedProvider(provider)

    def conservative_bound(self, request):
        def reject_send(_):
            pytest.fail("Computing an authorization bound must not send a request")

        return _adapter(self.provider, reject_send, self.config).conservative_bound(request)

    def generate(self, request):
        def send(wire):
            self.sent.append(request.stage)
            if request.stage == "synthesis" and self.synthesis_fault == "rate_limit":
                return httpx.Response(429, headers={"Retry-After": "0"})
            content = self.simulator.generate(request).output.model_dump(mode="json")
            if request.stage == "synthesis" and self.synthesis_fault == "question":
                content["questions"] = [INSTALLATION_QUESTION]
            response = response_for(self.provider, content)
            if self.served_model is not None:
                field = "modelVersion" if self.provider == "google" else "model"
                response[field] = self.served_model
            return httpx.Response(200, json=response)

        return _adapter(self.provider, send, self.config).generate(request)


@pytest.fixture
def funded_factory(factory, monkeypatch):
    monkeypatch.setattr("round_robin.orchestration.configuration.verify_frozen_configuration", lambda run: None)
    return factory


def _run_for_report(factory, registry, suffix, *, config=None):
    brief = quoted_brief("option_z", True, ("100", "101", "200"), False)
    config = config or {**run_configuration(Settings(), "simulated"), "mode": "live", "funded": True}
    run_id = seed(factory, brief=brief, suffix=suffix, config=config)
    with factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked = False
            policy.limit_usd = "10"
            policy.metadata_json = {**policy.metadata_json, "daily_usd": "10", "monthly_usd": "50"}
    drain(factory, registry)
    with factory() as session:
        run = session.get(Run, run_id)
        report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id))
        steps = list(session.scalars(select(Step).where(Step.run_id == run_id)))
        assert report is not None
        return run.stop_reason, report.content, steps


@pytest.mark.audit_case("real-llm-robustness-4")
def test_real_llm_robustness_4(funded_factory, monkeypatch):
    monkeypatch.delenv("ROUND_ROBIN_REAL_MODEL_V0", raising=False)
    baseline = {provider: WireAdviser(provider) for provider in PROVIDERS}
    _, healthy_report, _ = _run_for_report(funded_factory, baseline, "baseline_question")
    assert healthy_report["recommendation"]["option_id"] == "option_z"
    legacy = {
        provider: WireAdviser(provider, synthesis_fault="question" if provider == "openai" else None)
        for provider in PROVIDERS
    }
    legacy_stop, legacy_report, legacy_steps = _run_for_report(funded_factory, legacy, "legacy_question")
    legacy_synthesis = next(step for step in legacy_steps if step.stage == "synthesis")
    assert legacy_stop == "synthesis_unavailable" and legacy_report["recommendation"] is None
    assert legacy_synthesis.error_code == "unexpected_clarification"
    assert legacy["openai"].sent.count("synthesis") == 1

    configured = run_configuration(Settings(real_model_v0=True), "simulated")
    policy = {key: configured[key] for key in ("real_model_policy", "advisory_policy") if key in configured}
    registry = {
        provider: WireAdviser(provider, config={**configuration(provider), **policy},
                              synthesis_fault="question" if provider == "openai" else None)
        for provider in PROVIDERS
    }
    stop_reason, report, steps = _run_for_report(
        funded_factory, registry, "question", config={**configured, "mode": "live", "funded": True},
    )
    synthesis = next(step for step in steps if step.stage == "synthesis")
    if stop_reason == "synthesis_unavailable" and report["recommendation"] is None:
        raise AuditBehaviorFailure(
            "real-llm-robustness-4", "One advisory question discarded an otherwise valid synthesis",
        )
    assert report["recommendation"] == healthy_report["recommendation"]
    assert any(item["question"] == INSTALLATION_QUESTION for item in report["next_evidence"])
    assert synthesis.status == "succeeded" and synthesis.calls == 1
    assert sum(adviser.sent.count("synthesis") for adviser in registry.values()) == 1
    with funded_factory() as session:
        receipts = list(session.scalars(select(Attempt).where(Attempt.step_id == synthesis.id)))
        assert len(receipts) == 1 and Decimal(receipts[0].settled_usd) == Decimal("0.0007")
        assert receipts[0].configuration.get("advisory_policy") == policy.get("advisory_policy")
        run = session.get(Run, synthesis.run_id)
        healthy_run = session.get(Run, "run_baseline_question")
        assert run.input_snapshot == healthy_run.input_snapshot
        expected_brief, _ = resolved_brief(run.input_snapshot)
        for option in expected_brief["options"]:
            for component in option["cost_components"]:
                component["source_ref"] = run.configuration["source_aliases"][component["source_ref"]]
        assert run.configuration["resolved_brief"] == expected_brief


@pytest.mark.audit_case("real-llm-robustness-5")
def test_real_llm_robustness_5(funded_factory, monkeypatch):
    monkeypatch.delenv("ROUND_ROBIN_REAL_MODEL_V0", raising=False)
    legacy_config = {**run_configuration(Settings(), "simulated"), "mode": "live", "funded": True}
    assert "final_role_policy" not in legacy_config
    # Enabling the setting later must preserve the outage witness for a saved
    # legacy configuration, including its same-provider second synthesis call.
    monkeypatch.setenv("ROUND_ROBIN_REAL_MODEL_V0", "1")
    legacy = {
        provider: WireAdviser(provider, synthesis_fault="rate_limit" if provider == "openai" else None)
        for provider in PROVIDERS
    }
    legacy_stop, legacy_report, legacy_steps = _run_for_report(
        funded_factory, legacy, "legacy_rate_limit", config=legacy_config,
    )
    assert all("proposal" in adviser.sent for adviser in legacy.values())
    assert legacy["openai"].sent.count("synthesis") == 2
    assert not any("synthesis" in legacy[provider].sent for provider in ("anthropic", "google"))
    assert legacy_stop == "synthesis_unavailable" and legacy_report["recommendation"] is None
    assert not any("audit" in adviser.sent for adviser in legacy.values())
    assert sum(step.calls for step in legacy_steps if step.stage == "synthesis") == 2

    configured = run_configuration(Settings(), "simulated")
    policy = {key: configured[key] for key in ("real_model_policy", "advisory_policy")}
    policy["final_role_policy"] = configured.get("final_role_policy", "real-model-v0-final-role-failover-v1")
    registry = {
        provider: WireAdviser(provider, config={**configuration(provider), **policy},
                              synthesis_fault="rate_limit" if provider == "openai" else None)
        for provider in PROVIDERS
    }
    stop_reason, report, steps = _run_for_report(
        funded_factory, registry, "rate_limit", config={**configured, **policy, "mode": "live", "funded": True},
    )
    assert all("proposal" in adviser.sent for adviser in registry.values())
    synthesis_sends = [provider for provider, adviser in registry.items() for stage in adviser.sent if stage == "synthesis"]
    assert len(synthesis_sends) <= 2
    if (synthesis_sends == ["openai", "openai"] and stop_reason == "synthesis_unavailable"
            and report["recommendation"] is None):
        raise AuditBehaviorFailure(
            "real-llm-robustness-5", "A second paid synthesis request went to the same rate-limited provider",
        )
    assert len(synthesis_sends) == 2 and "openai" in synthesis_sends
    assert len(set(synthesis_sends)) == 2 and report["recommendation"]["option_id"] == "option_z"
    synthesis = next(step for step in steps if step.stage == "synthesis" and step.status == "succeeded")
    audit = next(step for step in steps if step.stage == "audit" and step.status == "succeeded")
    assert synthesis.calls == 2 and audit.calls == 1
    assert synthesis.result_json["actual_provider"] == synthesis.provider
    assert audit.result_json["actual_provider"] == audit.provider
    assert synthesis.provider != audit.provider and report["assessment"]["audit_succeeded"]
    for stage, round_number, role_slot_id in {(step.stage, step.round, step.role_slot_id) for step in steps}:
        logical = [step for step in steps if (step.stage, step.round, step.role_slot_id) == (stage, round_number, role_slot_id)]
        assert sum(step.calls for step in logical) <= 2
        assert sum(step.infrastructure_claims for step in logical) <= 3
    with funded_factory() as session:
        receipts = list(session.scalars(select(Attempt).where(Attempt.run_id == synthesis.run_id)))
        synthesis_receipts = [receipt for receipt in receipts if receipt.step_id == synthesis.id]
        audit_receipts = [receipt for receipt in receipts if receipt.step_id == audit.id]
        assert len(synthesis_receipts) == 2 and {receipt.provider for receipt in synthesis_receipts} == set(synthesis_sends)
        assert len(audit_receipts) == 1 and audit_receipts[0].status == "succeeded"
        assert audit_receipts[0].provider == audit.provider
        assert len(receipts) == sum(step.calls for step in steps) == 7
        assert len(list(session.scalars(select(BudgetOperation).where(
            BudgetOperation.run_id == synthesis.run_id, BudgetOperation.kind == "model",
        )))) == 7
        run = session.get(Run, synthesis.run_id)
        assert {key: run.configuration[key] for key in policy} == policy
    assert configured.get("final_role_policy") == "real-model-v0-final-role-failover-v1"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="prior-audit-recheck-b-3")
def test_prior_audit_recheck_b_3(funded_factory):
    served = {provider: f"{provider}-concrete-snapshot" for provider in PROVIDERS}
    registry = {provider: WireAdviser(provider, served_model=served[provider]) for provider in PROVIDERS}
    _, report, steps = _run_for_report(funded_factory, registry, "model_identity")
    assert report["recommendation"]["option_id"] == "option_z"
    assert all(adviser.sent for adviser in registry.values())
    unattributed = []
    with funded_factory() as session:
        for step in steps:
            receipt = session.scalar(select(Attempt).where(Attempt.step_id == step.id))
            assert step.result_json is not None and receipt is not None
            assert step.result_json["actual_provider"] == step.provider
            alias = registry[step.provider].model
            for recorded in (step.result_json, receipt.response_json):
                assert recorded.get("requested_model", alias) == alias
                model = recorded.get("reported_model", recorded.get("actual_model"))
                if model == alias:
                    unattributed.append(step.provider)
                else:
                    assert model == served[step.provider]
    if unattributed:
        raise AuditBehaviorFailure(
            "prior-audit-recheck-b-3",
            f"Persisted results retained the configured alias without the reported model for {sorted(set(unattributed))}",
        )


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="budget-admission-1")
def test_budget_admission_1(factory, monkeypatch):
    monkeypatch.setattr("round_robin.orchestration.configuration.verify_frozen_configuration", lambda run: None)
    config = {**run_configuration(Settings(), "simulated"), "mode": "live", "funded": True}
    prior_id = seed(factory, config=config, suffix="prior_window")
    with factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked = False
            policy.limit_usd = "0.60"
            policy.metadata_json = {**policy.metadata_json, "daily_usd": "0.60", "monthly_usd": "1.00"}
        prior = lock_work_run(session, prior_id)
        advance_run(session, prior)
        intake = session.scalar(select(Step).where(Step.run_id == prior_id, Step.stage == "intake"))
        assert intake is not None
        operation = authorize_operation(session, prior, "earlier_unknown", "model", "0.20", step=intake)
        reconcile_operation(session, operation.id, None)
        operation.authorized_at = utcnow() - timedelta(days=2)
    drain(factory, {provider: SimulatedProvider(provider) for provider in PROVIDERS})
    with factory() as session:
        assert session.get(Run, prior_id).status == "completed"
    run_id = seed(factory, config=config, suffix="new_window")
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        advance_run(session, run)
        intake = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "intake"))
        assert intake is not None
        try:
            authorize_operation(session, run, "current_intake", "model", "0.05", step=intake)
        except BudgetDenied as error:
            prior_operation = session.get(BudgetOperation, "earlier_unknown")
            assert prior_operation.status == "unknown"
            assert session.get(BudgetOperation, "current_intake") is None
            if str(error) in {"deployment_daily_budget_exhausted", "owner_daily_budget_exhausted"}:
                raise AuditBehaviorFailure(
                    "budget-admission-1", "An earlier period's unresolved charge exhausted a fresh daily budget",
                ) from error
            raise
        assert session.get(BudgetOperation, "current_intake").status == "reserved"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="cost-latency-economics-1")
def test_cost_latency_economics_1(tmp_path, monkeypatch):
    config_path = tmp_path / "operator-providers.json"
    now = utcnow()
    prices = {provider: ("2", "10") for provider in PROVIDERS}
    prices["anthropic"] = ("4", "20")
    config_path.write_text(json.dumps({
        "version": "synthetic-live",
        "prompt_version": "synthetic-live",
        "funded": True,
        "models": {provider: f"{provider}-operator-model" for provider in PROVIDERS},
        "pricing": {
            provider: {
                "version": "synthetic-price", "input_usd_per_million": inputs, "output_usd_per_million": outputs,
                "billable_output_bound_tokens": 4096, "reasoning_exposure_bounded": True,
                "effective_date": now.date().isoformat(),
            }
            for provider, (inputs, outputs) in prices.items()
        },
        "capabilities": {
            provider: {
                "structured_text": True, "context_window_tokens": 400_000,
                "verified_at": now.isoformat(), "evidence_version": "offline",
            }
            for provider in PROVIDERS
        },
        "aggregate_funding": {
            "deployment_daily_usd": "10", "deployment_monthly_usd": "50",
            "owner_daily_usd": "10", "owner_monthly_usd": "50",
        },
        "anthropic_api_version": "2026-10-21",
        "expires_at": (now + timedelta(days=1)).isoformat(),
        "limits": {},
        "finish_policy": {},
        "fallbacks": {stage: list(PROVIDERS) for stage in ("intake", "synthesis", "audit")},
    }), encoding="utf-8")
    monkeypatch.setenv("ROUND_ROBIN_PROVIDER_CONFIG_FILE", str(config_path))
    monkeypatch.setenv("ROUND_ROBIN_PAID_ACCESS", "1")
    monkeypatch.setenv("ROUND_ROBIN_ARTIFACT_DIRECTORY", str(tmp_path / "artifacts"))
    settings = Settings()
    monkeypatch.setattr("round_robin.orchestration.configuration.settings", settings)
    app = create_app(f"sqlite:///{tmp_path / 'finish-reserve.sqlite'}", settings=settings, initialize=True)
    db = app.state.session_factory
    with TestClient(app) as client:
        meeting = client.post("/api/meetings", json={
            "command_id": str(uuid4()), "brief": sample_brief().model_dump(mode="json"),
        })
        assert meeting.status_code in {200, 201}, meeting.text
        with db.begin() as session:
            assert meeting.json()["draft_revision"] == 1
            for policy in lock_policies(session, "owner_local"):
                policy.spending_locked = False
                policy.limit_usd = "10"
                policy.metadata_json = {
                    **policy.metadata_json, "daily_usd": "10", "monthly_usd": "50",
                    "deployment_epoch": settings.deployment_epoch,
                }
        command_url = f"/api/meetings/{meeting.json()['id']}"
        quote = client.post(f"{command_url}/preflight", json={
            "command_id": str(uuid4()), "expected_draft_revision": 1, "mode": "live",
        })
        assert quote.status_code == 200, quote.text
        started = client.post(f"{command_url}/runs", json={
            "command_id": str(uuid4()), "preflight_id": quote.json()["id"], "expected_draft_revision": 1,
        })
    if started.status_code == 409:
        assert "finish_money_reserve" in started.text, started.text
        with db() as session:
            assert session.scalar(select(BudgetOperation.id)) is None
        return
    assert started.status_code == 202, started.text
    run_id = started.json()["id"]
    with db() as session:
        run_config = session.get(Run, run_id).configuration
    registry = {provider: WireAdviser(provider, config=run_config) for provider in PROVIDERS}
    drain(db, registry)
    with db() as session:
        run = session.get(Run, run_id)
        report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id))
        assert report is not None
        if run.stop_reason == "finish_money_reserve":
            assert not report.content["assessment"]["audit_succeeded"]
            assert "synthesis" in registry["openai"].sent
            assert not any("audit" in adviser.sent for adviser in registry.values())
            spend = sum(
                Decimal(amount) for amount in session.scalars(
                    select(BudgetOperation.settled_usd).where(
                        BudgetOperation.run_id == run_id, BudgetOperation.kind == "model",
                    ),
                )
            )
            assert spend > 0
            raise AuditBehaviorFailure(
                "cost-latency-economics-1", "Start allowed paid work before the mandatory audit failed its reserve",
            )
        steps = session.scalars(select(Step).where(Step.run_id == run_id))
        assert report.content["assessment"]["audit_succeeded"], (
            run.stop_reason, [(step.stage, step.status, step.error_code) for step in steps],
        )
