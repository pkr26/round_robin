"""calculation-readiness-7: cost lines count by their unit and express real quote terms (IMPROVEMENT_PLAN 7.5 Phase 1).

The plan's acceptance, then the terms around it: the unit's defined meaning and the ambiguous combinations it refuses,
quarterly and annual charges with a term and a start month, a dated tax rate line and a dated, sourced exchange rate line
through evaluate(), the typed-operation engine, and the owner's present-value sensitivity beside the nominal total. The
expected amounts are written out, or computed here with exact rational arithmetic and a month-by-month count, not with the
calculator. The last section checks that preflight sizes the brief, calculations and cost date that the run sends, now that
rate lines cite sources too.
"""

from __future__ import annotations

import copy
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from fractions import Fraction
import json
from uuid import uuid4
from zoneinfo import ZoneInfo

from hypothesis import given, settings, strategies as st
import pytest
from pydantic import ValidationError

from round_robin.orchestration.reporting import comparison_data, present_value_note
from round_robin.research import calculator
from round_robin.research.calculator import (AmbiguousQuoteTerms, CalculationError, CurrencyConversionRequired, Operand, Operation,
                                             break_even, charge_months, cost_bounds, cost_schedule, evaluate, lifecycle_total,
                                             present_value)
from round_robin.schemas.briefs import CostComponent, DraftBrief, Option, quote_facts

AS_OF = date(2026, 11, 29)
STANDARD = (("upfront", "once"), ("installation", "once"), ("recurring", "monthly"), ("maintenance", "monthly"), ("tax_delivery", "once"))
PERIODS = {"monthly": 1, "quarterly": 3, "annual": 12}


def line(label: str, amount: str | None, frequency: str = "once", *, kind: str = "other", **terms) -> dict:
    data = {"id": "cost_" + label.lower().replace(" ", "_"), "label": label, "kind": kind, "amount": amount, "currency": "USD",
            "quantity": "1", "frequency": frequency, "status": "included",
            "unknown_reason": None if amount is not None else "Not quoted yet", "source_ref": "quote_supplier", "unit": "item"}
    return {**data, **terms}


def option(*lines: dict, option_id: str = "option_x", label: str = "Supplier X", **fields) -> Option:
    """The five standard categories at zero, then ``lines``."""
    standard = [line(f"Standard {kind}", "0", frequency, kind=kind) for kind, frequency in STANDARD]
    return Option.model_validate({"id": option_id, "label": label, "provenance": "user_supplied",
                                  "cost_components": [*standard, *lines], **fields})


def total(item: Option, horizon: int) -> str | None:
    return lifecycle_total(item, horizon, "USD", calculation_id="calc_test", as_of=AS_OF).output


def tax(percent: str, *applies_to: str, rate_date: str = "2026-11-01", identity: str = "tax_sales") -> dict:
    return {"id": identity, "label": "Sales tax", "percent": percent, "applies_to": list(applies_to), "rate_date": rate_date,
            "source_ref": "quote_supplier"}


def exchange(source: str, target: str, rate: str, rate_date: str = "2026-11-28") -> dict:
    return {"id": f"rate_{source.lower()}_{target.lower()}", "label": "Published reference rate", "from_currency": source,
            "to_currency": target, "rate": rate, "rate_date": rate_date, "source_ref": "rate_reference"}


def cents(value: Fraction) -> str:
    with localcontext() as context:
        context.prec = 80
        return format((Decimal(value.numerator) / Decimal(value.denominator)).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN), "f")


def months_by_hand(frequency: str, start: int, term: int | None, horizon: int) -> list[int]:
    """Month by month: a charge falls in each month of the horizon that starts a billing period of the line's term."""
    if frequency == "once":
        return [month for month in range(1, horizon + 1) if month == start]
    end = start + term - 1 if term is not None else horizon
    return [month for month in range(1, horizon + 1) if start <= month <= end and (month - start) % PERIODS[frequency] == 0]


def engine_spy(monkeypatch) -> list:
    """Record each (operation, result) that the calculator's own code sends through evaluate()."""
    calls, real = [], calculator.evaluate

    def spy(operation):
        result = real(operation)
        calls.append((operation, result))
        return result

    monkeypatch.setattr(calculator, "evaluate", spy)
    return calls


def nodes(operation):
    yield operation
    for part in operation.operands:
        yield from nodes(part) if isinstance(part, Operation) else [part]


# --- The plan's acceptance -----------------------------------------------------------------------------------------------


def test_fifty_dollars_a_month_with_a_quantity_of_twelve_months_is_refused_never_7200():
    ambiguous = option(line("Subscription", "50", "monthly", quantity="12", unit="month"))
    with pytest.raises(AmbiguousQuoteTerms, match=r"unit 'month'.*has quantity 1 \(or 0\), not 12"):
        lifecycle_total(ambiguous, 12, "USD", calculation_id="calc_test", as_of=AS_OF)
    brief = DraftBrief(revision=1, title="t", question="q", goal="g", currency="USD", horizon_months=12, options=[ambiguous])
    row = comparison_data(brief, as_of=AS_OF)[0][0]
    assert row["total"] is None and row["known_subtotal"] is None
    assert row["missing_components"][0].startswith("Cost calculation unavailable: Subscription: with unit 'month'")
    assert total(option(line("Subscription", "50", "monthly", unit="month")), 12) == "600.00"
    assert total(option(line("Subscription", "50", "monthly", term_months=12)), 12) == "600.00"


def test_an_annual_line_over_36_months_counts_three_times():
    assert total(option(line("Maintenance contract", "1200", "annual")), 36) == "3600.00"
    calculation = lifecycle_total(option(line("Maintenance contract", "1200", "annual")), 36, "USD", calculation_id="calc_test", as_of=AS_OF)
    assert calculation.formula.endswith("+ 1200 × 1 × 3 annual charges from month 1")


def test_a_12_month_term_inside_a_24_month_horizon_counts_12_months():
    assert total(option(line("Subscription", "50", "monthly", term_months=12)), 24) == "600.00"
    assert total(option(line("Subscription", "50", "monthly", term_months=12, start_month=13)), 24) == "600.00"
    assert total(option(line("Subscription", "50", "monthly", term_months=12, start_month=20)), 24) == "250.00"


def test_an_8_percent_tax_rate_line_applies_through_evaluate(monkeypatch):
    calls = engine_spy(monkeypatch)
    taxed = option(line("Printer", "1000", kind="upfront"), tax_rates=[tax("8", "cost_printer")])
    calculation = lifecycle_total(taxed, 12, "USD", calculation_id="calc_test", as_of=AS_OF)
    assert calculation.output == "1080.00"
    # The tax amount itself is what the engine returned.
    assert any(Decimal(value) == 80 and unit == "USD" for _, (value, unit, _) in calls)
    assert calculation.formula.endswith("+ 1000 × 1 + 8% × 1000 (Sales tax)")
    assert ("Sales tax: 8% stated 2026-11-01", "8", "percent") in [(item.label, item.amount, item.unit) for item in calculation.inputs]


