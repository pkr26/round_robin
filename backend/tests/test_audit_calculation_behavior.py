from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_evidence_regressions import complete_brief
from round_robin.orchestration.reporting import build_report
from round_robin.research.calculator import CalculationError, lifecycle_total
from round_robin.research.discussion import assessment_target
from round_robin.schemas.briefs import CostComponent, DraftBrief
from round_robin.schemas.discussion import ScopedAssessment


PUBLISHED = datetime(2026, 11, 29, 18, tzinfo=timezone.utc)
SETUP_REQUIREMENT = "requirement_setup"
EVIDENCE = [
    {"id": "evidence_cost", "verification_status": "user_supplied", "sha256": "a" * 64},
    {"id": "evidence_offer", "verification_status": "not_checked", "sha256": "b" * 64},
    {"id": "evidence_owner_call", "verification_status": "user_supplied", "sha256": "c" * 64},
]


def _compared_brief():
    brief = complete_brief().model_dump(mode="json")
    brief.update(budget=None, deadline=None, hard_requirements=[{
        "id": SETUP_REQUIREMENT, "description": "An on-site installer is available for setup",
        "metric": "manual", "operator": "manual", "origin": "user_supplied",
    }])
    for option in brief["options"]:
        for component in option["cost_components"]:
            component["source_ref"] = "evidence_cost"
    return brief


def _publish(brief, *, synthesis, audit, chosen="option_a", owner_verdicts=None, audit_approved=True):
    run = SimpleNamespace(
        id="run_calculation_audit", owner_id="owner_calculation_audit", input_snapshot=brief,
        created_at=PUBLISHED, event_sequence=0,
        configuration={"mode": "live", "resolved_brief": brief, "evidence_prepared": True},
    )

    def saved_step(identity, stage, provider, verdicts, *, approved=True):
        return SimpleNamespace(
            id=identity, stage=stage, provider=provider, status="succeeded", error_code=None,
            result_json={"output": {
                "summary": "The current supplier offers were compared.",
                "recommendation_option_id": chosen,
                "constraints": [{
                    "option_id": option, "requirement_id": SETUP_REQUIREMENT, "result": verdict,
                    "reason": f"The cited offer provides a {verdict} assessment.", "basis_refs": ["evidence_offer"],
                } for option, verdict in verdicts.items()],
                "audit_passed": approved, "critical_defects": [] if approved else [
                    "The synthesis misinterpreted the supplier's installation commitment.",
                ],
                "dissent": [],
            }},
        )

    steps = [
        saved_step("proposal_one", "proposal", "openai", {}),
        saved_step("proposal_two", "proposal", "google", {}),
        saved_step("synthesis_one", "synthesis", "openai", synthesis),
    ]
    if audit is not None:
        steps.append(saved_step("audit_one", "audit", "anthropic", audit, approved=audit_approved))
    if owner_verdicts is not None:
        evidence_hashes = {entry["id"]: entry["sha256"] for entry in EVIDENCE}
        receipts = []
        for option_id, verdict in owner_verdicts.items():
            for target_type, requirement_id, reference, result in (
                ("option_costs", None, "evidence_cost", "supported"),
                ("requirement", SETUP_REQUIREMENT, "evidence_owner_call", verdict),
            ):
                receipts.append(ScopedAssessment(
                    id=f"assessment_{len(receipts)}", target_type=target_type, option_id=option_id,
                    requirement_id=requirement_id, target_hash=assessment_target(run, target_type, option_id, requirement_id),
                    reference_ids=[reference], evidence_hashes={reference: evidence_hashes[reference]},
                    result=result, attestation="I called the supplier and verified this exact scope.",
                    actor_id=run.owner_id, run_id=run.id, recorded_at=PUBLISHED,
                ).model_dump(mode="json"))
        run.configuration["evidence_assessments"] = receipts

    usage = {
        "simulated": False, "status": "reported", "actual_cost": "0", "conservative_exposure_usd": "0",
        "unknown_operation_ids": [], "request_count": len(steps),
    }
    reviewed = audit is not None and audit_approved
    return build_report(
        run, steps, status="completed" if reviewed else "completed_with_limitations",
        stop_reason="protocol_complete" if reviewed else "audit_unavailable",
        report_id="report_calculation_audit", version=1, usage=usage, evidence=EVIDENCE, published_at=PUBLISHED,
    )


