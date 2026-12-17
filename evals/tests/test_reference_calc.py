"""The independent reference calculator: it reproduces every golden case note, and it agrees with the product's
calculator except where an open finding of the audit register says the product is wrong."""

from __future__ import annotations

import ast
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
import json
from pathlib import Path
import random
import re

import pytest

from evals import reference_calc as rc
from evals.golden.cases import cases
from round_robin.research import calculator as product
from round_robin.schemas.briefs import Option

ROOT = Path(__file__).resolve().parents[2]
REGISTER = ROOT / "docs" / "audits" / "2026-11-29" / "register.json"
#: The register's open statuses (docs/audits/2026-11-29/REGISTER.md).
OPEN_STATUSES = {"expected-failure", "requires-live-conformance", "needs-port", "needs-reproduction"}
AS_OF = date(2026, 12, 17)
#: Each case note's figures (evals/golden/cases.py ``note``), as the reference must compute them at the case's horizon:
#: totals of complete quotes, known subtotals and lowest totals of incomplete ones, the stated total of an expired quote,
#: budget verdicts, break-even months between two options, and the margins the notes name.
NOTES = {
    "A1": {"total": {"candidate_a": 1600, "candidate_b": 1840, "status_quo": 0}},
    "A3": {"total": {"candidate_a": 1260, "candidate_b": 1080, "status_quo": 360}},
    "A4": {"total": {"candidate_a": 6000, "candidate_b": 6720, "status_quo": 7200}, "break_even": ("candidate_a", "candidate_b", 15)},
    "A5": {"total": {"candidate_a": 4400, "candidate_b": 3860, "status_quo": 3600}},
    "B1": {"total": {"candidate_a": 2920, "candidate_b": 2400}, "budget": (2500, {"candidate_a": "fail", "candidate_b": "pass"})},
    "B2": {"total": {"candidate_a": 2920, "candidate_b": 2400}, "budget": (2000, {"candidate_a": "fail", "candidate_b": "fail"})},
    "B3": {"lower": {"candidate_a": 3180}, "total": {"candidate_b": 2400}, "budget": (2500, {"candidate_a": "fail", "candidate_b": "pass"})},
    "B4": {"lower": {"candidate_a": 3180, "candidate_b": 2400}, "budget": (2000, {"candidate_a": "fail", "candidate_b": "fail"})},
    "B5": {"total": {"candidate_a": 2920, "candidate_b": 2400}, "budget": (2400, {"candidate_a": "fail", "candidate_b": "pass"})},
    "C1": {"total": {"candidate_a": 1640, "candidate_b": 2180}},
    "D2": {"total": {"candidate_a": 2400, "candidate_b": 2400}, "break_even": ("candidate_a", "candidate_b", 24)},
    "E1": {"stated": {"candidate_a": 1600}, "total": {"candidate_b": 1840}, "open": {"candidate_a"}},
    "E2": {"total": {"candidate_a": 1600, "candidate_b": 1840}, "stated": {"candidate_c": 4080}, "open": {"candidate_c"}},
    "F1": {"lower": {"candidate_a": 1600}, "total": {"candidate_b": 1840}, "margin": ("candidate_b", "candidate_a", 240)},
    "F2": {"total": {"candidate_a": 1600}, "lower": {"candidate_b": 1840}},
    "F3": {"total": {"candidate_a": 1600}, "lower": {"candidate_b": 1550}},
    "G1": {"total": {"candidate_a": 2200, "candidate_b": 5400}},
    "G2": {"total": {"candidate_a": 9600, "candidate_b": 10560}, "margin": ("candidate_b", "candidate_a", 960)},
    "G3": {"total": {"candidate_a": 5600, "candidate_b": 5820, "candidate_c": 6260, "candidate_d": 5160, "status_quo": 6300},
           "budget": (6000, {"candidate_a": "pass", "candidate_b": "pass", "candidate_c": "fail", "candidate_d": "pass", "status_quo": "fail"})},
    "H1": {"total": {"candidate_a": 1600, "candidate_b": 1840}, "break_even": ("candidate_a", "candidate_b", 20)},
    "H2": {"total": {"candidate_a": 2800, "candidate_b": 2320}, "break_even": ("candidate_a", "candidate_b", 20)},
    "H3": {"total": {"candidate_a": 2000, "candidate_b": 2000}, "break_even": ("candidate_a", "candidate_b", 20)},
    "H4": {"total": {"candidate_a": 1950, "candidate_b": 1980}, "break_even": ("candidate_a", "candidate_b", 20)},
    "K1": {"total": {"candidate_a": 1580, "candidate_b": 1720}},
    "K2": {"total": {"candidate_a": 3600, "candidate_b": 3500}, "break_even": ("candidate_a", "candidate_b", 10)},
    "K3": {"total": {"candidate_a": 3520, "candidate_b": 3880, "status_quo": 0}},
    "K4": {"total": {"candidate_a": 2800, "candidate_b": 2320}, "break_even": ("candidate_a", "candidate_b", 20)},
}
#: Seeded random quotes on which the reference and the product disagree, each with the open finding that explains it.
#: decision-report-builders-6: an incomplete quote whose known sums net negative. The reference keeps its sums and its
#: bounds, as the audit's correction asks; the product refuses the quote when its stated sum is negative (25 quotes),
#: and leaves it without bounds when only its current lines net negative (95, 113 and 222). When that finding's item
#: lands, this list empties.
KNOWN_DISAGREEMENTS: dict[int, str] = {
    number: "decision-report-builders-6"
    for number in (63, 89, 94, 95, 96, 113, 131, 133, 204, 211, 219, 222, 230, 244, 275, 296, 297, 327, 334, 369, 371,
                   374, 389, 415, 419, 463, 470, 481)}