def test_a_dated_exchange_rate_line_converts_and_an_undated_one_is_refused(monkeypatch):
    calls = engine_spy(monkeypatch)
    shipping = line("Shipping", "40", currency="EUR")
    converted = option(shipping, exchange_rates=[exchange("EUR", "USD", "1.08")])
    calculation = lifecycle_total(converted, 12, "USD", calculation_id="calc_test", as_of=AS_OF)
    assert calculation.output == "43.20"
    assert any(Decimal(value) == Decimal("43.20") and unit == "USD"
               and "convert" in {node.operation for node in nodes(operation) if isinstance(node, Operation)}
               for operation, (value, unit, _) in calls)
    assert calculation.formula.endswith("+ 40 EUR × 1.08 USD/EUR × 1")
    assert ("40", "EUR") in [(item.amount, item.unit) for item in calculation.inputs]
    assert ("1.08", "USD/EUR", "rate_reference") in [(item.amount, item.unit, item.source_ref) for item in calculation.inputs]
    undated = {key: value for key, value in exchange("EUR", "USD", "1.08").items() if key != "rate_date"}
    with pytest.raises(ValidationError, match="rate_date"):
        option(shipping, exchange_rates=[undated])
    with pytest.raises(CurrencyConversionRequired, match="no rate line from EUR to USD"):
        lifecycle_total(option(shipping), 12, "USD", calculation_id="calc_test", as_of=AS_OF)
    # A USD-to-EUR line converts the other way, into a EUR brief.
    dollars = line("Licence", "100")
    assert lifecycle_total(option(dollars, exchange_rates=[exchange("USD", "EUR", "0.925")]), 12, "EUR",
                           calculation_id="calc_test", as_of=AS_OF).output == "92.50"


def test_the_present_value_at_6_percent_matches_a_hand_calculation():
    factor = 1 / (1 + Fraction(6, 1200))
    annuity = sum(factor ** elapsed for elapsed in range(120))
    buy = option(line("Printer", "10000", kind="upfront"), line("Supplies", "50", "monthly", kind="recurring"))
    lease = option(line("Lease", "140", "monthly", kind="recurring"))
    assert present_value(buy, 120, "USD", "6", as_of=AS_OF).value == cents(10000 + 50 * annuity) == "14526.19"
    assert present_value(lease, 120, "USD", "6", as_of=AS_OF).value == cents(140 * annuity) == "12673.33"
    # The nominal totals are unchanged and still rank Buy first; the present values reverse that order.
    assert (total(buy, 120), total(lease, 120)) == ("16000.00", "16800.00")
    # A line that is not applicable counts in neither.
    ignored = option(line("Printer", "10000", kind="upfront"), line("Supplies", "50", "monthly", kind="recurring"),
                     line("Old plan", "999", "monthly", status="not_applicable"))
    assert present_value(ignored, 120, "USD", "6", as_of=AS_OF).value == "14526.19" and total(ignored, 120) == "16000.00"


# --- The unit, the frequencies and the terms ----------------------------------------------------------------------------


@pytest.mark.parametrize(("frequency", "quantity", "horizon", "expected"), [
    ("once", "12", 12, "600.00"), ("once", "2.5", 6, "125.00"),
    ("monthly", "1", 12, "600.00"), ("monthly", "0", 12, "0.00"),
    ("quarterly", "3", 12, "600.00"), ("annual", "12", 24, "1200.00"), ("annual", "0", 24, "0.00"),
])
def test_a_month_unit_counts_the_months_each_charge_pays_for(frequency, quantity, horizon, expected):
    assert total(option(line("Service", "50", frequency, quantity=quantity, unit="month")), horizon) == expected


@pytest.mark.parametrize(("frequency", "quantity"), [("monthly", "12"), ("monthly", "2"), ("monthly", "0.5"), ("quarterly", "1"),
                                                     ("quarterly", "12"), ("annual", "1"), ("annual", "3")])
def test_a_month_unit_with_another_quantity_on_a_recurring_line_is_ambiguous(frequency, quantity):
    with pytest.raises(AmbiguousQuoteTerms, match=r"has quantity \d+ \(or 0\), not "):
        total(option(line("Service", "50", frequency, quantity=quantity, unit="month")), 24)


@pytest.mark.parametrize(("frequency", "quantity", "months"), [("monthly", "12", "1 month"), ("monthly", "0.5", "1 month"),
                                                               ("quarterly", "1", "3 months"), ("annual", "3", "12 months")])
def test_a_month_unit_refusal_states_the_period_mismatch(frequency, quantity, months):
    """A quantity below the period counts nothing twice, so the refusal names the mismatch, whichever way it goes."""
    with pytest.raises(AmbiguousQuoteTerms) as refusal:
        total(option(line("Service", "50", frequency, quantity=quantity, unit="month")), 24)
    message = str(refusal.value)
    assert f"each {frequency} charge pays for {months}" in message
    assert f"has quantity {PERIODS[frequency]} (or 0), not {quantity}." in message
    assert "twice" not in message


@pytest.mark.parametrize(("frequency", "term", "message"), [
    ("once", 12, "a one-time charge has no term"), ("quarterly", 10, "not a whole number of quarterly billing periods"),
    ("annual", 18, "not a whole number of annual billing periods"),
])
def test_a_term_without_a_single_reading_is_refused(frequency, term, message):
    with pytest.raises(AmbiguousQuoteTerms, match=message):
        total(option(line("Plan", "100", frequency, term_months=term)), 36)


def test_an_ambiguous_excluded_line_refuses_the_option_while_a_not_applicable_one_never_counts():
    excluded = line("Plan", None, "monthly", quantity="12", unit="month", status="excluded", unknown_reason=None)
    with pytest.raises(AmbiguousQuoteTerms):
        total(option(excluded), 12)
    ignored = line("Plan", "100", "monthly", quantity="12", unit="month", status="not_applicable")
    assert total(option(ignored), 12) == "0.00"


