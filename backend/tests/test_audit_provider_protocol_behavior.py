from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
import re
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import event, select

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_evidence_regressions import complete_brief
from backend.tests.test_orchestration import drain, factory, seed
from backend.tests.test_providers import configuration, output, packet, response_for
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import BudgetOperation, Owner, ReportVersion, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import authorize_operation
from round_robin.orchestration.controller import advance_run
from round_robin.orchestration.reporting import build_report
from round_robin.providers.base import ProviderFailure, ProviderOutput, validate_output
from round_robin.providers.http import HTTPProvider
from round_robin.providers.simulated import SimulatedProvider


PROVIDERS = ("openai", "anthropic", "google")


def _adapter(provider, send):
    return HTTPProvider(
        provider, configuration(provider), transport=httpx.MockTransport(send), api_key="synthetic-offline",
    )


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="budget-admission-6")
def test_budget_admission_6(factory, monkeypatch):
    from dataclasses import replace as _live_profile_replace
    from round_robin.orchestration import configuration as _live_profile_configuration
    monkeypatch.setattr(_live_profile_configuration, "settings", _live_profile_replace(_live_profile_configuration.settings, execution_mode="live"))
    monkeypatch.setattr("round_robin.orchestration.configuration.verify_frozen_configuration", lambda run: None)
    config = {**run_configuration(Settings(), "simulated"), "mode": "live", "funded": True}
    run_id = seed(factory, config=config)
    historical = {f"operation_historical_{index}" for index in range(32)}
    with factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked = False
            policy.limit_usd = "10"
            policy.metadata_json = {**policy.metadata_json, "daily_usd": "10", "monthly_usd": "50"}
        session.add(Owner(id="owner_historical"))
        session.flush()
        for identity in historical:
            session.add(BudgetOperation(
                id=identity, owner_id="owner_historical", kind="diagnostic", status="settled",
                reserved_usd="0.50", settled_usd="0.50", authorized_at=utcnow() - timedelta(days=90), metadata_json={},
            ))
        run = lock_work_run(session, run_id)
        advance_run(session, run)
        assert run.status == "running"

    loaded = set()
    with factory.begin() as session:
        run = lock_work_run(session, run_id)

        def record_materialization(_session, row):
            if isinstance(row, BudgetOperation):
                loaded.add(row.id)

        event.listen(session, "loaded_as_persistent", record_materialization)
        try:
            authorized = authorize_operation(session, run, "operation_fresh", "diagnostic", Decimal("0.01"), model_call=False)
        finally:
            event.remove(session, "loaded_as_persistent", record_materialization)
        assert authorized.status == "reserved" and authorized.owner_id == "owner_test"
    if historical <= loaded:
        raise AuditBehaviorFailure(
            "budget-admission-6", "One authorization materialized every unrelated historical settlement",
        )
    assert not historical & loaded


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="prompt-context-engineering-5")
def test_prompt_context_engineering_5():
    acquired = utcnow()
    brief = complete_brief().model_dump(mode="json")
    brief.update(budget=None, deadline=None, hard_requirements=[{
        "id": "requirement_installation", "description": "The supplier must provide installation",
        "metric": "manual", "operator": "manual", "origin": "user_supplied",
    }])
    for option in brief["options"]:
        for component in option["cost_components"]:
            component["source_ref"] = "evidence_cost"
    run = SimpleNamespace(
        id="run_citation", owner_id="owner_citation", input_snapshot=brief,
        created_at=acquired, event_sequence=0,
        configuration={"mode": "live", "resolved_brief": brief, "evidence_prepared": True},
    )
    base = {
        "summary": "The offers should be compared against the installation requirement.",
        "recommendation_option_id": "option_a", "audit_passed": True,
        "critical_defects": [], "dissent": [], "constraints": [],
    }

    def publish(*, include_model_verdict):
        verdict = [{
            "option_id": "option_a", "requirement_id": "requirement_installation", "result": "pass",
            "reason": "The option's quote includes installation.", "basis_refs": ["evidence_installation"],
        }] if include_model_verdict else []
        stages = [("proposal", "openai"), ("proposal", "google"), ("synthesis", "openai"), ("audit", "anthropic")]
        steps = [
            SimpleNamespace(id=f"step_{n}", status="succeeded", error_code=None, stage=stage, provider=provider,
                            result_json={"output": {**base, "constraints": verdict if stage == "synthesis" else []}})
            for n, (stage, provider) in enumerate(stages)
        ]
        return build_report(
            run, steps, status="completed", stop_reason="protocol_complete", report_id="report_citation", version=1,
            evidence=[{"id": "evidence_installation", "verification_status": "user_supplied",
                       "sha256": "e" * 64, "text": "Option A quote: installation services are expressly excluded."},
                      {"id": "evidence_cost", "verification_status": "user_supplied", "sha256": "c" * 64}],
            usage={"simulated": False, "status": "reported", "actual_cost": "0", "conservative_exposure_usd": "0",
                   "unknown_operation_ids": [], "request_count": len(steps)},
            published_at=acquired,
        )

    def selected_verdict(report):
        row = next(item for item in report["comparison"] if item["option_id"] == "option_a")
        return row["constraint_results"][0]

    assert selected_verdict(publish(include_model_verdict=False))["result"] == "unknown"
    claimed = selected_verdict(publish(include_model_verdict=True))
    if claimed["result"] == "pass" and claimed["method"] == "model" and claimed["basis_refs"] == ["evidence_installation"]:
        raise AuditBehaviorFailure(
            "prompt-context-engineering-5", "The saved report published a pass based on a passage that directly contradicted it",
        )
    assert claimed["result"] != "pass"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="prompt-context-engineering-7")
