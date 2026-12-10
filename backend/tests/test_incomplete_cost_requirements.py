"""An incomplete quote can establish a cost failure without establishing a total."""

from datetime import timedelta
from decimal import Context, Inexact, localcontext

import pytest
from round_robin.orchestration.reporting import comparison_data
from round_robin.schemas.briefs import DraftBrief

from backend.tests.test_audit_calculation_behavior import (
    PUBLISHED,
    _compared_brief,
    _publish,
)


def _budget_brief(*, operator="lte", threshold="3000"):
    brief = _compared_brief()
    brief["hard_requirements"] = [
        {
            "id": "requirement_budget",
            "description": "Cost must meet the owner's budget",
            "origin": "user_supplied",
            "metric": "total_cost",
            "operator": operator,
            "threshold": threshold,
        },
    ]
    for option in brief["options"]:
        for component in option["cost_components"]:
            component.update(amount="0", status="included", unknown_reason=None)
    return brief


def _cost(option, kind):
    return next(
        component
        for component in option["cost_components"]
        if component["kind"] == kind
    )


def _over_budget_with_open_installation(option):
    _cost(option, "upfront")["amount"] = "5000"
    _cost(option, "installation").update(
        amount=None, unknown_reason="Installation is unquoted."
    )


def _compare_first(brief):
    rows, _ = comparison_data(DraftBrief.model_validate(brief), as_of=PUBLISHED.date())
    return rows[0], rows[0]["constraint_results"][0]


@pytest.mark.parametrize("operator", ["lte", "eq"])
def test_current_charges_can_prove_an_incomplete_quote_fails(operator):
    brief = _budget_brief(operator=operator)
    _over_budget_with_open_installation(brief["options"][0])

    row, verdict = _compare_first(brief)

    assert row["total"] is None and row["known_subtotal"] == "5000.00"
    assert verdict["result"] == "fail"
    assert verdict["basis_refs"] == [row["calculation_id"]]
    assert verdict["method"] == "deterministic_calculation"


def test_omitted_cost_category_keeps_total_unknown_but_can_fail_budget():
    brief = _budget_brief()
    option = brief["options"][0]
    _cost(option, "upfront")["amount"] = "4700"
    maintenance = _cost(option, "maintenance")
    option["cost_components"].remove(maintenance)

    row, verdict = _compare_first(brief)

    assert row["total"] is None and row["known_subtotal"] == "4700.00"
    assert len(row["missing_components"]) == 1
    assert "maintenance" in row["missing_components"][0]
    assert verdict["result"] == "fail"
    assert verdict["method"] == "deterministic_calculation"
    assert verdict["basis_refs"] == [row["calculation_id"]]

    option["cost_components"].append({**maintenance, "status": "not_applicable"})
    row, verdict = _compare_first(brief)
    assert row["total"] == "4700.00"
    assert verdict["result"] == "fail"


def test_cost_floor_uses_bounded_precision_under_a_strict_caller_context():
    brief = _budget_brief()
    option = brief["options"][0]
    _over_budget_with_open_installation(option)
    _cost(option, "installation").update(frequency="monthly", quantity="1234.567891")

    with localcontext(Context(prec=3, traps=[Inexact])):
        row, verdict = _compare_first(brief)

    assert row["total"] is None and row["known_subtotal"] == "5000.00"
    assert (
        verdict["result"] == "fail" and verdict["method"] == "deterministic_calculation"
    )
    assert verdict["basis_refs"] == [row["calculation_id"]]