@pytest.mark.parametrize(("frequency", "horizon", "count", "suffix"), [
    ("annual", 12, 1, "× 1 annual charge from month 1"), ("annual", 18, 2, "× 2 annual charges from month 1"),
    ("annual", 36, 3, "× 3 annual charges from month 1"), ("quarterly", 9, 3, "× 3 quarterly charges from month 1"),
    ("quarterly", 10, 4, "× 4 quarterly charges from month 1"), ("quarterly", 12, 4, "× 4 quarterly charges from month 1"),
])
def test_a_period_that_starts_inside_the_horizon_is_charged_in_full(frequency, horizon, count, suffix):
    calculation = lifecycle_total(option(line("Plan", "100", frequency)), horizon, "USD", calculation_id="calc_test", as_of=AS_OF)
    assert calculation.output == f"{100 * count}.00"
    assert calculation.formula.endswith(suffix)


def test_a_start_month_places_a_one_time_charge_and_one_after_the_horizon_counts_zero():
    renewal = option(line("Renewal fee", "500", start_month=13))
    assert total(renewal, 12) == "0.00"
    assert lifecycle_total(renewal, 12, "USD", calculation_id="calc_test", as_of=AS_OF).formula.endswith(
        "+ 500 × 1 × 0 (month 13 is after the 12-month horizon)")
    assert total(renewal, 13) == "500.00"
    assert lifecycle_total(renewal, 24, "USD", calculation_id="calc_test", as_of=AS_OF).formula.endswith("+ 500 × 1 in month 13")
    late = option(line("Support", "20", "monthly", start_month=30))
    assert lifecycle_total(late, 24, "USD", calculation_id="calc_test", as_of=AS_OF).formula.endswith("+ 20 × 1 × 0 months from month 30")


def test_escalation_is_two_lines_with_start_months_and_terms():
    year_one = line("Rent year 1", "100", "monthly", term_months=12)
    year_two = line("Rent year 2", "110", "monthly", start_month=13, term_months=12)
    assert total(option(year_one, year_two), 24) == "2520.00"
    assert total(option(year_one, year_two), 18) == "1860.00"


def test_new_terms_leave_existing_lines_and_their_saved_json_unchanged():
    plain = line("Supplies", "50", "monthly")
    component = CostComponent.model_validate(plain)
    assert "term_months" not in component.model_dump(mode="json") and "start_month" not in component.model_dump(mode="json")
    dumped = option(plain).model_dump(mode="json")
    assert "tax_rates" not in dumped and "exchange_rates" not in dumped
    brief = DraftBrief(revision=1, title="t", question="q", goal="g", currency="USD", horizon_months=36, options=[option(plain)])
    assert "present_value_rate" not in brief.model_dump(mode="json")
    calculation = lifecycle_total(option(plain), 36, "USD", calculation_id="calc_test", as_of=AS_OF)
    assert "present_value" not in calculation.model_dump(mode="json")
    assert calculation.formula == "0 × 1 + 0 × 1 + 0 × 1 × 36 months + 0 × 1 × 36 months + 0 × 1 + 50 × 1 × 36 months"
    rows, _ = comparison_data(brief, as_of=AS_OF)
    assert "present_value" not in rows[0] and rows[0]["caveat"] == "Entered costs are arithmetic inputs, not independently verified supplier facts."


# --- Tax rate lines -------------------------------------------------------------------------------------------------------


def test_a_tax_follows_its_lines_schedule_and_a_discount_lowers_the_taxed_amount():
    monthly = option(line("Service", "50", "monthly", kind="recurring"), line("Loyalty credit", "10", "monthly", kind="discount"),
                     tax_rates=[tax("8.875", "cost_service", "cost_loyalty_credit")])
    calculation = lifecycle_total(monthly, 12, "USD", calculation_id="calc_test", as_of=AS_OF)
    assert calculation.output == cents(Fraction(480) * (1 + Fraction("8.875") / 100))
    assert calculation.formula.endswith("+ 8.875% × 480 (Sales tax)")
    credit_only = option(line("Service", "50", "monthly", kind="recurring"), line("Loyalty credit", "10", "monthly", kind="discount"),
                         tax_rates=[tax("10", "cost_loyalty_credit")])
    calculation = lifecycle_total(credit_only, 12, "USD", calculation_id="calc_test", as_of=AS_OF)
    assert calculation.output == "468.00" and calculation.formula.endswith("− 10% × 120 (Sales tax)")


def test_two_taxes_on_one_line_add_and_a_tax_on_an_unknown_line_leaves_the_total_open():
    two = option(line("Printer", "1000", kind="upfront"), tax_rates=[tax("6", "cost_printer"), tax("2.5", "cost_printer", identity="tax_county")])
    assert total(two, 12) == "1085.00"
    open_line = option(line("Printer", "1000", kind="upfront"), line("Installation", None, kind="installation"),
                       tax_rates=[tax("8", "cost_printer", "cost_installation")])
    calculation = lifecycle_total(open_line, 12, "USD", calculation_id="calc_test", as_of=AS_OF)
    assert calculation.output is None and calculation.known_subtotal == "1080.00"


def test_a_tax_on_open_lines_only_is_not_listed_and_its_unit_weight_includes_the_tax():
    open_only = option(line("Installation", None, kind="installation"), tax_rates=[tax("8", "cost_installation")])
    calculation = lifecycle_total(open_only, 12, "USD", calculation_id="calc_test", as_of=AS_OF)
    assert "Sales tax" not in calculation.formula and not any(item.unit == "percent" for item in calculation.inputs)
    bounds = cost_bounds(open_only, "USD", 12, as_of=AS_OF)
    installation = next(entry for entry in bounds.open if entry.lines[0].id == "cost_installation")
    assert installation.units == Decimal("1.08")


@pytest.mark.parametrize("fields", [
    {"tax_rates": [tax("8", "cost_unknown_line")]}, {"tax_rates": [tax("8", "cost_printer", "cost_printer")]},
    {"tax_rates": [tax("0", "cost_printer")]}, {"tax_rates": [tax("100.5", "cost_printer")]},
    {"tax_rates": [tax("8", "cost_printer"), tax("2", "cost_printer")]},
    {"exchange_rates": [exchange("USD", "USD", "1")]}, {"exchange_rates": [exchange("EUR", "USD", "0")]},
    {"exchange_rates": [exchange("EUR", "USD", "1.08"), {**exchange("EUR", "USD", "1.1"), "id": "rate_second"}]},
    {"tax_rates": [tax("8", "cost_printer")], "exchange_rates": [{**exchange("EUR", "USD", "1.08"), "id": "tax_sales"}]},
])
def test_rate_lines_are_validated_at_the_boundary(fields):
    with pytest.raises(ValidationError):
        option(line("Printer", "1000", kind="upfront"), **fields)