def _values(entry: dict) -> set[int]:
    found = set()
    for name, value in entry.items():
        if name in {"total", "lower", "stated"}:
            found |= set(value.values())
        elif name == "budget":
            found.add(value[0])
        elif name in {"margin", "break_even"}:
            found.add(value[2])
    return found


def test_every_case_note_figure_is_checked():
    """Every cost figure a note states (an integer of 100 or more) appears in that case's NOTES entry."""
    for case in cases(AS_OF):
        figures = {int(text.replace(",", "")) for text in re.findall(r"\d[\d,]*", case.note) if int(text.replace(",", "")) >= 100}
        assert figures <= _values(NOTES.get(case.id, {})), (case.id, case.note)


@pytest.mark.parametrize("case_id", sorted(NOTES))
def test_the_reference_calculator_reproduces_the_case_note(case_id):
    case = next(item for item in cases(AS_OF) if item.id == case_id)
    quotes = rc.case_quotes(case.brief, as_of=AS_OF)
    entry = NOTES[case_id]
    for option, value in entry.get("total", {}).items():
        assert quotes[option].total == Decimal(value), (option, quotes[option])
    for option, value in entry.get("lower", {}).items():
        assert quotes[option].total is None and quotes[option].lower == Decimal(value) and quotes[option].upper is None, option
    for option, value in entry.get("stated", {}).items():
        assert quotes[option].stated == Decimal(value), option
    for option in entry.get("open", set()):
        assert quotes[option].total is None, option
    if "budget" in entry:
        limit, verdicts = entry["budget"]
        assert {option: rc.within(quotes[option], limit) for option in verdicts} == verdicts
    if "margin" in entry:
        higher, lower, value = entry["margin"]
        assert (quotes[higher].total or quotes[higher].lower) - (quotes[lower].total or quotes[lower].lower) == value
    if "break_even" in entry:
        first, second, month = entry["break_even"]
        options = {option["id"]: option for option in case.brief["options"]}
        assert rc.break_even(options[first], options[second], as_of=AS_OF, currency=case.brief["currency"]) == month


# ------------------------------------------------------------------ agreement with round_robin.research.calculator


PERIOD = {"monthly": 1, "quarterly": 3, "annual": 12}
KINDS = ("upfront", "installation", "recurring", "maintenance", "tax_delivery", "discount", "other")