def test_incomplete_yen_cost_uses_same_half_even_rounding_as_checked_total():
    brief = _budget_brief(threshold="199.5")
    brief.update(currency="JPY", horizon_months=3)
    brief["hard_requirements"].append(
        {
            **brief["hard_requirements"][0],
            "id": "requirement_exact_cost",
            "description": "Cost must match the owner's exact target",
            "operator": "eq",
            "threshold": "198.25",
        },
    )
    for option in brief["options"]:
        for component in option["cost_components"]:
            component["currency"] = "JPY"
    low, high = brief["options"][:2]
    for option, price in [(low, "198.5"), (high, "199.5")]:
        _cost(option, "upfront")["amount"] = price
        _cost(option, "tax_delivery").update(
            amount=None, quantity="17.03125", unknown_reason="Delivery is unquoted."
        )

    def compare():
        rows, calculations = comparison_data(
            DraftBrief.model_validate(brief), as_of=PUBLISHED.date()
        )
        return {row["option_id"]: row for row in rows}, {
            row["id"]: row for row in calculations
        }

    partial, calculations = compare()
    for option, subtotal, expected in [(low, "198", "unknown"), (high, "200", "fail")]:
        row = partial[option["id"]]
        assert row["total"] is None and row["known_subtotal"] == subtotal
        assert calculations[row["calculation_id"]]["flags"] == [
            "final currency rounding"
        ]
        for verdict in row["constraint_results"]:
            assert verdict["result"] == expected
            assert verdict["basis_refs"] == (
                [row["calculation_id"]] if expected == "fail" else []
            )

    for option in (low, high):
        _cost(option, "tax_delivery").update(amount="0", unknown_reason=None)
    completed, _ = compare()
    for option, total, expected in [
        (low, "198", ["pass", "fail"]),
        (high, "200", ["fail", "fail"]),
    ]:
        row = completed[option["id"]]
        assert row["total"] == total
        assert [verdict["result"] for verdict in row["constraint_results"]] == expected
        assert all(
            verdict["basis_refs"] == [row["calculation_id"]]
            for verdict in row["constraint_results"]
        )


@pytest.mark.parametrize(
    "operator,threshold", [("lte", "5000"), ("eq", "5000"), ("gte", "3000")]
)
def test_lower_bound_does_not_establish_a_pass_or_failure_for_other_limits(
    operator, threshold
):
    brief = _budget_brief(operator=operator, threshold=threshold)
    _over_budget_with_open_installation(brief["options"][0])

    row, verdict = _compare_first(brief)

    assert row["total"] is None
    assert verdict["result"] == "unknown" and verdict["basis_refs"] == []


@pytest.mark.parametrize("credit_state", ["unknown", "excluded", "expired"])
def test_unresolved_discount_prevents_a_budget_failure(credit_state):
    brief = _budget_brief()
    option = brief["options"][0]
    _over_budget_with_open_installation(option)
    credit = {
        "id": "credit_trade_in",
        "label": "Trade-in discount",
        "kind": "discount",
        "amount": None,
        "unknown_reason": "The credit amount needs confirmation.",
        "currency": "USD",
        "frequency": "once",
        "source_ref": "evidence_cost",
    }
    if credit_state == "excluded":
        credit.update(status="excluded", unknown_reason=None)
    elif credit_state == "expired":
        credit.update(
            amount="2500",
            unknown_reason=None,
            quote_valid_until=(PUBLISHED.date() - timedelta(days=1)),
        )
    option["cost_components"].append(credit)

    row, verdict = _compare_first(brief)

    assert row["total"] is None
    assert verdict["result"] == "unknown" and verdict["basis_refs"] == []


def test_expired_positive_charge_cannot_prove_an_overrun():
    brief = _budget_brief()
    option = brief["options"][0]
    _over_budget_with_open_installation(option)
    _cost(option, "upfront")["quote_valid_until"] = PUBLISHED.date() - timedelta(days=1)

    row, verdict = _compare_first(brief)

    assert row["total"] is None
    assert verdict["result"] == "unknown" and verdict["basis_refs"] == []


def test_negative_current_subtotal_cannot_use_stale_subtotal_as_cost_floor():
    brief = _budget_brief(threshold="5")
    option = brief["options"][0]
    _cost(option, "upfront").update(
        amount="500", quote_valid_until=PUBLISHED.date() - timedelta(days=1)
    )
    _cost(option, "maintenance").update(amount="20", frequency="once")
    option["cost_components"].append({
        **_cost(option, "maintenance"),
        "id": "cost_current_rebate",
        "label": "Current rebate",
        "kind": "discount",
        "amount": "450",
    })

    row, verdict = _compare_first(brief)

    assert row["total"] is None and row["known_subtotal"] == "70.00"
    assert verdict["result"] == "unknown" and verdict["basis_refs"] == []