def test_a_rate_line_dated_after_the_valuation_date_is_refused():
    future_tax = option(line("Printer", "1000", kind="upfront"), tax_rates=[tax("8", "cost_printer", rate_date="2026-12-01")])
    with pytest.raises(CalculationError, match="dated 2026-12-01, after the valuation date 2026-11-29"):
        total(future_tax, 12)
    future_rate = option(line("Shipping", "40", currency="EUR"), exchange_rates=[exchange("EUR", "USD", "1.08", "2026-11-30")])
    with pytest.raises(CalculationError, match="after the valuation date"):
        total(future_rate, 12)
    assert total(option(line("Printer", "1000", kind="upfront"), tax_rates=[tax("8", "cost_printer", rate_date="2026-11-29")]), 12) == "1080.00"


# --- Exchange rate lines and the engine's convert operation --------------------------------------------------------------


def test_a_rate_into_another_currency_does_not_convert_and_an_excluded_foreign_line_needs_no_rate():
    shipping = line("Shipping", "40", currency="EUR")
    with pytest.raises(CurrencyConversionRequired):
        total(option(shipping, exchange_rates=[exchange("EUR", "GBP", "0.85")]), 12)
    with pytest.raises(CurrencyConversionRequired):
        total(option(shipping, exchange_rates=[exchange("USD", "EUR", "0.925")]), 12)
    excluded = line("Shipping", None, currency="EUR", status="excluded")
    calculation = lifecycle_total(option(excluded), 12, "USD", calculation_id="calc_test", as_of=AS_OF)
    assert calculation.output is None and calculation.known_subtotal == "0.00"


def test_a_converted_and_taxed_recurring_line_counts_each_charge():
    service = line("Service", "25.5", "quarterly", currency="EUR", kind="recurring")
    converted = option(service, exchange_rates=[exchange("EUR", "USD", "1.0832")], tax_rates=[tax("20", "cost_service")])
    expected = Fraction("25.5") * Fraction("1.0832") * 4 * Fraction(120, 100)
    calculation = lifecycle_total(converted, 12, "USD", calculation_id="calc_test", as_of=AS_OF)
    assert calculation.output == cents(expected)
    assert calculation.flags == ["final currency rounding"]
    assert [item.unit for item in calculation.inputs][-3:] == ["EUR", "percent", "USD/EUR"]


def test_convert_takes_an_amount_and_a_rate_for_its_currency():
    euros = Operand(amount="40", unit="EUR", kind="money")
    rate = Operand(amount="1.08", unit="USD/EUR", kind="rate")
    assert evaluate(Operation(operation="convert", operands=[euros, rate])) == ("43.20", "USD", [])
    for operands, message in [([euros, Operand(amount="1.08", unit="USD/GBP", kind="rate")], "target/source"),
                              ([Operand(amount="40", unit="dimensionless", kind="quantity"), rate], "target/source"),
                              ([euros, Operand(amount="1.08", unit="dollars/EUR", kind="rate")], "target/source"),
                              ([euros, rate, rate], "exactly one amount")]:
        with pytest.raises(CalculationError, match=message):
            evaluate(Operation(operation="convert", operands=operands))


# --- Break-even and the one-time and monthly split ------------------------------------------------------------------------


def test_break_even_keeps_linear_quotes_and_counts_their_conversions_and_taxes():
    first = option(line("Printer", "1000", kind="upfront"), line("Supplies", "50", "monthly", kind="recurring"),
                   tax_rates=[tax("10", "cost_printer")])
    second = option(line("Printer", "1000", kind="upfront", currency="EUR"), line("Supplies", "20", "monthly", kind="recurring"),
                    option_id="option_y", exchange_rates=[exchange("EUR", "USD", "1.5")])
    assert cost_schedule(first, "USD", as_of=AS_OF) == (Decimal("1100"), Decimal("50"))
    calculation = break_even(first, second, "USD", as_of=AS_OF)
    assert Decimal(calculation.output).quantize(Decimal("0.000001")) == Decimal("13.333333")  # (1500 − 1100) ÷ (50 − 20)
    units = [(item.amount, item.unit) for item in calculation.inputs]
    assert ("10", "percent") in units and ("1.5", "USD/EUR") in units and ("1000", "EUR") in units


@pytest.mark.parametrize("terms", [{"frequency": "annual"}, {"frequency": "quarterly"}, {"frequency": "monthly", "term_months": 12},
                                   {"frequency": "monthly", "start_month": 2}, {"frequency": "once", "start_month": 3}])
def test_a_schedule_without_a_one_time_and_monthly_split_is_refused_by_break_even(terms):
    first = option(line("Plan", "100", **terms))
    second = option(line("Plan", "50", "monthly"), option_id="option_y")
    with pytest.raises(CalculationError, match="one-time and monthly split"):
        break_even(first, second, "USD", as_of=AS_OF)


# --- The present-value sensitivity in the report --------------------------------------------------------------------------


def priced_brief(horizon: int, rate: str | None, *options: Option) -> DraftBrief:
    return DraftBrief(revision=1, title="t", question="q", goal="g", currency="USD", horizon_months=horizon, options=list(options),
                      present_value_rate=rate)


BUY = option(line("Printer", "10000", kind="upfront"), line("Supplies", "50", "monthly", kind="recurring"), option_id="option_buy", label="Buy")
LEASE = option(line("Lease", "140", "monthly", kind="recurring"), option_id="option_lease", label="Lease")


@pytest.mark.parametrize(("horizon", "rate", "reported"), [(24, "6", False), (25, "6", True), (120, "6", True), (120, None, False)])
def test_a_present_value_is_reported_beside_the_total_only_over_24_months_at_an_owners_rate(horizon, rate, reported):
    rows, calculations = comparison_data(priced_brief(horizon, rate, BUY, LEASE), as_of=AS_OF)
    for row, calculation in zip(rows, calculations):
        assert row["total"] == calculation["output"] is not None
        assert ("present_value" in row) is reported and ("present_value" in calculation) is reported
        if reported:
            assert row["present_value"] == calculation["present_value"]["value"]
            assert calculation["present_value"]["annual_rate"] == rate
            assert f"Present value at the owner's {rate}% a year: USD {row['present_value']}" in row["caveat"]


def test_an_incomplete_total_gets_no_present_value():
    unpriced = option(line("Lease", None, "monthly", kind="recurring"), option_id="option_lease", label="Lease")
    rows, calculations = comparison_data(priced_brief(120, "6", BUY, unpriced), as_of=AS_OF)
    assert "present_value" in rows[0] and "present_value" not in rows[1] and "present_value" not in calculations[1]
    with pytest.raises(CalculationError, match="complete nominal total"):
        present_value(unpriced, 120, "USD", "6", as_of=AS_OF)