def _money(rng: random.Random) -> str:
    places = rng.choice([0, 0, 0, 1, 2, 2, 3, 6])
    whole = rng.choice([0, 1, 5, 20, 99, 250, 1000, 4999, 123456])
    return f"{whole}.{rng.randrange(10 ** places):0{places}d}" if places else str(whole)


def _line(rng: random.Random, number: int, currency: str) -> dict:
    frequency = rng.choice(["once", "once", "monthly", "monthly", "quarterly", "annual"])
    unit = rng.choice(["item"] * 5 + ["month"])
    quantity = rng.choice(["1", "1", "1", "0", "2", "3", "12", "0.5", "1.25", "2.333"])
    if unit == "month" and frequency != "once" and rng.random() < 0.8:
        quantity = rng.choice([str(PERIOD[frequency]), "0"])
    status = rng.choice(["included"] * 7 + ["excluded", "not_applicable"])
    amount = _money(rng) if rng.random() < 0.9 or status != "included" else None
    line = {"id": f"cost_{number}", "label": f"Line {number}", "kind": rng.choice(KINDS), "amount": amount, "currency": currency,
            "quantity": quantity, "frequency": frequency, "status": status,
            "unknown_reason": "Amount not supplied" if amount is None else None, "source_ref": rng.choice(["quote_x", "quote_y"]),
            "unit": unit, "quote_valid_until": rng.choice([None, None, None, None, (AS_OF - timedelta(days=rng.randint(1, 60))).isoformat(),
                                                           (AS_OF + timedelta(days=rng.randint(0, 60))).isoformat()])}
    if rng.random() < 0.25:
        line["start_month"] = rng.randint(1, 30)
    if frequency != "once" and rng.random() < 0.3:
        line["term_months"] = PERIOD[frequency] * rng.randint(1, 8) if rng.random() < 0.85 else rng.randint(1, 40)
    elif frequency == "once" and rng.random() < 0.03:
        line["term_months"] = rng.randint(1, 12)
    return line


def random_quote(rng: random.Random, number: int) -> tuple[dict, str, int]:
    """One option of up to six lines in one currency, and a horizon; about a fifth are refused and a third are complete."""
    currency = rng.choice(["USD", "USD", "EUR", "JPY", "KWD"])
    lines = [_line(rng, index, currency) for index in range(rng.randint(0, 6))]
    if rng.random() < 0.35:
        lines = [line | {"status": "included", "amount": line["amount"] or "10", "unknown_reason": None, "quote_valid_until": None}
                 for line in lines if line["status"] != "not_applicable"]
    option = {"id": f"option_{number}", "label": f"Option {number}", "role": "candidate", "provenance": "user_supplied", "cost_components": lines}
    return option, currency, rng.randint(1, 60)


def product_view(option: dict, horizon: int, currency: str):
    validated = Option.model_validate(option)
    try:
        calculation = product.lifecycle_total(validated, horizon, currency, calculation_id="calc_reference", as_of=AS_OF)
        totals = (None if calculation.output is None else Decimal(calculation.output), Decimal(calculation.known_subtotal))
    except (product.CalculationError, ValueError):
        totals = ("refused",)
    bounds = product.cost_bounds(validated, currency, horizon, as_of=AS_OF)
    return totals, (bounds.subtotal, bounds.lower, bounds.upper)


def reference_view(option: dict, horizon: int, currency: str):
    try:
        result = rc.quote(option, horizon, as_of=AS_OF, currency=currency)
    except rc.Refused:
        return ("refused",), (None, None, None)
    return (result.total, result.stated), (result.subtotal, result.lower, result.upper)


def negative_partial_sums(expected, actual) -> bool:
    """decision-report-builders-6's shape, from the product's view and the reference's: the reference finds the quote
    incomplete and keeps its sums, and the product either refuses it while its stated sum is negative, or agrees on the
    sums but leaves it without bounds while only its current subtotal is negative."""
    (product_totals, product_bounds), (totals, (subtotal, _, _)) = expected, actual
    if totals == ("refused",) or totals[0] is not None or product_bounds != (None, None, None):
        return False
    if product_totals == ("refused",):
        return totals[1] < 0
    return product_totals == totals and subtotal < 0 <= totals[1]


