"""The harvested deterministic core is re-exported unchanged (rd-2-decide-rule; IMPROVEMENT_PLAN 3.1 and 3.2 "Keep (harvest)").

domain/money.py and domain/calculator.py export only the very objects of the legacy modules they were harvested from, and
decision/readiness.py exports those of reports/readiness.py plus the Council's own additions (COUNCIL_ADDITIONS), so the
harvested names behave as before by construction.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

import round_robin.reports.readiness as legacy_readiness
import round_robin.research.calculator as legacy_calculator
import round_robin.research.currencies as legacy_currencies
import round_robin.schemas.briefs as legacy_briefs
import round_robin.schemas.common as legacy_common
import round_robin.schemas.evidence as legacy_evidence
from round_robin.decision import readiness
from round_robin.deliberation import eliminate
from round_robin.deliberation.decide import decide
from round_robin.domain import calculator, money
from round_robin.domain.frame import Budget

from backend.tests.council.council_support import attest, board, criterion, line, make_frame, option, seat

COUNCIL_ADDITIONS = {"READY_REASON"}


@pytest.mark.parametrize("module, sources, added", [
    (money, (legacy_common, legacy_currencies), set()),
    (calculator, (legacy_calculator, legacy_briefs, legacy_evidence), set()),
    (readiness, (legacy_readiness,), COUNCIL_ADDITIONS),
])
def test_every_harvested_name_is_the_legacy_object_itself(module, sources, added):
    harvested = [name for name in module.__all__ if name not in added]
    assert set(module.__all__) - set(harvested) == added
    for name in harvested:
        source = next(item for item in sources if hasattr(item, name))
        assert getattr(module, name) is getattr(source, name), name


def test_the_calculator_re_export_covers_every_public_function_and_class_of_the_legacy_calculator():
    public = {name for name, value in vars(legacy_calculator).items()
              if not name.startswith("_") and getattr(value, "__module__", None) == legacy_calculator.__name__}
    assert public <= set(calculator.__all__)


def test_the_readiness_re_export_covers_every_public_name_of_the_legacy_core():
    public = {name for name, value in vars(legacy_readiness).items()
              if not name.startswith("_") and (getattr(value, "__module__", None) == legacy_readiness.__name__ or name.isupper())}
    assert public <= set(readiness.__all__)


def test_the_frames_quote_lines_are_the_cores_quote_lines():
    lines = (line("a_up", "Printer", "upfront", "1600", source="quote_a", quote_valid_until=date(2026, 12, 31), quote_date=date(2026, 12, 1)),
             line("a_in", "Installation", "installation", None, source="quote_a", status="not_applicable"))
    frame = make_frame([option("O1", "Amber Supply", lines=lines), option("O2", "Keep", baseline=True)])
    assert readiness.frame_quote_lines(frame) == [
        readiness.QuoteLine("O1", "Amber Supply", "Printer", "quote_a", "included", date(2026, 12, 31), date(2026, 12, 1)),
        readiness.QuoteLine("O1", "Amber Supply", "Installation", "quote_a", "not_applicable", None, None)]
    assert readiness.decision_valid_through([]) is None


def test_the_calculators_refusals_and_its_unlimited_check_are_reported(monkeypatch):
    budgetless = make_frame([option("O1", "Amber Supply", lines=(line("a_up", "Printer", "upfront", "1600", source="quote_a"),)),
                             option("O2", "Euro offer", lines=(line("b_up", "Printer", "upfront", "1500", source="quote_b").model_copy(update={"currency": "EUR"}),)),
                             option("O3", "Keep", baseline=True)])
    checks = eliminate.cost_checks(budgetless, date(2026, 12, 10))
    assert (checks["O1"].status, checks["O1"].reason) == ("unlimited", "Amber Supply's 12-month cost: not complete")
    assert checks["O2"].status == "unavailable" and checks["O2"].reason.startswith("Euro offer: cost calculation unavailable: Currency conversion requires")
    complete = make_frame([option("O1", "Amber Supply", lines=tuple(line(f"a_{kind}", kind, kind, "100", source="quote_a")
                                                                    for kind in ("upfront", "recurring", "installation", "maintenance", "tax_delivery"))),
                           option("O2", "Keep", baseline=True)])
    assert eliminate.cost_checks(complete, date(2026, 12, 10))["O1"].reason == "Amber Supply's 12-month cost: USD 500.00"

    def broken(*args, **kwargs):
        raise ValueError("a saved total that is not a decimal")

    monkeypatch.setattr(eliminate, "lifecycle_total", broken)
    assert eliminate.cost_checks(budgetless, date(2026, 12, 10))["O1"].reason == "Amber Supply: cost calculation unavailable; check its units and currencies"


def test_an_open_discount_leaves_no_threshold_and_an_owner_attestation_against_the_calculation_is_noted():
    lines = (line("a_up", "Printer", "upfront", "1600", source="quote_a"), line("a_rebate", "Rebate", "discount", None, source="quote_a"))
    budget = criterion("K1", 1, "Within budget", limit=Budget("1000", "USD"))
    frame = make_frame([option("O1", "Amber Supply", lines=lines), option("O2", "Cobalt", lines=(line("b_up", "Printer", "upfront", "900", source="quote_b"),
                        *(line(f"b_{kind}", kind, kind, "0", source="quote_b") for kind in ("recurring", "installation", "maintenance", "tax_delivery")))),
                        option("O3", "Keep", baseline=True)], (budget,))
    checks = eliminate.cost_checks(frame, date(2026, 12, 10))
    assert (checks["O1"].status, checks["O1"].lower, checks["O1"].thresholds) == ("open", None, ())
    assert checks["O2"].status == "pass" and checks["O2"].total == Decimal("900.00")
    seats = [seat(letter, ("O2", "O1", "DEFER", "O3")) for letter in "AB"]
    decision = decide(frame, board(seats, attestations=[attest("O2", "K1", "fail")]), valuation_date=date(2026, 12, 10))
    assert ("The owner's attestation on Cobalt's budget differs from its calculation: Cobalt's 12-month cost, USD 900.00, is within the budget of "
            "USD 1000.00.") in decision.notes
    with pytest.raises(ValueError, match="calendar dates"):
        decide(frame, board(seats), valuation_date="2026-12-10")


def test_an_incomplete_quote_whose_highest_possible_total_is_within_the_budget_passes_it():
    """Only a rebate is still open, so the quote cannot cost more than its current lines (x-calculation-readiness-4's
    follow-up for rd-2); one whose current lines already exceed the budget stays open, as the rebate could still lower it."""
    standard = ("upfront", "recurring", "installation", "maintenance", "tax_delivery")
    lines = (*(line(f"a_{kind}", kind, kind, "100", source="quote_a") for kind in standard), line("a_rebate", "Rebate", "discount", None, source="quote_a"))
    for cap, status in (("1000", "pass"), ("400", "open")):
        frame = make_frame([option("O1", "Amber Supply", lines=lines), option("O2", "Keep", baseline=True)],
                           (criterion("K1", 1, "Within budget", limit=Budget(cap, "USD")),))
        check = eliminate.cost_checks(frame, date(2026, 12, 10))["O1"]
        assert (check.status, check.total, check.lower, check.upper) == (status, None, None, Decimal("500.00"))
        decision = decide(frame, board([seat(letter, ("O1", "O2", "DEFER")) for letter in "AB"]), valuation_date=date(2026, 12, 10))
        cell = decision.matrix[0]
        assert (cell.option, cell.criterion, cell.value, cell.basis) == ("O1", "K1", *(("pass", "calculation") if status == "pass" else ("unknown", "none")))
    assert eliminate.cost_checks(make_frame([option("O1", "Amber Supply", lines=lines), option("O2", "Keep", baseline=True)],
                                            (criterion("K1", 1, "Within budget", limit=Budget("1000", "USD")),)), date(2026, 12, 10))["O1"].reason == (
        "Even the highest possible 12-month cost of Amber Supply, USD 500.00, is within the budget of USD 1000.00: its current priced lines "
        "total that, and nothing still open can raise it.")
    assert decision.reasons == ("Amber Supply's 12-month cost is not settled against the budget of USD 400.00: Rebate (Quoted separately).",)