def test_the_note_says_whether_discounting_changes_the_lowest_cost_option():
    rows, _ = comparison_data(priced_brief(120, "6", BUY, LEASE), as_of=AS_OF)
    insights = {"cost_frontier_option_ids": ["option_buy"], "dominated_option_ids": ["option_lease"], "cost_comparison_blocker": None}
    note = present_value_note(priced_brief(120, "6", BUY, LEASE), rows, insights)
    assert note.startswith("Present value at the owner's 6% a year, each charge discounted from the start of its month: "
                           "Buy USD 14526.19 (nominal USD 16000.00); Lease USD 12673.33 (nominal USD 16800.00).")
    assert note.endswith("At this rate the lowest present value belongs to Lease, so discounting would change which option costs least.")
    rows, _ = comparison_data(priced_brief(36, "6", BUY, LEASE), as_of=AS_OF)
    insights = {"cost_frontier_option_ids": ["option_lease"], "dominated_option_ids": ["option_buy"], "cost_comparison_blocker": None}
    assert present_value_note(priced_brief(36, "6", BUY, LEASE), rows, insights).endswith(
        "Discounting at this rate does not change which option costs least.")
    blocked = {**insights, "cost_comparison_blocker": "unresolved_options"}
    assert present_value_note(priced_brief(36, "6", BUY, LEASE), rows, blocked).endswith("The comparison ranks the nominal totals.")
    assert present_value_note(priced_brief(36, None, BUY, LEASE), comparison_data(priced_brief(36, None, BUY, LEASE), as_of=AS_OF)[0], insights) is None


def test_a_negative_present_value_is_signed_and_a_zero_one_is_not():
    credit_first = option(line("Credit", "99", kind="discount"), line("Final payment", "100", start_month=120))
    assert total(credit_first, 120) == "1.00"
    value = present_value(credit_first, 120, "USD", "6", as_of=AS_OF).value
    assert value == cents(-99 + 100 * (1 / (1 + Fraction(6, 1200))) ** 119) and value.startswith("-")
    assert present_value(option(), 120, "USD", "6", as_of=AS_OF).value == "0.00"


# --- Properties -------------------------------------------------------------------------------------------------------------

FREQUENCIES = st.sampled_from(["once", "monthly", "quarterly", "annual"])


@st.composite
def schedules(draw):
    frequency = draw(FREQUENCIES)
    start = draw(st.one_of(st.none(), st.integers(1, 120)))
    term = None if frequency == "once" else draw(st.one_of(st.none(), st.integers(1, 10).map(lambda count: count * PERIODS[frequency])))
    return frequency, start, term, draw(st.integers(1, 120))


@settings(max_examples=400, deadline=None, derandomize=True)
@given(schedules(), st.decimals(0, 10000, places=2).map(str), st.decimals(0, 1000, places=3).map(str))
def test_a_line_counts_once_for_each_month_that_starts_one_of_its_billing_periods(schedule, amount, quantity):
    frequency, start, term, horizon = schedule
    component = CostComponent.model_validate(line("Plan", amount, frequency, quantity=quantity, start_month=start, term_months=term))
    expected = months_by_hand(frequency, start or 1, term, horizon)
    assert list(charge_months(component, horizon)) == expected
    item = Option(id="option_x", label="X", provenance="user_supplied", cost_components=[component])
    assert total(item, horizon) == cents(Fraction(amount) * Fraction(quantity) * len(expected))


@settings(max_examples=300, deadline=None, derandomize=True)
@given(st.sampled_from(["monthly", "quarterly", "annual"]), st.decimals(0, 30, places=1).map(str))
def test_a_month_unit_on_a_recurring_line_is_refused_exactly_when_its_quantity_is_not_its_period(frequency, quantity):
    component = CostComponent.model_validate(line("Plan", "10", frequency, quantity=quantity, unit="month"))
    if Decimal(quantity) in (0, PERIODS[frequency]):
        assert len(charge_months(component, 24)) == len(months_by_hand(frequency, 1, None, 24))
    else:
        with pytest.raises(AmbiguousQuoteTerms):
            charge_months(component, 24)


@st.composite
def taxed_quotes(draw):
    count = draw(st.integers(1, 5))
    lines = [line(f"Line {index}", str(draw(st.decimals(0, 5000, places=2))), draw(FREQUENCIES),
                  kind=draw(st.sampled_from(["other", "discount"])) if index else "other",
                  currency=draw(st.sampled_from(["USD", "EUR"]))) for index in range(count)]
    taxes = [tax(str(draw(st.decimals("0.001", 30, places=3))), *sorted(draw(st.sets(st.sampled_from([item["id"] for item in lines]), min_size=1))),
                 identity=f"tax_{index}") for index in range(draw(st.integers(0, 3)))]
    return lines, taxes, str(draw(st.decimals("0.0001", 3, places=4))), draw(st.integers(1, 60))


@settings(max_examples=300, deadline=None, derandomize=True)
@given(taxed_quotes())
def test_converted_and_taxed_totals_equal_exact_rational_arithmetic(quote):
    lines, taxes, rate, horizon = quote
    item = Option(id="option_x", label="X", provenance="user_supplied", cost_components=lines, tax_rates=taxes,
                  exchange_rates=[exchange("EUR", "USD", rate)])
    expected = Fraction(0)
    for entry in lines:
        value = Fraction(entry["amount"]) * len(months_by_hand(entry["frequency"], 1, None, horizon))
        value *= Fraction(rate) if entry["currency"] == "EUR" else 1
        value *= 1 + sum(Fraction(rate_line["percent"]) / 100 for rate_line in taxes if entry["id"] in rate_line["applies_to"])
        expected += -value if entry["kind"] == "discount" else value
    if expected < 0:
        with pytest.raises(CalculationError, match="negative"):
            total(item, horizon)
    else:
        assert total(item, horizon) == cents(expected)


@settings(max_examples=200, deadline=None, derandomize=True)
@given(st.lists(schedules(), min_size=1, max_size=4), st.decimals("0.01", 25, places=2).map(str), st.integers(25, 120))
def test_the_present_value_discounts_each_charge_from_the_start_of_its_month(lines, rate, horizon):
    components = [line(f"Plan {index}", str(10 * (index + 1)), frequency, start_month=start, term_months=term)
                  for index, (frequency, start, term, _) in enumerate(lines)]
    item = Option(id="option_x", label="X", provenance="user_supplied", cost_components=components)
    factor = 1 / (1 + Fraction(rate) / 1200)
    expected = sum(Fraction(entry["amount"]) * factor ** (month - 1) for entry in components
                   for month in months_by_hand(entry["frequency"], entry.get("start_month") or 1, entry.get("term_months"), horizon))
    discounted = present_value(item, horizon, "USD", rate, as_of=AS_OF)
    assert discounted.value == cents(expected)
    assert Decimal(discounted.value) <= Decimal(total(item, horizon))


