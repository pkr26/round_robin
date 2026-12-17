"""An independent reference calculator for DecisionBench answer keys (IMPROVEMENT_PLAN 5.2).

The plan asks for answer keys "computed by an independent reference calculator, not the product's". This module reads
quote lines in the brief's JSON shape (CostComponent in schemas/briefs.py, as DraftBrief.model_dump(mode="json") writes
them) and imports nothing from round_robin. Where it agrees with round_robin.research.calculator, it does so because both
follow the documented meaning of a quote line, not because they share code: it counts a recurring line's charges month
by month, where the product computes them as a range, and it bounds an incomplete quote line by line, where the product
groups an expired quote's lines. Where an open finding of the audit register says the product's meaning is wrong, it
follows the audit's corrected meaning instead. evals/tests/test_reference_calc.py checks it against every golden case
note and against the product's calculator on 500 seeded random quotes, where every disagreement must be listed with
the open finding that explains it.

The meaning it implements (CostComponent's docstring; the calculation-readiness-4 and -7 and prior-audit-recheck-a-7
ADRs, docs/adr/0015, 0016 and 0018; and the correction that decision-report-builders-6 asks for):

- A not-applicable line is left out entirely, dates included.
- An amount is the price of one unit and the quantity counts units. A discount line subtracts; every other kind adds.
- A one-time line is charged once, in its start month (month 1 unless ``start_month`` says otherwise), when that month
  is inside the horizon. A recurring line (monthly, quarterly or annual: every 1, 3 or 12 months) is charged at the
  start of each billing period from its start month, for ``term_months`` or to the end of the horizon.
- Terms with no single reading are refused: a one-time line with a term, a recurring line in months (unit 'month') whose
  quantity is neither its period's months nor 0, and a term that is not a whole number of billing periods.
- A line is open when it is excluded or its amount is unknown, and its price is not current when its quote expired
  before the valuation date (``quote_valid_until`` earlier than ``as_of``). An option with any open or expired line, or
  with no included or excluded line at all, has no total.
- The total is exact, then rounded to the currency's minor unit, half to even. A complete quote whose discounts exceed
  its charges is refused. An incomplete quote's known sums are not its total, so they may be negative: they are kept,
  and its current subtotal still bounds its total. This is the meaning that decision-report-builders-6 (an open
  finding) asks for. The product does not follow it yet: it refuses an incomplete quote whose stated sum is negative,
  and leaves one without bounds when only its current lines net negative.
- The lowest possible total of an incomplete quote is its current subtotal unless an open or expired discount could
  lower it; the highest is the subtotal unless an open or expired charge, a missing standard charge category or the lack
  of any included or excluded line could raise it. A line whose quantity is 0 moves neither.
- A break-even month exists between two complete, current quotes whose lines are each charged once in month 1 or every
  month from month 1 for the whole horizon: the month at which their totals meet.

Scope: one currency per option and no tax-rate or exchange-rate lines (an option's ``tax_rates`` and
``exchange_rates``), which the golden briefs never use. An included line in another currency, priced or not, is
refused rather than converted. An excluded line's currency is not read: it adds no amount, and it stays open.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from fractions import Fraction

#: Months in one billing period of each recurring frequency.
PERIODS = {"monthly": 1, "quarterly": 3, "annual": 12}
#: Decimal places of each currency the benchmark uses (ISO 4217 minor units).
MINOR_UNITS = {"USD": 2, "EUR": 2, "GBP": 2, "CAD": 2, "AUD": 2, "CHF": 2, "JPY": 0, "KWD": 3}
#: The charge categories a complete quote states: without a line of one of these kinds an option may still owe it.
STANDARD_KINDS = ("upfront", "installation", "recurring", "maintenance", "tax_delivery")


class Refused(ValueError):
    """The reference reads no single total from these lines."""


@dataclass(frozen=True)
class Quote:
    """What one option's lines give over a horizon on a valuation date."""

    #: The complete total, or None while any line is open or expired, or no line is included or excluded. Never negative.
    total: Decimal | None
    #: Every priced included line, expired or not, net of discounts. Negative only while the quote is incomplete.
    stated: Decimal
    #: The priced included lines whose quotes are current, net of discounts. Negative only while the quote is incomplete.
    subtotal: Decimal
    #: The lowest and highest totals the open and expired lines allow from the subtotal; None means no limit on that side.
    lower: Decimal | None
    upper: Decimal | None


def _amount(value) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def charges(line: dict, horizon: int) -> int:
    """How many times the line is charged within ``horizon`` months; Refused for terms with no single reading."""
    start = line.get("start_month") or 1
    term = line.get("term_months")
    if line["frequency"] == "once":
        if term is not None:
            raise Refused("a one-time charge has no term")
        return 1 if start <= horizon else 0
    period = PERIODS[line["frequency"]]
    if line.get("unit", "item") == "month" and Decimal(str(line.get("quantity", "1"))) not in (Decimal(0), Decimal(period)):
        raise Refused("each charge of a recurring line in months pays for its whole billing period")
    if term is not None and term % period:
        raise Refused("the term is not a whole number of billing periods")
    last = horizon if term is None else start + term - 1
    count = 0
    for month in range(1, horizon + 1):
        if start <= month <= last and (month - start) % period == 0:
            count += 1
    return count