def test_prompt_context_engineering_7():
    observed = []

    def send(wire):
        observed.append(json.loads(wire.content))
        return httpx.Response(200, json=response_for("openai"))

    result = _adapter("openai", send).generate(packet())
    assert result.output.reference_ids == ["evidence_owned"]
    body, = observed
    fields = body["text"]["format"]["schema"]["properties"]
    dissent = fields.get("dissent", {}).get("description", "").lower()
    objections = fields.get("objections", {}).get("description", "").lower()
    instructions = body["instructions"].lower()
    if ("preserve hard requirements, uncertainties, alternatives and dissent" in instructions
            and not dissent and not objections and "non-blocking" not in instructions and "minor" not in instructions):
        raise AuditBehaviorFailure(
            "prompt-context-engineering-7", "The proposal request told advisers to preserve dissent without explaining which field opens an obligation",
        )
    guidance = f"{dissent} {objections} {instructions}"
    assert "dissent" in fields and "objections" in fields
    assert any(meaning in guidance for meaning in ("minor", "nonblocking", "non-blocking", "not a blocker"))
    assert any(meaning in guidance for meaning in ("material objection", "obligation", "requires an answer"))


def _final_snapshot(factory, run_id):
    with factory() as session:
        run = session.get(Run, run_id)
        stages = list(session.scalars(select(Step).where(Step.run_id == run_id)))
        report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id))
        assert report is not None
        return run.stop_reason, stages, report.content


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="real-llm-robustness-8")
def test_real_llm_robustness_8(factory):
    class DiscussionAdviser(SimulatedProvider):
        def generate(self, request):
            if request.stage == "synthesis" and repair_required[0]:
                repair_required[0] = False
                raise ProviderFailure("schema_invalid", retryable=True, diagnostics=({"code": "string_too_short", "path": "summary"},))
            result = super().generate(request)
            content = result.output.model_dump(mode="json")
            reference = next(identity for identity in sorted(request.allowed_reference_ids) if identity.startswith("evidence_"))
            content.update(summary=f"Reviewed the supplier offers at {request.stage}.", reference_ids=[reference],
                           assumptions=[], dissent=[])
            if request.stage == "proposal":
                content["critical_defects"] = [
                    f"{self.provider}: check the supplier's {part} scope." for part in ("delivery", "installation")
                ]
            elif request.stage in {"synthesis", "audit"}:
                for_audit = request.stage == "audit"
                ready_status = "answered_pending_review" if for_audit else "open"
                ready = [obligation for obligation in request.open_objections if obligation["status"] == ready_status]
                content["objection_responses"] = [{
                    "objection_id": obligation["id"], "disposition": "resolved" if for_audit else "answered",
                    "response": "Reviewed the cited offer scope.", "reference_ids": [reference],
                } for obligation in ready[:4]]
                if for_audit:
                    content["audit_passed"] = len(content["objection_responses"]) == len(request.open_objections)
            validated = ProviderOutput.model_validate(content)
            validate_output(validated, request)
            return replace(result, output=validated)

    def meeting(suffix, *, repair):
        repair_required[0] = repair
        run_id = seed(factory, suffix=suffix)
        drain(factory, {provider: DiscussionAdviser(provider) for provider in PROVIDERS})
        return _final_snapshot(factory, run_id)

    repair_required = [False]
    control_reason, control_steps, control_report = meeting("obligations_control", repair=False)
    assert control_reason == "protocol_complete" and any(step.stage_iteration == 1 for step in control_steps)
    assert all(issue["status"] == "resolved" for issue in control_report["issues"])
    reason, steps, report = meeting("obligations_repair", repair=True)
    first_synthesis = next(step for step in steps if step.stage == "synthesis" and step.stage_iteration == 0)
    assert first_synthesis.calls == 2 and first_synthesis.status == "succeeded"
    assert len(report["issues"]) == 6
    remaining = [issue for issue in report["issues"] if issue["status"] == "open"]
    if (reason == "independent_audit_incomplete_or_negative" and remaining
            and not any(step.stage_iteration == 1 for step in steps)):
        raise AuditBehaviorFailure(
            "real-llm-robustness-8", "A successful synthesis repair used the call needed for an independent correction",
        )
    assert reason == "protocol_complete" and not remaining
    assert all(issue["status"] == "resolved" for issue in report["issues"])


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="real-llm-robustness-9")
def test_real_llm_robustness_9(factory):
    syntheses = []

    class RecordSynthesis(SimulatedProvider):
        def generate(self, request):
            if request.stage == "synthesis":
                syntheses.append(request)
            return super().generate(request)

    run_id = seed(factory)
    drain(factory, {provider: RecordSynthesis(provider) for provider in PROVIDERS})
    assert _final_snapshot(factory, run_id)[0] == "protocol_complete"
    request, = syntheses
    sent = []
    decoy = []

    def send(wire):
        body = json.loads(json.loads(wire.content)["input"][0]["content"])
        allowed = body["allowed_reference_ids"]
        group = next((
            item["origin_group"] for item in body["evidence"]
            if re.fullmatch(r"evidence_[0-9a-f]{40}", item.get("origin_group", ""))
            and item["origin_group"] not in allowed
        ), None)
        sent.append(body)
        if len(sent) == 2 and group is not None:
            decoy.append(group)
        ref = decoy[-1] if decoy else next(item["id"] for item in body["evidence"] if item["id"] in allowed)
        content = output()
        content["reference_ids"] = [next(item["id"] for item in body["evidence"] if item["id"] in allowed)]
        content["constraints"] = [{
            "option_id": "option_a", "requirement_id": "requirement_goal", "result": "unknown",
            "reason": "Installation scope still needs confirmation.", "basis_refs": [ref],
        }]
        return httpx.Response(200, json=response_for("openai", content))

    adapter = _adapter("openai", send)
    assert adapter.generate(request).output.constraints[0].basis_refs
    try:
        result = adapter.generate(request)
    except ProviderFailure as error:
        assert len(sent) == 2
        if decoy and error.code == "invalid_reference" and error.retryable:
            raise AuditBehaviorFailure(
                "real-llm-robustness-9", "One non-citable evidence-shaped grouping ID discarded the whole contribution",
            ) from error
        raise
    assert not set(decoy) & {ref for row in result.output.constraints for ref in row.basis_refs}
    assert result.output.recommendation_option_id == "option_a"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="cost-latency-economics-7")
