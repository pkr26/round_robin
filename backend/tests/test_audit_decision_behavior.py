from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import application, client, command
from backend.tests.test_decisive_report import component, offers, publish
from round_robin.fixtures import sample_brief
from round_robin.orchestration.reporting import build_report
from round_robin.providers.base import ProviderOutput


def _live_recommendation(brief, choice, reason):
    now = datetime(2026, 11, 29, 18, tzinfo=timezone.utc)
    evidence = [{"id": part["source_ref"], "sha256": "a" * 64, "verification_status": "user_supplied"}
                for offer in brief["options"] for part in offer["cost_components"]]
    run = SimpleNamespace(id="run_synthetic_decision", owner_id="owner_test", meeting_id="meeting_test",
                          input_snapshot=brief, event_sequence=0, created_at=now,
                          configuration={"mode": "live", "resolved_brief": brief, "evidence_prepared": True})
    steps = []
    for stage, vendor in (("proposal", "openai"), ("proposal", "anthropic"), ("proposal", "google"),
                          ("synthesis", "openai"), ("audit", "anthropic")):
        output = ProviderOutput(summary=reason, recommendation_option_id=choice, reference_ids=[], questions=[],
                                assumptions=[], constraints=[], audit_passed=True if stage == "audit" else None,
                                critical_defects=[], dissent=[])
        steps.append(SimpleNamespace(id=f"step_{stage}_{vendor}", status="succeeded", stage=stage, provider=vendor,
                                     error_code=None, result_json={"output": output.model_dump(mode="json")}))
    return build_report(run, steps, status="completed", stop_reason="protocol_complete", report_id="report_test", version=1,
                        usage={"simulated": False, "status": "reported", "actual_cost": "0",
                               "conservative_exposure_usd": "0", "unknown_operation_ids": [], "request_count": len(steps)},
                        evidence=evidence, published_at=now)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="decision-report-builders-1")
def test_decision_report_builders_1():
    brief = offers(12)
    selected = deepcopy(brief["options"][1])
    selected.update(id="option_indigo", label="Indigo")
    for part in selected["cost_components"]:
        part["source_ref"] = f"indigo_{part['id']}"
    component(selected, "installation").update(amount=None, status="included", unknown_reason="Installation price is still pending")
    brief["options"].append(selected)
    report = _live_recommendation(brief, selected["id"], "Indigo is preferred for same-day support, subject to installation costs.")
    assert report["recommendation"]["option_label"] == "Indigo"
    chosen, = (row for row in report["comparison"] if row["label"] == "Indigo")
    assert chosen["total"] is None
    if "Indigo" not in report["tradeoff"] and "Cobalt" in report["tradeoff"] and "Amber" in report["tradeoff"]:
        raise AuditBehaviorFailure("decision-report-builders-1", "The tradeoff discusses two alternatives and omits the recommendation")
    assert "Indigo" in report["tradeoff"] and "installation" in report["next_action"].lower()


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="decision-report-builders-2")
def test_decision_report_builders_2():
    brief = offers(12)
    brief["preferences"] = [{"id": "preference_repair", "description": "Prefer same-day on-site repair.",
                             "rank": 1, "origin": "user_supplied"}]
    report = _live_recommendation(brief, brief["options"][1]["id"], "Choose Cobalt because it includes same-day repair.")
    assert report["recommendation"]["option_label"] == "Cobalt"
    assert [row["total"] for row in report["comparison"]] == ["1600.00", "1840.00"]
    change = report["what_would_change_answer"].lower()
    if "close a usd 240" in change and "repair" not in change:
        raise AuditBehaviorFailure("decision-report-builders-2", "The hypothetical reversal ignores the reason the dearer supplier was chosen")
    assert "repair" in change and "cobalt" in change


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="decision-report-builders-3")
def test_decision_report_builders_3(application, client):
    report = publish(application, client, sample_brief().model_dump(mode="json"))
    baseline, = (option["label"] for option in report["comparison"] if option["role"] == "status_quo")
    questions = [item["question"] for item in report["next_evidence"] if baseline in item["question"]]
    supplier_questions = [question for question in questions if "supplier" in question.lower() or "replace handwritten" in question.lower()]
    if supplier_questions:
        raise AuditBehaviorFailure("decision-report-builders-3", "The report asks the current process for a supplier commitment")
    assert report["next_action"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="decision-report-builders-5")