def _recommendation(report):
    return (report["recommendation"] or {}).get("option_id")


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="calculation-readiness-2")
def test_calculation_readiness_2():
    brief = _compared_brief()
    failed = {option["id"]: "fail" for option in brief["options"]}
    audited = _publish(brief, synthesis=failed, audit=failed, chosen=None)
    assert audited["assessment"]["audit_succeeded"]
    assert audited["readiness"] == "no_feasible_option"

    unaudited = _publish(brief, synthesis=failed, audit=None, chosen=None)
    rejected_in_prose = _publish(brief, synthesis=failed, audit={}, chosen=None, audit_approved=False)
    observed = []
    for report in (unaudited, rejected_in_prose):
        assert not report["assessment"]["audit_succeeded"]
        assert len(report["assessment"]["proposal_providers"]) == 2
        assert _recommendation(report) is None
        if report["readiness"] == "no_feasible_option":
            assert all(row["constraint_results"][0]["method"] == "model" for row in report["comparison"])
            observed.append(report["assessment"]["auditor"])
        else:
            assert report["readiness"] == "insufficient_evidence"
    if observed:
        raise AuditBehaviorFailure(
            "calculation-readiness-2", "The saved report declared every option infeasible without an affirmative audit",
        )


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="calculation-readiness-3")
def test_calculation_readiness_3():
    brief = _compared_brief()
    model_verdicts = {option["id"]: "pass" for option in brief["options"]}
    baseline = _publish(brief, synthesis=model_verdicts, audit=model_verdicts, owner_verdicts=model_verdicts)
    assert _recommendation(baseline) == "option_a"
    report = _publish(
        brief, synthesis=model_verdicts, audit=model_verdicts,
        owner_verdicts={**model_verdicts, "option_a": "fail"},
    )
    assert any(
        receipt["target_type"] == "requirement" and receipt["option_id"] == "option_a" and receipt["result"] == "fail"
        for receipt in report["evidence_assessments"]
    )
    selected = next(option for option in report["comparison"] if option["option_id"] == "option_a")
    verdict = selected["constraint_results"][0]
    if _recommendation(report) == "option_a" and verdict["result"] == "unknown" and verdict["disputed"]:
        raise AuditBehaviorFailure(
            "calculation-readiness-3", "The saved recommendation kept the option whose hard requirement the owner failed",
        )
    assert _recommendation(report) != "option_a"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="calculation-readiness-4")
def test_calculation_readiness_4():
    brief = _compared_brief()
    brief.update(budget="3000", hard_requirements=[{
        "id": "requirement_budget", "description": "Total cost within budget",
        "metric": "total_cost", "operator": "lte", "origin": "user_supplied", "threshold": "3000",
    }])
    for option in brief["options"]:
        for component in option["cost_components"]:
            amount = "5000" if option["role"] == "candidate" and component["kind"] == "upfront" else "0"
            component.update(amount=amount, unknown_reason=None)
    complete = _publish(brief, synthesis={}, audit={})
    assert _recommendation(complete) != "option_a"
    rows = {row["option_id"]: row for row in complete["comparison"]}
    assert rows["option_a"]["constraint_results"][0]["result"] == "fail"
    status_quo = next(row for row in rows.values() if row["role"] == "status_quo")
    assert status_quo["constraint_results"][0]["result"] == "pass"

    uncertain = deepcopy(brief)
    uncertain["options"][0]["cost_components"].append({
        "id": "cost_trade_in_credit", "label": "Trade-in credit", "kind": "discount", "amount": None,
        "unknown_reason": "The trade-in credit has not been quoted.", "source_ref": "evidence_cost",
        "frequency": "once", "currency": "USD",
    })
    uncertain_report = _publish(uncertain, synthesis={}, audit={})
    uncertain_candidate = next(row for row in uncertain_report["comparison"] if row["option_id"] == "option_a")
    assert uncertain_candidate["constraint_results"][0]["result"] == "unknown"

    incomplete = deepcopy(brief)
    installation = next(
        component for component in incomplete["options"][0]["cost_components"] if component["kind"] == "installation"
    )
    installation.update(amount=None, status="included", unknown_reason="Installation has not been quoted.")
    report = _publish(incomplete, synthesis={}, audit={})
    candidate = next(option for option in report["comparison"] if option["option_id"] == "option_a")
    assert candidate["known_subtotal"] == "5000.00" and candidate["total"] is None
    verdict = candidate["constraint_results"][0]
    if verdict["result"] == "unknown" and _recommendation(report) == "option_a":
        raise AuditBehaviorFailure(
            "calculation-readiness-4", "An unquoted nonnegative charge kept a provably over-budget offer eligible",
        )
    assert verdict["result"] == "fail" and verdict["basis_refs"] == [candidate["calculation_id"]]
    assert _recommendation(report) != "option_a"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="calculation-readiness-7")