# --- Through the report and a whole meeting ------------------------------------------------------------------------------


def test_an_open_quarterly_charge_is_asked_for_as_quarterly_with_its_price_per_quarter():
    from round_robin.reports.insights import decision_insights
    from round_robin.reports.questions import rank_question_worklist

    complete = option(line("Printer", "1000", kind="upfront"), line("Supplies", "50", "monthly", kind="recurring"),
                      option_id="option_a", label="Amber")
    open_plan = option(line("Printer", "1000", kind="upfront"), line("Service plan", None, "quarterly", kind="maintenance"),
                       option_id="option_b", label="Cobalt")
    brief = priced_brief(12, None, complete, open_plan)
    rows, _ = comparison_data(brief, as_of=AS_OF)
    requests = rank_question_worklist(brief, rows, decision_insights(brief, rows), as_of=AS_OF, chosen=None).requests
    plan = next(item for item in requests if "Service plan" in item["question"])
    assert "Confirm the quarterly amount in USD and quantity 1." in plan["request_text"]
    # Cobalt's subtotal is USD 1000, Amber's total USD 1600: four quarterly charges of USD 150 would match it.
    assert "A USD 600.00 increase for Service plan over the horizon (USD 150 per unit per quarter) would match Amber at USD 1600.00." in plan["affected_conclusion"]


def test_a_quote_with_annual_charges_is_explained_without_a_one_time_and_monthly_split():
    from round_robin.reports.insights import decision_insights
    from round_robin.reports.tradeoffs import explain_tradeoff

    annual = option(line("Printer", "1000", kind="upfront"), line("Maintenance contract", "600", "annual", kind="maintenance"),
                    option_id="option_a", label="Amber")
    monthly = option(line("Printer", "1500", kind="upfront"), line("Supplies", "20", "monthly", kind="recurring"),
                     option_id="option_b", label="Cobalt")
    brief = priced_brief(24, None, annual, monthly)
    rows, _ = comparison_data(brief, as_of=AS_OF)
    narrative, scenarios = explain_tradeoff(brief, rows, decision_insights(brief, rows), as_of=AS_OF, question=None, lead_option_id=None,
                                            viable_cost_ranges={}, quoted_cost_ranges={}, chosen=None)
    assert narrative["tradeoff"] == "At 24 months, Cobalt totals USD 1980.00 and Amber totals USD 2200.00. Cobalt costs USD 220 less at this horizon."
    # Month 13 brings Amber's second annual charge: before it Amber costs less, from it Cobalt does. No break-even is claimed.
    assert narrative["what_would_change_answer"] == ("At month 13, Cobalt has the lowest eligible cost at USD 1760.00. "
                                                     "At month 12, Amber has the lowest eligible cost at USD 1600.00.")
    assert narrative["next_action"] == "Confirm whether your planned term falls on the month 13 or month 12 side of this change."
    assert [item["operation"] for item in scenarios] == ["lifecycle_total"] * 4


def test_a_meeting_with_quote_terms_publishes_its_rates_as_evidence_and_its_present_values(tmp_path):
    from backend.tests.register.register_support import golden_brief, golden_option, make_factory, run_simulated
    from round_robin.api.assessments import assessment_view
    from round_robin.database.models import EvidenceRecord, Run

    first = golden_option("option_a", "Amber", upfront="1000", monthly="50")
    second = golden_option("option_b", "Cobalt", upfront="1600", monthly="20")
    first["cost_components"].append(line("Shipping", "40", currency="EUR", source_ref="quote_option_a"))
    first["exchange_rates"] = [exchange("EUR", "USD", "1.08", "2026-01-02")]
    first["tax_rates"] = [{**tax("8", "cost_option_a_upfront", rate_date="2026-01-02"), "source_ref": "passage_sales_tax"}]
    second["cost_components"].append(line("Maintenance contract", "120", "annual", source_ref="quote_option_b"))
    data = golden_brief("Label printer", "Which printer?", "Print labels", [first, second], horizon=36,
                        requirements=[("requirement_goal", "Prints shipping labels")]).model_dump(mode="json")
    data["present_value_rate"] = "6"
    factory = make_factory(tmp_path / "db")
    meeting = run_simulated(factory, brief=DraftBrief.model_validate(data))
    report = meeting.report
    assert meeting.run.status == "completed" and report is not None
    rows = {row["option_id"]: row for row in report["comparison"]}
    calculations = {item["id"]: item for item in report["calculations"]}
    # Amber: 1000 + 80 tax, 50 a month and the EUR 40 shipping at 1.08; Cobalt: 1600, 20 a month and 120 a year.
    assert (rows["option_a"]["total"], rows["option_b"]["total"]) == ("2923.20", "2680.00")
    assert all(rows[key]["present_value"] == calculations[rows[key]["calculation_id"]]["present_value"]["value"] for key in rows)
    inputs = {(item["unit"], item["source_ref"]) for item in calculations[rows["option_a"]["calculation_id"]]["inputs"]}
    with factory() as session:
        evidence = {row.id: row.content for row in session.query(EvidenceRecord).filter(EvidenceRecord.run_id == meeting.run_id)}
        aliases = session.get(Run, meeting.run_id).configuration["source_aliases"]
        targets = assessment_view(session, session.get(Run, meeting.run_id))["targets"]
    assert {("percent", aliases["passage_sales_tax"]), ("USD/EUR", aliases["rate_reference"]), ("EUR", aliases["quote_option_a"])} <= inputs
    assert {source for _, source in inputs} <= set(report["evidence_ids"])
    assert '"exchange_rate": {"from_currency": "EUR"' in evidence[aliases["rate_reference"]]["text"]
    assert '"tax_rate": {"applies_to": ["cost_option_a_upfront"]' in evidence[aliases["passage_sales_tax"]]["text"]
    costs = next(item for item in targets if item["target_type"] == "option_costs" and item["option_id"] == "option_a")
    assert {aliases["passage_sales_tax"], aliases["rate_reference"]} <= set(costs["reference_ids"])
    assert any(reason.startswith("Present value at the owner's 6% a year") for reason in report["main_reasons"])