def _expired(line: dict, as_of: date) -> bool:
    until = line.get("quote_valid_until")
    return until is not None and date.fromisoformat(str(until)) < as_of


def _sign(line: dict) -> int:
    return -1 if line["kind"] == "discount" else 1


def _rounded(value: Decimal, currency: str) -> Decimal:
    if currency not in MINOR_UNITS:
        raise Refused(f"no minor unit is known for {currency}")
    return value.quantize(Decimal(1).scaleb(-MINOR_UNITS[currency]), rounding=ROUND_HALF_EVEN)


def quote(option: dict, horizon: int, *, as_of: date, currency: str) -> Quote:
    """The option's total and bounds at ``horizon`` months, valued on ``as_of`` in ``currency``."""
    lines = [line for line in option.get("cost_components", []) if line.get("status", "included") != "not_applicable"]
    stated, subtotal = Decimal(0), Decimal(0)
    complete = any(line.get("status", "included") in {"included", "excluded"} for line in option.get("cost_components", []))
    can_lower = False
    can_raise = not complete or any(kind not in {line["kind"] for line in option.get("cost_components", [])} for kind in STANDARD_KINDS)
    with localcontext() as context:
        context.prec = 80
        for line in lines:
            count = charges(line, horizon)
            excluded = line.get("status", "included") == "excluded"
            if not excluded and line.get("currency", currency) != currency:
                raise Refused("a line in another currency needs a rate line, which this reference does not read")
            quantity = Decimal(str(line.get("quantity", "1")))
            expired = _expired(line, as_of)
            amount = _amount(line.get("amount"))
            if expired or excluded or amount is None:
                complete = False
                if quantity != 0:
                    can_lower = can_lower or _sign(line) < 0
                    can_raise = can_raise or _sign(line) > 0
            if excluded or amount is None:
                continue
            value = _sign(line) * amount * quantity * count
            stated += value
            if not expired:
                subtotal += value
    if complete and stated < 0:
        # A complete quote's stated sum is its subtotal: every line is priced, included and current.
        raise Refused("discounts cannot make a complete total negative")
    stated, subtotal = _rounded(stated, currency), _rounded(subtotal, currency)
    return Quote(total=subtotal if complete else None, stated=stated, subtotal=subtotal,
                 lower=None if can_lower else subtotal, upper=None if can_raise else subtotal)


def within(result: Quote, limit) -> str:
    """'pass', 'fail' or 'unknown' for an at-most cost limit: an incomplete quote fails only on its lowest total."""
    limit = Decimal(str(limit))
    if result.total is not None:
        return "pass" if result.total <= limit else "fail"
    if result.lower is not None and result.lower > limit:
        return "fail"
    return "unknown"


def schedule(option: dict, *, as_of: date, currency: str) -> tuple[Fraction, Fraction]:
    """The option's net one-time and monthly charges, when every line splits that way; Refused otherwise."""
    lines = option.get("cost_components", [])
    if any(line.get("status", "included") == "excluded" for line in lines) or not any(line.get("status", "included") == "included" for line in lines):
        raise Refused("a break-even needs complete quotes")
    once, monthly = Fraction(0), Fraction(0)
    for line in lines:
        if line.get("status", "included") != "included":
            continue
        amount = _amount(line.get("amount"))
        if amount is None or _expired(line, as_of) or line.get("currency", currency) != currency:
            raise Refused("a break-even needs complete, current quotes in one currency")
        charges(line, 1)
        if (line.get("start_month") or 1) != 1 or line.get("term_months") is not None or line["frequency"] not in {"once", "monthly"}:
            raise Refused("a break-even needs lines charged once in month 1 or every month from month 1")
        value = _sign(line) * Fraction(amount) * Fraction(Decimal(str(line.get("quantity", "1"))))
        if line["frequency"] == "once":
            once += value
        else:
            monthly += value
    return once, monthly


def break_even(first: dict, second: dict, *, as_of: date, currency: str) -> Fraction:
    """The month at which the two options' totals meet, exactly; Refused when there is no single nonnegative one."""
    first_once, first_monthly = schedule(first, as_of=as_of, currency=currency)
    second_once, second_monthly = schedule(second, as_of=as_of, currency=currency)
    if first_monthly == second_monthly:
        raise Refused("equal monthly charges never cross")
    month = (second_once - first_once) / (first_monthly - second_monthly)
    if month < 0:
        raise Refused("the totals met before month 0")
    return month


def case_quotes(brief: dict, *, as_of: date) -> dict[str, Quote]:
    """Every option of a golden brief, quoted at the brief's horizon in its currency."""
    return {option["id"]: quote(option, brief["horizon_months"], as_of=as_of, currency=brief["currency"]) for option in brief["options"]}