def test_decision_report_builders_5(application, client):
    brief = offers(24)
    brief["budget"] = brief["hard_requirements"][0]["threshold"] = "2000"
    report = publish(application, client, brief)
    assert [row["total"] for row in report["comparison"]] == ["2200.00", "2080.00"]
    assert report["recommendation"] is None and report["readiness"] == "no_feasible_option"
    action = report["next_action"].lower()
    if "planned term" in action and "month 20" in action and "80" not in action:
        raise AuditBehaviorFailure("decision-report-builders-5", "The primary action substitutes a shorter term for the fixed-horizon budget gap")
    assert all(word in action for word in ("cobalt", "80", "24"))


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="decision-report-builders-6")
def test_decision_report_builders_6(application, client):
    brief = offers()
    amber = brief["options"][0]
    component(amber, "upfront").update(amount=None, label="Fixture hardware", unknown_reason="Awaiting the supplier's quote")
    component(amber, "recurring")["amount"] = "0"
    amber["cost_components"].append({"id": "sign_up_credit", "label": "Sign-up credit", "kind": "discount",
                                     "amount": "500", "currency": "USD", "frequency": "once", "status": "included",
                                     "source_ref": "signed_credit"})
    report = publish(application, client, brief)
    incomplete, rival = report["comparison"]
    assert incomplete["total"] is None and rival["total"] == "1840.00"
    if incomplete["known_subtotal"] is None and any("check units and currencies" in item for item in incomplete["missing_components"]):
        raise AuditBehaviorFailure("decision-report-builders-6", "A documented credit turns a partly priced quote into an invalid calculation")
    assert incomplete["known_subtotal"] is not None
    assert "fixture hardware" in report["next_action"].lower()


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="decision-report-builders-7")
def test_decision_report_builders_7(application, client):
    brief = offers()
    requirements = {"requirement_a": "Liability insurance", "requirement_b": "Data export in CSV"}
    brief["hard_requirements"].extend({"id": identity, "description": label, "origin": "user_supplied",
                                      "metric": "manual", "operator": "manual"} for identity, label in requirements.items())
    report = publish(application, client, brief)
    endpoint = f"/api/runs/{report['run_id']}"
    for option in brief["options"]:
        for identity in requirements:
            view = client.get(f"{endpoint}/assessments").json()
            target = next(row for row in view["targets"] if row["option_id"] == option["id"] and row["requirement_id"] == identity)
            response = client.post(f"{endpoint}/assessments", json=command(
                expected_run_version=view["run_version"], target_type="requirement", option_id=option["id"],
                requirement_id=identity, target_hash=target["target_hash"], reference_ids=target["reference_ids"][:1],
                result="fail" if option["label"] == "Amber" else "pass", attestation="Synthetic quote requirement check.",
            ))
            assert response.status_code == 201, response.text
    response = client.get(f"{endpoint}/report")
    assert response.status_code == 200, response.text
    report = response.json()
    amber = next(option for option in report["comparison"] if option["label"] == "Amber")
    assert {row["requirement_id"] for row in amber["constraint_results"] if row["result"] == "fail"} == requirements.keys()
    change = report["what_would_change_answer"].lower()
    hits = [description for description in requirements.values() if description.lower() in change]
    if len(hits) == 1:
        raise AuditBehaviorFailure("decision-report-builders-7", "The reversal guidance presents only one of two independent blockers")
    assert len(hits) == 2