def test_calculation_readiness_7():
    base = _compared_brief()
    option = DraftBrief.model_validate(base).options[0]
    option = option.model_copy(update={"cost_components": []})
    subscription = {
        "id": "cost_subscription", "label": "Twelve-month subscription", "kind": "recurring",
        "amount": "50", "currency": "USD", "frequency": "monthly", "source_ref": "evidence_cost",
    }

    def total(component):
        described = option.model_copy(update={"cost_components": [component]})
        return lifecycle_total(described, 12, "USD", calculation_id="calc_subscription", as_of=PUBLISHED.date())

    assert Decimal(total(CostComponent.model_validate({**subscription, "quantity": "1", "unit": "item"})).output) == 600
    try:
        term = CostComponent.model_validate({**subscription, "quantity": "12", "unit": "month"})
        calculated = total(term)
    except ValidationError as error:
        assert all(
            violation["loc"] in {("unit",), ("quantity",), ()}
            and ("month" in violation["msg"].lower() or "term" in violation["msg"].lower())
            for violation in error.errors()
        )
        return
    except CalculationError as error:
        assert "month" in str(error).lower() or "term" in str(error).lower()
        return
    if calculated.output == "7200.00":
        raise AuditBehaviorFailure(
            "calculation-readiness-7", "A twelve-month term was multiplied by the twelve-month horizon again",
        )
    assert Decimal(calculated.output) == 600


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="calculation-readiness-8")
def test_calculation_readiness_8():
    brief = _compared_brief()
    brief["options"] = brief["options"][:2]
    verdicts = {"option_a": "pass", "option_b": "pass"}
    shared_scope = _publish(brief, synthesis=verdicts, audit=verdicts, owner_verdicts=verdicts)
    control = shared_scope["decision_insights"]
    assert control["cost_frontier_option_ids"] == ["option_a"] and control["dominated_option_ids"] == ["option_b"]
    assert control["cost_comparison_blocker"] is None

    verdicts["option_b"] = "not_applicable"
    different_scope = _publish(brief, synthesis=verdicts, audit=verdicts, owner_verdicts=verdicts)
    assert different_scope["readiness"] == shared_scope["readiness"]
    assert different_scope["comparison"][1]["constraint_results"][0]["result"] == "not_applicable"
    ranking = different_scope["decision_insights"]
    if (ranking["cost_comparison_blocker"] == "different_applicability"
            and ranking["cost_frontier_option_ids"] == ["option_a", "option_b"] and not ranking["dominated_option_ids"]):
        raise AuditBehaviorFailure(
            "calculation-readiness-8", "An inapplicable installation requirement blocked ranking otherwise comparable costs",
        )
    assert ranking["cost_comparison_blocker"] is None
    assert ranking["cost_frontier_option_ids"] == ["option_a"] and ranking["dominated_option_ids"] == ["option_b"]