def test_cost_latency_economics_7(factory, monkeypatch):
    clock_offset = [timedelta()]

    def timed_now():
        return utcnow() + clock_offset[0]

    monkeypatch.setattr("round_robin.orchestration.budget.utcnow", timed_now)
    monkeypatch.setattr("round_robin.orchestration.controller.utcnow", timed_now)

    def meeting(suffix, *, latency, preparation):
        clock_offset[0] = timedelta()
        sent = []

        class TimedAdviser(SimulatedProvider):
            def generate(self, request):
                roles = [stage for stage, _ in sent]
                proposal_wave = request.stage == "proposal"
                delay = min(90, latency * 1.15) if proposal_wave else latency
                assert delay <= request.timeout_seconds, (request.stage, delay, request.timeout_seconds)
                if not proposal_wave or request.stage not in roles:
                    clock_offset[0] += timedelta(seconds=delay + 2)
                if request.stage == "intake":
                    clock_offset[0] += timedelta(seconds=preparation)
                sent.append((request.stage, self.provider))
                result = super().generate(request)
                content = result.output.model_dump(mode="json")
                if request.stage == "audit" and roles.count("audit") == 0:
                    content.update(audit_passed=False, critical_defects=["Check whether installation is in scope."])
                elif request.open_objections and request.stage in {"synthesis", "audit"}:
                    reference = next(item["id"] for item in request.evidence if item["id"] in request.allowed_reference_ids)
                    content["objection_responses"] = [{
                        "objection_id": item["id"],
                        "disposition": "resolved" if request.stage == "audit" else "answered",
                        "response": "Checked the installation scope against the cited quote.",
                        "reference_ids": [reference],
                    } for item in request.open_objections]
                updated = ProviderOutput.model_validate(content)
                validate_output(updated, request)
                return replace(result, output=updated)

        run_id = seed(factory, suffix=suffix)
        drain(factory, {provider: TimedAdviser(provider) for provider in PROVIDERS})
        reason, steps, report = _final_snapshot(factory, run_id)
        return reason, steps, report, sent

    healthy_reason, _, healthy_report, healthy_sends = meeting("clock_control", latency=15, preparation=0)
    assert healthy_reason == "protocol_complete" and healthy_report["assessment"]["audit_succeeded"]
    assert sum(stage == "audit" for stage, _ in healthy_sends) == 2

    reason, steps, report, sent = meeting("clock_slow", latency=79, preparation=70)
    first_audit = next(step for step in steps if step.stage == "audit")
    assert first_audit.status == "succeeded" and first_audit.result_json["output"]["audit_passed"] is False
    if (reason == "independent_audit_incomplete_or_negative" and sum(stage == "audit" for stage, _ in sent) == 1
            and not any(step.stage_iteration == 1 for step in steps)):
        raise AuditBehaviorFailure(
            "cost-latency-economics-7", "The fixed time reserve blocked a feasible correction after a negative audit",
        )
    assert reason == "protocol_complete" and report["assessment"]["audit_succeeded"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="cost-latency-economics-8")
def test_cost_latency_economics_8():
    requests = []
    passage = "Synthetic installation assumptions and hourly support coverage. " * 24

    def send(wire):
        requests.append(json.loads(wire.content))
        content = {**output(), "audit_passed": True if len(requests) == 2 else None}
        return httpx.Response(200, json=response_for("anthropic", content))

    adapter = _adapter("anthropic", send)
    for stage in ("proposal", "audit"):
        request = replace(packet(stage), evidence=[{"id": "evidence_owned", "text": passage}])
        assert adapter.generate(request).output.reference_ids == ["evidence_owned"]
    proposal, audit = requests
    sent = [json.dumps(body) for body in requests]
    assert all(passage in body for body in sent)
    if (all("cache_control" not in body for body in sent)
            and isinstance(proposal["system"], str) and isinstance(audit["system"], str)
            and proposal["system"] != audit["system"]):
        raise AuditBehaviorFailure(
            "cost-latency-economics-8", "The same frozen supplier passage was sent at two stages without cache control",
        )
    assert all("cache_control" in body for body in sent)
