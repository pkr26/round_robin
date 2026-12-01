from decimal import Decimal

import pytest

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_audit_calculation_behavior import _compared_brief, _publish, _recommendation
from backend.tests.test_api import application, client
from backend.tests.test_decisive_report import component, offers, publish


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="gap-decision-quality-1")
def test_gap_decision_quality_1():
    brief = _compared_brief()
    brief["options"] = brief["options"][:2]
    verdicts = {option["id"]: "pass" for option in brief["options"]}
    agreeing_report = _publish(brief, synthesis=verdicts, audit=verdicts, owner_verdicts=verdicts)
    rejected_report = _publish(brief, synthesis=verdicts, audit=verdicts, chosen="option_b",
                               owner_verdicts=verdicts, audit_approved=False)
    first, second = rejected_report["comparison"]
    assert _recommendation(agreeing_report) == first["option_id"]
    assert Decimal(first["total"]) < Decimal(second["total"])
    assert not rejected_report["assessment"]["audit_succeeded"]
    if _recommendation(rejected_report) == second["option_id"]:
        raise AuditBehaviorFailure("gap-decision-quality-1", "The report still recommends the wrong choice after the independent audit rejected it")
    assert _recommendation(rejected_report) in {None, first["option_id"]}


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="gap-decision-quality-3")
def test_gap_decision_quality_3():
    brief = _compared_brief()
    brief["options"] = brief["options"][:2]
    owner_checks = {option["id"]: "pass" for option in brief["options"]}
    model_checks = {**owner_checks, "option_a": "fail"}
    report = _publish(brief, synthesis=model_checks, audit=model_checks, chosen="option_b", owner_verdicts=owner_checks)
    first, second = report["comparison"]
    assert Decimal(first["total"]) < Decimal(second["total"])
    assert any(receipt["option_id"] == first["option_id"] and receipt["result"] == "pass"
               for receipt in report["evidence_assessments"])
    requirement = first["constraint_results"][0]
    if requirement["result"] == "unknown" and requirement["disputed"] and _recommendation(report) == second["option_id"]:
        raise AuditBehaviorFailure("gap-decision-quality-3", "The report discards a scoped owner pass and recommends the dearer offer")
    assert requirement["result"] == "pass"
    assert _recommendation(report) != second["option_id"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="gap-decision-quality-4")
def test_gap_decision_quality_4(application, client):
    brief = offers(12)
    brief["budget"] = brief["hard_requirements"][0]["threshold"] = "1625"
    report = publish(application, client, brief)
    assert report["recommendation"]["option_label"] == "Amber"
    change = report["what_would_change_answer"].lower()
    if "month 13" in change and "no option meets" in change and "25" not in report["next_action"]:
        raise AuditBehaviorFailure("gap-decision-quality-4", "The guidance leaves the stated 12-month decision to describe month 13")
    assert "12" in change and "25" in change


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="gap-decision-quality-5")
def test_gap_decision_quality_5():
    brief = _compared_brief()
    brief["options"] = brief["options"][:2]
    first, second = brief["options"]
    component(first, "recurring")["amount"] = "10"
    component(second, "recurring")["amount"] = "40"
    verdicts = {row["id"]: "pass" for row in brief["options"]}
    report = _publish(brief, synthesis=verdicts, audit=verdicts, chosen=second["id"], owner_verdicts=verdicts)
    assert report["assessment"]["audit_succeeded"]
    assert Decimal(report["comparison"][0]["total"]) < Decimal(report["comparison"][1]["total"])
    if _recommendation(report) == second["id"] and report["readiness"] == "ready_to_choose":
        raise AuditBehaviorFailure("gap-decision-quality-5", "A choice dominated on both upfront and recurring price is certified ready")
    assert _recommendation(report) != second["id"] or report["readiness"] != "ready_to_choose"
