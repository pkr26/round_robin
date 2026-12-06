from copy import deepcopy
from decimal import Decimal

import pytest

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import application, client, create, start
from backend.tests.test_audit_decision_behavior import _live_recommendation
from backend.tests.test_decisive_report import component, offers, publish
from backend.tests.test_evidence_regressions import complete_brief
from backend.tests.test_orchestration import drain


def _with_baseline():
    brief = complete_brief().model_dump(mode="json")
    brief["deadline"] = None
    brief["hard_requirements"] = [rule for rule in brief["hard_requirements"] if rule["metric"] == "total_cost"]
    return brief


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="e2e-dynamic-run-2")
def test_e2e_dynamic_run_2(application, client):
    brief = _with_baseline()
    baseline = next(option for option in brief["options"] if option["role"] == "status_quo")
    assert baseline["consequences"] and brief["goal"]
    report = publish(application, client, brief)
    rows = report["comparison"]
    row = next(row for row in rows if row["option_id"] == baseline["id"])
    assert Decimal(row["total"]) == 0 and all(Decimal(item["total"]) > 0 for item in rows if item is not row)
    choice = (report["recommendation"] or {}).get("option_id")
    if choice == baseline["id"] and report["decision_insights"]["cost_frontier_option_ids"] == [baseline["id"]]:
        raise AuditBehaviorFailure("e2e-dynamic-run-2", "The report recommends a zero-cost baseline on arithmetic alone")
    assert choice != baseline["id"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="e2e-dynamic-run-6")
def test_e2e_dynamic_run_6(application, client):
    full = offers()
    control = publish(application, client, full)
    assert control["recommendation"]["option_label"] == "Amber"
    incomplete = deepcopy(full)
    component(incomplete["options"][1], "installation").update(
        amount=None, status="included", unknown_reason="Installer has not quoted the mounting work",
    )
    report = publish(application, client, incomplete)
    viable, dominated = report["comparison"]
    assert viable["total"] == control["comparison"][0]["total"]
    assert dominated["total"] is None and Decimal(dominated["known_subtotal"]) > Decimal(viable["total"])
    if report["recommendation"] is None and report["decision_insights"]["cost_comparison_blocker"] == "unresolved_options":
        raise AuditBehaviorFailure("e2e-dynamic-run-6", "A larger lower bound still blocks selection of a complete cheaper option")
    assert report["recommendation"]["option_id"] == viable["option_id"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="e2e-dynamic-run-10")
def test_e2e_dynamic_run_10(application, client):
    brief = offers()
    deadline = "2035-03-16"
    brief["deadline"] = deadline
    brief["hard_requirements"].append({"id": "requirement_deadline", "origin": "user_supplied", "metric": "manual",
                                      "operator": "manual", "description": f"Complete by {deadline}; obtain a committed supplier schedule"})
    report = publish(application, client, brief)
    schedule_questions = [question for question in report["next_evidence"]
                          if deadline in question["question"] and "schedule" in question["question"]]
    if len(schedule_questions) == len(brief["options"]) * 2 and {"requirement_deadline", "requirement_server_deadline"} <= set(report["hard_requirement_ids"]):
        raise AuditBehaviorFailure("e2e-dynamic-run-10", "The report asks twice about the same editor-entered deadline for every option")
    assert len(schedule_questions) == len(brief["options"])


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="docs-product-plans-3")
def test_docs_product_plans_3(application, client):
    brief = offers()
    brief.update(title="Working-week decision", question="Should this team try a four-day work week?", goal="Choose a working pattern",
                 budget=None, horizon_months=None, options=[], hard_requirements=[], preferences=[])
    started = start(client, create(client, brief))
    assert started.status_code == 202, started.text
    run_id = started.json()["id"]
    drain(application.state.session_factory)
    response = client.get(f"/api/runs/{run_id}/snapshot")
    assert response.status_code == 200, response.text
    snapshot = response.json()
    assert snapshot["run"]["status"] in {"awaiting_input", "completed", "completed_with_limitations"}
    if snapshot["run"]["status"] == "awaiting_input":
        questions = " ".join(snapshot["questions"]).lower()
        if "months" in questions and "comparison horizon" in questions:
            raise AuditBehaviorFailure("docs-product-plans-3", "A non-purchase yes/no question requires a priced-comparison horizon")
        assert "supplier" not in questions
    else:
        assert snapshot["report"]["recommendation"] is not None


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="gap-decision-quality-2")
def test_gap_decision_quality_2():
    brief = _with_baseline()
    brief["horizon_months"] = 12
    first, chosen, baseline = brief["options"]
    report = _live_recommendation(brief, chosen["id"], "The chosen vendor supplies trained on-site staff.")
    assert report["recommendation"]["option_id"] == chosen["id"]
    tradeoff = report["tradeoff"]
    assert chosen["label"] in tradeoff
    if baseline["label"] in tradeoff and first["label"] not in tradeoff:
        raise AuditBehaviorFailure("gap-decision-quality-2", "The report compares the selected supplier only against the status quo")
    assert first["label"] in tradeoff