def test_a_follow_up_that_changes_only_the_present_value_rate_says_so(tmp_path):
    from sqlalchemy import select

    from backend.tests.register.register_support import drain, golden_brief, golden_option, make_factory, seed
    from round_robin.database.models import ReportVersion, Run

    def brief(rate: str) -> DraftBrief:
        data = golden_brief("Printer", "Buy or lease?", "Print labels", [golden_option("option_buy", "Buy", upfront="10000", monthly="50"),
                                                                          golden_option("option_lease", "Lease", monthly="140")],
                            horizon=36, requirements=[("requirement_goal", "Prints shipping labels")]).model_dump(mode="json")
        return DraftBrief.model_validate({**data, "present_value_rate": rate})

    factory = make_factory(tmp_path / "db")
    parent_id = seed(factory, brief=brief("6"), suffix="parent")
    drain(factory)
    children = {rate: seed(factory, brief=brief(rate), suffix=f"child_{rate}") for rate in ("8", "6")}
    with factory() as session, session.begin():
        parent = session.get(Run, parent_id)
        for child_id in children.values():
            child = session.get(Run, child_id)
            child.parent_run_id, child.meeting_id = parent_id, parent.meeting_id
    drain(factory)
    with factory() as session:
        summaries = {rate: session.scalar(select(ReportVersion).where(ReportVersion.run_id == child_id)).content["change_summary"]
                     for rate, child_id in children.items()}
    # Only the rate differs from the parent's brief, so it is the one input change the summary names.
    assert [change for change in summaries["8"] if "; dependent conclusions" in change] == [
        "Present-value rate changed; dependent conclusions were recomputed for this run."]
    assert not any("; dependent conclusions" in change for change in summaries["6"])


# --- Saved shapes and their checks ------------------------------------------------------------------------------------


def test_a_present_value_is_signed_only_below_zero_and_always_sits_beside_a_total():
    from round_robin.schemas.evidence import Calculation, PresentValue
    from round_robin.schemas.reports import OptionComparison

    assert PresentValue(annual_rate="6", value="-12.50", method="m").value == "-12.50"
    for value in ("-0.00", "-0", "+1.00", "1e3", "-1" + "0" * 31):
        with pytest.raises(ValidationError):
            PresentValue(annual_rate="6", value=value, method="m")
    calculation = lifecycle_total(BUY, 120, "USD", calculation_id="calc_test", as_of=AS_OF)
    discounted = present_value(BUY, 120, "USD", "6", as_of=AS_OF)
    with pytest.raises(ValidationError, match="complete nominal total"):
        Calculation.model_validate({**calculation.model_dump(), "output": None, "present_value": discounted.model_dump()})
    row = {"option_id": "option_buy", "label": "Buy", "role": "candidate", "total": None, "known_subtotal": "0", "currency": "USD",
           "horizon_months": 120, "calculation_id": "calc_test", "caveat": "c", "present_value": "1.00"}
    with pytest.raises(ValidationError, match="complete nominal total"):
        OptionComparison.model_validate(row)


def test_a_published_report_must_carry_its_calculations_present_value():
    from round_robin.schemas.runtime import RuntimeDecisionReport

    from backend.tests.register.register_support import golden_brief, golden_option, publish_stub

    brief = golden_brief("Printer", "Buy or lease?", "Print labels", [golden_option("option_buy", "Buy", upfront="10000", monthly="50"),
                                                                       golden_option("option_lease", "Lease", monthly="140")],
                         horizon=120).model_dump(mode="json")
    brief["present_value_rate"] = "6"
    report = publish_stub(brief, chosen=None)
    RuntimeDecisionReport.model_validate(report)
    for change in ({"present_value": "14526.18"}, {"present_value": None}):
        altered = {**report, "comparison": [{**report["comparison"][0], **change}, *report["comparison"][1:]]}
        with pytest.raises(ValidationError, match="present value must match"):
            RuntimeDecisionReport.model_validate(altered)


def test_an_unexpected_calculation_error_keeps_the_generic_reason(monkeypatch):
    from round_robin.orchestration import reporting

    def broken(*args, **kwargs):
        raise ValueError("not a calculation error")

    monkeypatch.setattr(reporting, "lifecycle_total", broken)
    rows, _ = comparison_data(priced_brief(12, None, BUY), as_of=AS_OF)
    assert rows[0]["missing_components"] == ["Cost calculation unavailable; check units and currencies."]


def test_an_open_lines_weight_is_its_units_with_its_taxes_and_none_without_a_single_value():
    from round_robin.research.calculator import open_costs

    open_lines = option(line("Service", None, "quarterly", quantity="2"), line("Shipping", None, currency="EUR", status="excluded"),
                        line("Plan", None, "monthly", quantity="12", unit="month", status="excluded"),
                        line("Renewal", "300", "annual", quote_valid_until="2026-01-01", source_ref="quote_old"),
                        tax_rates=[tax("10", "cost_service", "cost_renewal")])
    units = {entry.lines[0].id: entry.units for entry in open_costs(open_lines, 24, as_of=AS_OF, currency="USD")}
    assert units == {"cost_service": Decimal("17.6"), "cost_shipping": None, "cost_plan": None, "cost_renewal": Decimal("2.2")}


# --- Preflight sizes the packet the run sends ------------------------------------------------------------------------------
#
# Preflight, Start and a clarification size the proposal packet before admission (api/preflight.py input_packet_error).
# Rate lines cite sources too, so every quote fact must cite its passage's evidence ID in the packet preflight sizes, as
# in the run's packets, and that packet must carry the run's cost date. The runs here get production-length IDs (run_ and
# 32 hex characters, as database/services.py new_id makes them): every passage carries its run's ID, and a short test ID
# would shorten the run's packets and hide an undercount.


def rate_line_brief(*, rates: bool, tax_alias: str = "passage_sales_tax", rate_alias: str = "rate_reference", taxes: int = 1) -> dict:
    """Two printers; with ``rates``, Amber adds a EUR shipping line, its EUR to USD rate and ``taxes`` sales taxes."""
    from backend.tests.register.register_support import golden_brief, golden_option

    first = golden_option("option_a", "Amber", upfront="1000", monthly="50")
    second = golden_option("option_b", "Cobalt", upfront="1600", monthly="20")
    if rates:
        first["cost_components"].append(line("Shipping", "40", currency="EUR", source_ref="quote_option_a"))
        first["exchange_rates"] = [{**exchange("EUR", "USD", "1.08", "2026-01-02"), "source_ref": rate_alias}]
        first["tax_rates"] = [{**tax("8", "cost_option_a_upfront", rate_date="2026-01-02", identity=f"tax_{index}"),
                               "source_ref": f"{tax_alias}{index}" if taxes > 1 else tax_alias} for index in range(taxes)]
    return golden_brief("Label printer", "Which printer?", "Print labels", [first, second], horizon=36,
                        requirements=[("requirement_goal", "Prints shipping labels")]).model_dump(mode="json")


SHAPES = {"no_rate_lines": {"rates": False}, "tax_and_exchange_rate": {"rates": True},
          "three_taxes_short_aliases": {"rates": True, "tax_alias": "txa", "rate_alias": "rra", "taxes": 3}}


