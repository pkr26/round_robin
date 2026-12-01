"""Scoped value-of-information witness from the question-ranking review."""

from datetime import date

import pytest

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_evidence_regressions import complete_brief
from round_robin.orchestration.reporting import comparison_data
from round_robin.reports.insights import decision_insights
from round_robin.reports.questions import rank_question_worklist
from round_robin.schemas.briefs import DraftBrief


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="decision-report-builders-4")
def test_decision_report_builders_4():
    body = complete_brief().model_dump(mode="json")
    body.update(horizon_months=6, deadline=None, budget=None, hard_requirements=[
        {"id": "on_site", "description": "On-site support", "metric": "manual", "operator": "manual", "origin": "user_supplied"},
        {"id": "insured", "description": "Insured installer", "metric": "manual", "operator": "manual", "origin": "user_supplied"},
    ])
    amber, zeta = body["options"][:2]
    body["options"] = [amber, zeta]
    for option, label, costs in (
        (amber, "Amber", {"upfront": "900", "recurring": "0"}),
        (zeta, "Zeta", {"upfront": "1000", "recurring": "50", "installation": "50"}),
    ):
        option.update(label=label, role="candidate")
        for part in option["cost_components"]:
            kind = part["kind"]
            part.update(
                amount=costs.get(kind, "0"), status="included" if kind in costs else "not_applicable",
                frequency="monthly" if kind == "recurring" else "once",
                quantity="1", unknown_reason=None, quote_valid_until=None,
            )
    tax = next(part for part in amber["cost_components"] if part["kind"] == "tax_delivery")
    tax.update(amount=None, status="excluded")
    as_of = date(2026, 11, 29)
    brief = DraftBrief.model_validate(body)
    partial, _ = comparison_data(brief, as_of=as_of)
    assert [(row["known_subtotal"], row["total"]) for row in partial] == [
        ("900.00", None), ("1350.00", "1350.00"),
    ]
    ranked = rank_question_worklist(brief, partial, decision_insights(brief, partial), as_of=as_of, chosen=None)
    displayed = [item["question"] for item in ranked.requests[:20]]
    first = 'Does Zeta meet the hard requirement “Insured installer”?'
    second = 'Does Amber meet the hard requirement “Insured installer”?'
    assert displayed.count(first) == displayed.count(second) == 1

    # Hold the other outstanding evidence fixed: no extra quoted tax, with
    # on-site support and the other supplier's insurance confirmed.
    tax.update(amount="0", status="included")
    completed = DraftBrief.model_validate(body)

    def leaders(option_id, answer):
        comparisons, _ = comparison_data(completed, as_of=as_of)
        for row in comparisons:
            for result in row["constraint_results"]:
                answered = row["option_id"] == option_id and result["requirement_id"] == "insured"
                result.update(result=answer if answered else "pass", basis_refs=["verified_supplier_document"])
        insights = decision_insights(completed, comparisons)
        assert insights["cost_comparison_blocker"] is None
        return insights["cost_frontier_option_ids"]

    assert leaders(zeta["id"], "pass") == leaders(zeta["id"], "fail") == [amber["id"]]
    assert leaders(amber["id"], "pass") == [amber["id"]]
    assert leaders(amber["id"], "fail") == [zeta["id"]]

    if displayed.index(first) < displayed.index(second):
        raise AuditBehaviorFailure(
            "decision-report-builders-4",
            "For the quoted subtotals with the other evidence held fixed, the question that leaves the leader unchanged is shown first",
        )