def test_zero_quantity_unpriced_discount_cannot_reduce_the_cost_floor():
    brief = _budget_brief()
    option = brief["options"][0]
    _over_budget_with_open_installation(option)
    credit = {
        "id": "credit_volume",
        "label": "Volume rebate",
        "kind": "discount",
        "amount": None,
        "unknown_reason": "The rebate amount is unquoted.",
        "quantity": "0",
        "currency": "USD",
        "frequency": "once",
        "source_ref": "evidence_cost",
    }
    option["cost_components"].append(credit)

    row, verdict = _compare_first(brief)
    assert row["total"] is None and row["known_subtotal"] == "5000.00"
    assert verdict["result"] == "fail"
    assert verdict["method"] == "deterministic_calculation"
    assert verdict["basis_refs"] == [row["calculation_id"]]

    credit["quantity"] = "1"
    row, verdict = _compare_first(brief)
    assert row["total"] is None and row["known_subtotal"] == "5000.00"
    assert verdict["result"] == "unknown" and verdict["basis_refs"] == []


def test_every_incomplete_option_over_budget_yields_no_feasible_option():
    brief = _budget_brief()
    assert any(option["role"] == "status_quo" for option in brief["options"])
    for option in brief["options"]:
        _over_budget_with_open_installation(option)

    report = _publish(brief, synthesis={}, audit={})

    assert report["recommendation"] is None
    assert report["readiness"] == "no_feasible_option"
    assert set(report["decision_insights"]["failed_option_ids"]) == {
        option["id"] for option in brief["options"]
    }
    for row in report["comparison"]:
        assert row["total"] is None
        assert row["constraint_results"][0]["basis_refs"] == [row["calculation_id"]]


def test_unresolved_rebate_keeps_the_only_remaining_option_conditional():
    brief = _budget_brief()
    unresolved, incomplete, status_quo = brief["options"]
    _cost(unresolved, "upfront")["amount"] = "4100"
    unresolved["cost_components"].append({
        "id": "credit_excluded_rebate",
        "label": "Potential rebate outside the quote",
        "kind": "discount",
        "amount": None,
        "currency": "USD",
        "frequency": "once",
        "source_ref": "evidence_cost",
        "status": "excluded",
    })
    _over_budget_with_open_installation(incomplete)
    _cost(status_quo, "upfront")["amount"] = "4200"

    report = _publish(brief, synthesis={}, audit={}, chosen=unresolved["id"])

    assert report["readiness"] == "conditional"
    assert report["recommendation"]["option_id"] == unresolved["id"]
    assert set(report["decision_insights"]["failed_option_ids"]) == {
        incomplete["id"], status_quo["id"],
    }
    rows = {row["option_id"]: row for row in report["comparison"]}
    assert rows[unresolved["id"]]["total"] is None
    verdict = rows[unresolved["id"]]["constraint_results"][0]
    assert verdict["result"] == "unknown" and verdict["basis_refs"] == []


def test_expired_quote_with_charge_and_rebate_leaves_budget_verdict_unknown():
    brief = _budget_brief()
    option = brief["options"][0]
    _over_budget_with_open_installation(option)
    expiry = PUBLISHED.date() - timedelta(days=1)
    charge = _cost(option, "maintenance")
    charge.update(amount="1800", frequency="once", quote_valid_until=expiry)

    row, verdict = _compare_first(brief)
    assert row["total"] is None and row["known_subtotal"] == "6800.00"
    assert verdict["result"] == "fail"
    assert verdict["basis_refs"] == [row["calculation_id"]]

    option["cost_components"].append(
        {
            "id": "credit_renewal",
            "label": "Renewal rebate",
            "kind": "discount",
            "amount": "1000",
            "currency": "USD",
            "frequency": "once",
            "source_ref": charge["source_ref"],
            "quote_valid_until": expiry,
        }
    )
    row, verdict = _compare_first(brief)
    assert row["total"] is None and row["known_subtotal"] == "5800.00"
    assert verdict["result"] == "unknown" and verdict["basis_refs"] == []