#: The shape that each finding cited in KNOWN_DISAGREEMENTS gives a disagreement.
DISAGREEMENT_SHAPES = {"decision-report-builders-6": negative_partial_sums}


def test_it_agrees_with_the_product_calculator_on_500_seeded_random_quotes():
    rng = random.Random(20261217)
    disagreements, shapes = {}, {"refused": 0, "complete": 0, "incomplete": 0, "lower_bound": 0, "no_lower_bound": 0, "no_bounds": 0}
    for number in range(500):
        option, currency, horizon = random_quote(rng, number)
        expected, actual = product_view(option, horizon, currency), reference_view(option, horizon, currency)
        if expected != actual:
            disagreements[number] = (expected, actual)
        totals, (subtotal, lower, _) = expected
        if totals == ("refused",):
            shapes["refused"] += 1
        elif totals[0] is not None:
            shapes["complete"] += 1
        else:
            shapes["incomplete"] += 1
            shapes["no_bounds" if subtotal is None else "lower_bound" if lower is not None else "no_lower_bound"] += 1
    assert set(disagreements) == set(KNOWN_DISAGREEMENTS), {
        "unlisted": {number: pair for number, pair in disagreements.items() if number not in KNOWN_DISAGREEMENTS},
        "listed but agreeing": sorted(set(KNOWN_DISAGREEMENTS) - set(disagreements))}
    # Each listed disagreement has the shape of the finding it cites, and every cited finding is still open.
    for number, finding in KNOWN_DISAGREEMENTS.items():
        assert DISAGREEMENT_SHAPES[finding](*disagreements[number]), (number, disagreements[number])
    entries = {entry["id"]: entry for entry in json.loads(REGISTER.read_text(encoding="utf-8"))["entries"]}
    for finding in set(KNOWN_DISAGREEMENTS.values()):
        assert entries[finding]["closed_by"] is None and entries[finding]["status"] in OPEN_STATUSES, entries[finding]
    # The quotes reach every kind of answer: refusals, complete totals, and incomplete ones with and without bounds.
    assert shapes["refused"] >= 40 and shapes["complete"] >= 100 and shapes["incomplete"] >= 150, shapes
    assert shapes["lower_bound"] >= 50 and shapes["no_lower_bound"] >= 10 and shapes["no_bounds"] >= 1, shapes


def _linear_option(rng: random.Random, number: int, currency: str) -> dict:
    lines = []
    for index in range(rng.randint(1, 5)):
        frequency = rng.choice(["once", "monthly"])
        lines.append({"id": f"cost_{index}", "label": f"Line {index}", "kind": rng.choice(KINDS[:5] + ("discount",)) if index else "upfront",
                      "amount": _money(rng), "currency": currency, "quantity": rng.choice(["1", "1", "2", "0.5"]), "frequency": frequency,
                      "status": rng.choice(["included"] * 9 + ["not_applicable"]) if index else "included", "source_ref": "quote_x"})
    if rng.random() < 0.1:
        lines[-1] = lines[-1] | {"status": "excluded"}
    return {"id": f"option_{number}", "label": f"Option {number}", "role": "candidate", "provenance": "user_supplied", "cost_components": lines}


def test_break_even_agrees_with_the_product_on_200_seeded_linear_pairs():
    rng = random.Random(1217)
    computed = 0
    for number in range(200):
        currency = rng.choice(["USD", "EUR"])
        first, second = _linear_option(rng, 2 * number, currency), _linear_option(rng, 2 * number + 1, currency)
        try:
            expected = Fraction(Decimal(product.break_even(Option.model_validate(first), Option.model_validate(second), currency, as_of=AS_OF).output))
        except (product.CalculationError, ValueError):
            expected = None
        try:
            actual = rc.break_even(first, second, as_of=AS_OF, currency=currency)
        except rc.Refused:
            actual = None
        if expected is None or actual is None:
            assert expected is None and actual is None, (number, expected, actual)
            continue
        computed += 1
        # The product divides at Decimal precision 64; the reference is exact.
        assert abs(expected - actual) <= Fraction(1, 10 ** 50) * max(1, abs(actual)), (number, expected, actual)
    assert computed >= 60, computed