def encoded_size(value) -> int:
    """Bytes as the packet ceiling counts them (providers.base ProviderRequest.packet)."""
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode())


def brief_day(data: dict) -> str:
    from round_robin.database.models import utcnow

    return utcnow().astimezone(ZoneInfo(data["timezone"])).date().isoformat()


@pytest.fixture
def packets(monkeypatch):
    """Every packet this process builds, as (step ID, stage, packet)."""
    from round_robin.providers import base

    recorded, real = [], base.ProviderRequest.packet

    def recording(self):
        packet = real(self)
        recorded.append((self.step_id, self.stage, packet))
        return packet

    monkeypatch.setattr(base.ProviderRequest, "packet", recording)
    return recorded


def preflight_packet(packets: list, data: dict) -> dict:
    from round_robin.api.preflight import input_packet_error

    assert input_packet_error(None, "meeting_rates", "owner_test", data, [], []) is None
    return [packet for step, _, packet in packets if step == "step_preflight"][-1]


def run_with_production_id(tmp_path, data: dict):
    from backend.tests.register.register_support import make_factory, run_simulated

    return run_simulated(make_factory(tmp_path / "db"), brief=DraftBrief.model_validate(data), suffix=uuid4().hex)


@pytest.mark.parametrize("shape", SHAPES)
def test_preflight_sizes_the_brief_calculations_and_date_the_run_sends(packets, tmp_path, shape):
    data = rate_line_brief(**SHAPES[shape])
    day = brief_day(data)
    sized = preflight_packet(packets, data)
    evidence = {item["id"] for item in sized["evidence"]}
    cited = {entry["source_ref"] for option in sized["brief"]["options"] for _, entry in quote_facts(option)}
    inputs = {item["source_ref"] for calculation in sized["calculations"] for item in calculation["inputs"]}
    assert cited and inputs and cited | inputs <= evidence, "preflight sized a packet that cites the owner's aliases"
    packets.clear()
    meeting = run_with_production_id(tmp_path, data)
    sent = [(stage, packet) for _, stage, packet in packets if stage in {"intake", "proposal"}]
    assert meeting.run.status == "completed" and {stage for stage, _ in sent} == {"intake", "proposal"}
    same_day = day == brief_day(data)
    for stage, packet in sent:
        # The run's cost date, unless the brief's day ended while the test ran.
        assert packet["cost_as_of"] is not None and (packet["cost_as_of"] == sized["cost_as_of"] or not same_day), stage
        # The quote facts and their calculations are sized exactly as sent, and the run's passages are not longer.
        for key in ("brief", "calculations"):
            assert encoded_size(packet[key]) == encoded_size(sized[key]), (stage, key)
        assert encoded_size(packet["evidence"]) <= encoded_size(sized["evidence"]), stage
        assert encoded_size(packet) <= encoded_size(sized), stage


@pytest.mark.parametrize("shape", SHAPES)
def test_a_brief_that_preflight_admits_at_the_initial_ceiling_runs(packets, tmp_path, monkeypatch, shape):
    from round_robin.api.preflight import input_packet_error
    from round_robin.providers import base

    data = rate_line_brief(**SHAPES[shape])
    ceiling = encoded_size(preflight_packet(packets, data))
    # packet_ceilings reads the initial ceiling each time a packet is built, by preflight and by the run.
    monkeypatch.setattr(base, "MAX_INITIAL_PACKET_BYTES", ceiling - 1)
    assert input_packet_error(None, "meeting_rates", "owner_test", data, [], [])[0] == "context_limit_packet_bytes"
    monkeypatch.setattr(base, "MAX_INITIAL_PACKET_BYTES", ceiling)
    assert input_packet_error(None, "meeting_rates", "owner_test", data, [], []) is None
    meeting = run_with_production_id(tmp_path, data)
    failures = [(step.stage, step.error_code) for step in meeting.steps if step.status == "failed"]
    assert (meeting.run.status, meeting.run.stop_reason, failures) == ("completed", "protocol_complete", [])


def test_plan_input_evidence_returns_the_brief_bound_to_its_evidence_and_keeps_the_owners_aliases_in_the_passages():
    from round_robin.orchestration.controller import plan_input_evidence

    data = rate_line_brief(rates=True)
    snapshot = copy.deepcopy(data)
    brief, _, records, aliases = plan_input_evidence(None, data, run_id="run_" + "0" * 32, meeting_id="meeting_rates",
                                                     owner_id="owner_test", manifest=[])
    original = {(option["id"], entry["id"]): entry["source_ref"] for option in data["options"] for _, entry in quote_facts(option)}
    bound = {(option["id"], entry["id"]): entry["source_ref"] for option in brief["options"] for _, entry in quote_facts(option)}
    assert bound == {key: aliases[alias] for key, alias in original.items()}
    assert set(bound.values()) == {identity for identity, _, _ in records}
    # The passages state what the owner entered, aliases included.
    texts = {identity: text for identity, text, _ in records}
    assert all(f'"source_ref": "{alias}"' in texts[identity] for alias, identity in aliases.items())
    assert {"rate_reference", "passage_sales_tax"} <= set(aliases)
    assert data == snapshot, "the caller's brief is not changed"


def test_an_oversized_structured_quote_of_rate_lines_is_refused_before_admission():
    from round_robin.api.preflight import input_packet_error

    data = rate_line_brief(rates=False)
    data["options"][0]["tax_rates"] = [{**tax("1", "cost_option_a_upfront", identity=f"tax_{index}"), "label": "Regional levy " * 30,
                                        "source_ref": "quote_levies"} for index in range(10)]
    code, message = input_packet_error(None, "meeting_rates", "owner_test", data, [], [])
    assert code == "context_limit_structured_quote"
    assert "exceeds 2,000 characters" in message and "Split its cost and rate lines" in message


def test_quote_sources_are_bound_to_evidence_ids_in_one_place():
    """The binding once had three copies, and preflight's missed the rate lines, so preflight sized a packet that cited
    the owner's aliases; plan_input_evidence now holds the only assignment of a source_ref in the product code."""
    import ast
    from pathlib import Path

    import round_robin

    found = []
    for path in sorted(Path(round_robin.__file__).parent.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        functions = [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for node in ast.walk(tree):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, (ast.AugAssign, ast.AnnAssign)) else []
            if any(isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant) and target.slice.value == "source_ref"
                   for target in targets):
                enclosing = min((item for item in functions if item.lineno <= node.lineno <= item.end_lineno),
                                key=lambda item: item.end_lineno - item.lineno)
                found.append((path.name, enclosing.name))
    assert found == [("controller.py", "plan_input_evidence")]