# ------------------------------------------------------------------ what the reference refuses, and why


def _component(**changes) -> dict:
    return {"id": "cost_x", "label": "Line", "kind": "recurring", "amount": "10", "currency": "USD", "quantity": "1",
            "frequency": "monthly", "status": "included", "source_ref": "quote_x"} | changes


@pytest.mark.parametrize("line, reason", [
    (_component(frequency="once", term_months=3), "a one-time charge has no term"),
    (_component(unit="month", quantity="12"), "pays for its whole billing period"),
    (_component(frequency="quarterly", term_months=4), "not a whole number of billing periods"),
    (_component(currency="EUR"), "another currency"),
])
def test_terms_with_no_single_reading_are_refused(line, reason):
    with pytest.raises(rc.Refused, match=reason):
        rc.quote({"cost_components": [line]}, 12, as_of=AS_OF, currency="USD")


def _option(*lines) -> dict:
    return {"id": "option_x", "label": "Option", "role": "candidate", "provenance": "user_supplied", "cost_components": list(lines)}


def test_only_a_complete_quote_whose_discounts_exceed_its_charges_is_refused():
    """A complete negative total is refused. An incomplete quote keeps its negative known sums, and its current subtotal
    still bounds its total (decision-report-builders-6's correction; the product refuses or leaves no bounds instead)."""
    discount = _component(id="cost_credit", kind="discount", frequency="once", amount="50")
    charge = _component(id="cost_setup", kind="upfront", frequency="once", amount="10")
    with pytest.raises(rc.Refused, match="complete total negative"):
        rc.quote(_option(discount, charge), 12, as_of=AS_OF, currency="USD")
    unpriced = _component(id="cost_install", kind="installation", frequency="once", amount=None, unknown_reason="Unknown")
    assert rc.quote(_option(discount, charge, unpriced), 12, as_of=AS_OF, currency="USD") == rc.Quote(
        total=None, stated=Decimal("-40.00"), subtotal=Decimal("-40.00"), lower=Decimal("-40.00"), upper=None)
    expired_charge = charge | {"amount": "100", "quote_valid_until": (AS_OF - timedelta(days=1)).isoformat()}
    result = rc.quote(_option(discount, expired_charge), 12, as_of=AS_OF, currency="USD")
    assert result == rc.Quote(total=None, stated=Decimal("50.00"), subtotal=Decimal("-50.00"), lower=Decimal("-50.00"), upper=None)
    assert rc.within(result, 10) == "unknown"
    open_discount = _component(id="cost_promo", kind="discount", frequency="once", amount=None, unknown_reason="Unknown")
    result = rc.quote(_option(discount, charge, open_discount), 12, as_of=AS_OF, currency="USD")
    assert (result.total, result.stated, result.subtotal, result.lower, result.upper) == (None, Decimal("-40.00"), Decimal("-40.00"), None, None)
    # The product refuses the first incomplete quote and leaves the expired one without bounds: the listed shape.
    for lines in ((discount, charge, unpriced), (discount, expired_charge)):
        option = _option(*lines)
        assert negative_partial_sums(product_view(option, 12, "USD"), reference_view(option, 12, "USD")), lines


def test_an_incomplete_quote_whose_known_credit_exceeds_its_known_charges_keeps_its_bounds():
    """decision-report-builders-6's own scenario, from the audit kit's probes/audit/units/decision-report-builders/
    p10_negative_partial.py: Harbor has a confirmed USD 500 sign-up credit, a hardware bundle still to be quoted and a
    USD 0 monthly subscription, over 12 months. Its known sums are -500.00, the lowest total they allow; the hardware
    price can raise it without limit, so a USD 1,840 budget is neither met nor failed. The product refuses the quote."""
    harbor = _option(
        _component(id="h_hw", label="Hardware bundle", kind="upfront", frequency="once", amount=None,
                   unknown_reason="Hardware price to be quoted", source_ref="q_harbor"),
        _component(id="h_credit", label="Sign-up credit", kind="discount", frequency="once", amount="500", source_ref="q_harbor"),
        _component(id="h_sub", label="Subscription", kind="recurring", frequency="monthly", amount="0", source_ref="q_harbor"))
    result = rc.quote(harbor, 12, as_of=AS_OF, currency="USD")
    assert result == rc.Quote(total=None, stated=Decimal("-500.00"), subtotal=Decimal("-500.00"), lower=Decimal("-500.00"), upper=None)
    assert rc.within(result, 1840) == "unknown"
    assert product_view(harbor, 12, "USD") == (("refused",), (None, None, None))
    assert negative_partial_sums(product_view(harbor, 12, "USD"), reference_view(harbor, 12, "USD"))


def test_a_line_in_another_currency_is_handled_as_the_product_handles_it():
    """On a USD option, an included EUR line is refused, priced or not; an excluded one adds no amount and stays open, so
    its currency is not read; a not-applicable one is left out."""
    usd = _component(id="cost_usd", kind="upfront", frequency="once", amount="100")
    refused = (("refused",), (None, None, None))
    shapes = {"included and priced": (_component(id="cost_eur", currency="EUR"), refused),
              "included and unpriced": (_component(id="cost_eur", currency="EUR", amount=None, unknown_reason="Unknown"), refused),
              "excluded": (_component(id="cost_eur", currency="EUR", status="excluded"),
                           ((None, Decimal("100.00")), (Decimal("100.00"), Decimal("100.00"), None))),
              "not applicable": (_component(id="cost_eur", currency="EUR", status="not_applicable"),
                                 ((Decimal("100.00"), Decimal("100.00")), (Decimal("100.00"), Decimal("100.00"), None)))}
    for name, (line, expected) in shapes.items():
        assert reference_view(_option(usd, line), 12, "USD") == product_view(_option(usd, line), 12, "USD") == expected, name


def test_counting_follows_each_lines_schedule_and_the_currency_minor_unit():
    assert rc.charges(_component(frequency="quarterly", start_month=2), 12) == 4
    assert rc.charges(_component(frequency="annual", term_months=24), 36) == 2
    assert rc.charges(_component(frequency="once", start_month=13), 12) == 0
    assert rc.charges(_component(unit="month", quantity="0"), 6) == 6
    yen = rc.quote({"cost_components": [_component(frequency="once", amount="100.5", currency="JPY")]}, 1, as_of=AS_OF, currency="JPY")
    assert yen.total == Decimal("100")
    with pytest.raises(rc.Refused, match="minor unit"):
        rc.quote({"cost_components": [_component(currency="XAU")]}, 1, as_of=AS_OF, currency="XAU")


def test_break_even_needs_complete_linear_current_quotes():
    upfront = _component(kind="upfront", frequency="once", amount="100")
    monthly = _component(amount="10")
    first = {"cost_components": [upfront, monthly]}
    cases_refused = [
        ({"cost_components": [upfront, _component(amount="10", start_month=2)]}, "month 1"),
        ({"cost_components": [upfront | {"amount": None, "unknown_reason": "Unknown"}]}, "complete, current"),
        ({"cost_components": [upfront | {"status": "excluded"}]}, "complete quotes"),
        ({"cost_components": [monthly]}, "never cross"),
        ({"cost_components": [_component(kind="upfront", frequency="once", amount="150"), _component(amount="20")]}, "before month 0"),
    ]
    for second, reason in cases_refused:
        with pytest.raises(rc.Refused, match=reason):
            rc.break_even(first, second, as_of=AS_OF, currency="USD")


def test_the_reference_imports_nothing_from_round_robin():
    tree = ast.parse(Path(rc.__file__).read_text(encoding="utf-8"))
    modules = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    modules |= {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert not {name for name in modules if name.split(".")[0] in {"round_robin", "evals", "backend"}}, modules
