"""Bounded Decimal arithmetic; formulas are descriptive output, never executable input."""

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Context, Decimal, Inexact, InvalidOperation, Overflow, ROUND_HALF_EVEN, localcontext
import re
from typing import Iterable, Literal, Self

from pydantic import Field, model_validator

from round_robin.schemas.briefs import CostComponent, ExchangeRate, Option, TaxRate
from round_robin.schemas.common import Contract, checked_decimal
from round_robin.schemas.evidence import Calculation, CalculationInput, PresentValue
from .currencies import minor_units

MAX_INTERMEDIATE = Decimal("1e30")
#: The charge categories a complete quote states, each as an amount or as not applicable. An option without a line of
#: one of these kinds may still owe that charge, so its entered lines cannot prove the charge zero.
STANDARD_COST_KINDS = ("upfront", "installation", "recurring", "maintenance", "tax_delivery")
#: The largest amount one cost line can hold per unit (schemas/common.py ``money``).
LINE_AMOUNT_LIMIT = Decimal("1000000000000")
#: The months that each charge of a recurring line pays for. Such a line is charged at the start of each of these billing
#: periods (charge_months; calculation-readiness-7).
PERIOD_MONTHS = {"monthly": 1, "quarterly": 3, "annual": 12}
#: A present value is reported for horizons longer than this many months (orchestration/reporting.py comparison_data).
PRESENT_VALUE_MIN_HORIZON = 24
_CURRENCY = re.compile(r"[A-Z]{3}")


class CalculationError(ValueError):
    pass


class AmbiguousQuoteTerms(CalculationError):
    """A cost line whose unit, quantity, frequency or term has no single reading. It is refused, never guessed."""


class CurrencyConversionRequired(CalculationError):
    """A line in another currency than the total's, with no dated, sourced exchange rate line of its option to convert it."""


def _label(value: str, maximum: int = 500) -> str:
    """Bound derived display labels while source text stays in the saved brief."""
    return value if len(value) <= maximum else value[:maximum - 1] + "…"


class Operand(Contract):
    amount: str
    unit: str = Field(min_length=1, max_length=16)
    kind: Literal["money", "quantity", "rate"]

    @model_validator(mode="after")
    def bounded(self) -> Self:
        maximum, places = {"money": ("1000000000000", 6), "quantity": ("1000000000", 6), "rate": ("1000000", 12)}[self.kind]
        checked_decimal(self.amount, maximum=maximum, places=places, positive=self.kind == "rate")
        return self


class Operation(Contract):
    #: ``convert`` takes an amount in one currency and a rate with the unit "TARGET/SOURCE" for that currency, and gives
    #: the amount in TARGET (calculation-readiness-7).
    operation: Literal["add", "subtract", "multiply", "divide", "convert"]
    operands: list["Operand | Operation"] = Field(min_length=2, max_length=120)


def _bounded(value: Decimal) -> Decimal:
    if not value.is_finite() or abs(value) > MAX_INTERMEDIATE:
        raise CalculationError("Intermediate magnitude exceeds 10^30")
    return value


def evaluate(operation: Operation) -> tuple[str, str, list[str]]:
    """Evaluate at most 120 leaves and four operation levels with dimension checks."""
    count = 0
    division_rounded = False

    with localcontext(Context(prec=64, rounding=ROUND_HALF_EVEN)) as context:
        context.prec = 64
        context.rounding = ROUND_HALF_EVEN
        context.traps[InvalidOperation] = True
        context.traps[Overflow] = True

        def visit(node: Operand | Operation, depth: int) -> tuple[Decimal, str]:
            nonlocal count, division_rounded
            if isinstance(node, Operand):
                count += 1
                if count > 120:
                    raise CalculationError("At most 120 operands are supported")
                return Decimal(node.amount), node.unit
            if depth > 4:
                raise CalculationError("At most four operation levels are supported")
            values = [visit(item, depth + 1) for item in node.operands]
            if node.operation == "convert" and len(values) != 2:
                raise CalculationError("Conversion takes exactly one amount and one exchange rate")
            value, unit = values[0]
            for right, right_unit in values[1:]:
                context.clear_flags()
                if node.operation in {"add", "subtract"}:
                    if unit != right_unit:
                        raise CalculationError("Addition/subtraction require compatible units and currencies")
                    value = value + right if node.operation == "add" else value - right
                elif node.operation == "multiply":
                    if unit != "dimensionless" and right_unit != "dimensionless":
                        raise CalculationError("Multiplication supports only a dimensionless scale")
                    value *= right
                    unit = right_unit if unit == "dimensionless" else unit
                elif node.operation == "convert":
                    target, _, source = right_unit.partition("/")
                    if not (_CURRENCY.fullmatch(unit) and _CURRENCY.fullmatch(target) and source == unit):
                        raise CalculationError("Conversion requires an amount in a currency and a rate in target/source units for it")
                    value *= right
                    unit = target
                else:
                    if right == 0:
                        raise CalculationError("Division by zero is forbidden")
                    if right_unit == unit:
                        unit = "dimensionless"
                    elif right_unit != "dimensionless":
                        raise CalculationError("Division requires matching units or a dimensionless divisor")
                    value /= right
                if context.flags[Inexact]:
                    if node.operation != "divide":
                        raise CalculationError("Inexact nondivision intermediate is unsupported")
                    division_rounded = True
                _bounded(value)
            return value, unit

        value, unit = visit(operation, 1)
        rendered = format(value, "f")
        if len(rendered) > 96:
            raise CalculationError("Serialized result exceeds 96 characters")
        return rendered, unit, ["division rounded at Decimal precision 64"] if division_rounded else []


# --- What a quote line charges (calculation-readiness-7) --------------------------------------------------------------
#
# A line's amount is the price of one unit and its quantity counts units; its unit says what one unit is (an item, or one
# month of service). Its frequency, start month and term say in which months of the horizon it is charged. A line in
# another currency counts only through its option's dated, sourced exchange rate line, and a tax rate line adds its
# percentage of the lines it names. Conversions and taxes run through evaluate(), the typed-operation engine.


def _check_terms(component: CostComponent) -> None:
    """Refuse a line whose unit, quantity, frequency or term has no single reading (AmbiguousQuoteTerms)."""
    label = _label(component.label, 200)
    if component.frequency == "once":
        if component.term_months is not None:
            raise AmbiguousQuoteTerms(f"{label}: a one-time charge has no term; remove term_months or choose a recurring frequency.")
        return
    period = PERIOD_MONTHS[component.frequency]
    if component.unit == "month" and Decimal(component.quantity) not in (0, period):
        months = "1 month" if period == 1 else f"{period} months"
        raise AmbiguousQuoteTerms(
            f"{label}: with unit 'month', each {component.frequency} charge pays for {months}, so a recurring line in months "
            f"has quantity {period} (or 0), not {component.quantity}. Enter quantity {period} and set term_months for a fixed "
            f"number of months, or use unit 'item' to count items.")
    if component.term_months is not None and component.term_months % period:
        raise AmbiguousQuoteTerms(f"{label}: a {component.term_months}-month term is not a whole number of "
                                  f"{component.frequency} billing periods of {period} months.")


def charge_months(component: CostComponent, horizon_months: int) -> tuple[int, ...]:
    """The months of the horizon in which the line is charged, month 1 being the valuation month.

    A one-time line is charged once, in its start month. A recurring line is charged at the start of each billing period
    (PERIOD_MONTHS) from its start month, for its term or, without one, to the end of the horizon; a period that starts
    inside the horizon is charged in full. A line that starts after the horizon has no charge in it. A line whose terms
    have no single reading raises AmbiguousQuoteTerms.
    """
    _check_terms(component)
    start = component.start_month or 1
    if component.frequency == "once":
        return (start,) if start <= horizon_months else ()
    last = horizon_months if component.term_months is None else min(horizon_months, start + component.term_months - 1)
    return tuple(range(start, last + 1, PERIOD_MONTHS[component.frequency]))


def _check_rate_dates(option: Option, as_of: date) -> None:
    """A rate line must be stated by the valuation date; one dated later cannot be relied on as of that date."""
    for item in [*option.tax_rates, *option.exchange_rates]:
        if item.rate_date > as_of:
            raise CalculationError(f"{_label(item.label, 200)}: the rate is dated {item.rate_date}, after the valuation date {as_of}; "
                                   "use a rate stated by the valuation date.")


def _exchange_rate(option: Option, component: CostComponent, currency: str) -> ExchangeRate | None:
    """The option's rate line that converts the line into ``currency``: None for a line already in it."""
    if component.currency == currency:
        return None
    rate = next((item for item in option.exchange_rates
                 if (item.from_currency, item.to_currency) == (component.currency, currency)), None)
    if rate is None:
        raise CurrencyConversionRequired(
            f"Currency conversion requires a dated, sourced exchange rate line: {_label(component.label, 200)} is in "
            f"{component.currency}, and {_label(option.label, 150)} has no rate line from {component.currency} to {currency}.")
    return rate


def _taxes(option: Option, component: CostComponent) -> list[TaxRate]:
    return [tax for tax in option.tax_rates if component.id in tax.applies_to]


def _evaluated(component: CostComponent, count: int, rate: ExchangeRate | None, percent: str | None = None) -> Decimal:
    """amount × quantity × count, converted at ``rate`` and, with ``percent``, taken at percent/100, through evaluate()."""
    money: Operand | Operation = Operand(amount=component.amount, unit=component.currency, kind="money")
    if rate is not None:
        money = Operation(operation="convert", operands=[
            money, Operand(amount=rate.rate, unit=f"{rate.to_currency}/{rate.from_currency}", kind="rate")])
    factors = [money, Operand(amount=component.quantity, unit="dimensionless", kind="quantity"),
               Operand(amount=str(count), unit="dimensionless", kind="quantity")]
    if percent is not None:
        factors.append(Operation(operation="divide", operands=[Operand(amount=percent, unit="percent", kind="rate"),
                                                               Operand(amount="100", unit="percent", kind="quantity")]))
    value, _, _ = evaluate(Operation(operation="multiply", operands=factors))
    return Decimal(value)


def _line_amounts(option: Option, component: CostComponent, rate: ExchangeRate | None, count: int):
    """An included, priced line's amount over ``count`` charges, converted at ``rate`` (_exchange_rate), and each of its
    taxes' amounts. Both are unsigned: a discount subtracts them. A line with neither keeps the plain exact product."""
    taxes = _taxes(option, component)
    if rate is None and not taxes:
        return _bounded(Decimal(component.amount) * Decimal(component.quantity) * count), []
    value = _bounded(_evaluated(component, count, rate))
    return value, [(tax, _bounded(_evaluated(component, count, rate, tax.percent))) for tax in taxes]


def _tax_input(tax: TaxRate) -> CalculationInput:
    return CalculationInput(label=_label(f"{tax.label}: {tax.percent}% stated {tax.rate_date}", 500), amount=tax.percent,
                            unit="percent", source_ref=tax.source_ref)


def _exchange_input(rate: ExchangeRate) -> CalculationInput:
    return CalculationInput(label=_label(f"{rate.label}: 1 {rate.from_currency} = {rate.rate} {rate.to_currency} on {rate.rate_date}", 500),
                            amount=rate.rate, unit=f"{rate.to_currency}/{rate.from_currency}", source_ref=rate.source_ref)


def _rate_inputs(option: Option, components: list[CostComponent], currency: str) -> list[CalculationInput]:
    """The calculation inputs of the option's tax and exchange rate lines that ``components`` use, in the option's order."""
    used = {component.id for component in components}
    currencies = {component.currency for component in components} - {currency}
    return ([_tax_input(tax) for tax in option.tax_rates if used & set(tax.applies_to)]
            + [_exchange_input(rate) for rate in option.exchange_rates if rate.to_currency == currency and rate.from_currency in currencies])


def _schedule_text(component: CostComponent, months: tuple[int, ...], horizon_months: int) -> str:
    start = component.start_month or 1
    if component.frequency == "once":
        if start == 1:
            return ""
        return f" in month {start}" if months else f" × 0 (month {start} is after the {horizon_months}-month horizon)"
    if component.frequency == "monthly" and start == 1 and component.term_months is None:
        return f" × {horizon_months} months"
    count = len(months)
    name = "month" if component.frequency == "monthly" else f"{component.frequency} charge"
    return f" × {count} {name}{'' if count == 1 else 's'} from month {start}"


def lifecycle_total(option: Option, horizon_months: int, currency: str, *, calculation_id: str, as_of: date | None = None) -> Calculation:
    if isinstance(horizon_months, bool) or not isinstance(horizon_months, int) or not 1 <= horizon_months <= 120:
        raise CalculationError("Horizon must be an integer from 1 to 120 months")
    as_of = as_of if as_of is not None else datetime.now(timezone.utc).date()
    if type(as_of) is not date:
        raise CalculationError("Quote freshness requires an explicit calendar date")
    try:
        places = minor_units(currency)
    except ValueError as error:
        raise CalculationError(str(error)) from None
    _check_rate_dates(option, as_of)
    inputs = []
    missing = []
    terms = []
    rates, tax_bases = {}, {}
    if not any(component.status in {"included", "excluded"} for component in option.cost_components):
        missing.append("No included cost components were supplied; an explicit zero is required to establish zero cost.")
    with localcontext(Context(prec=64, rounding=ROUND_HALF_EVEN)) as context:
        context.prec = 64
        context.rounding = ROUND_HALF_EVEN
        context.traps[Inexact] = True
        context.traps[InvalidOperation] = True
        context.traps[Overflow] = True
        total = Decimal(0)
        for component in option.cost_components:
            if component.status == "not_applicable":
                continue
            months = charge_months(component, horizon_months)
            if component.status == "excluded":
                missing.append(f"{_label(component.label, 380)}: excluded from the supplied cost; confirm the applicable charge or mark it not applicable.")
                continue
            rate = _exchange_rate(option, component, currency)
            expired = component.quote_valid_until is not None and component.quote_valid_until < as_of
            if component.amount is None:
                detail = f"{_label(component.label, 200 if expired else 240)}: {_label(component.unknown_reason or 'Unknown', 220 if expired else 258)}"
                if expired:
                    detail = f"Quote expired {component.quote_valid_until}; obtain a current quote. {detail}"
                missing.append(_label(detail, 500))
                continue
            if expired:
                missing.append(f"{_label(component.label, 380)}: quote expired {component.quote_valid_until}; obtain a current quote for this comparison.")
            value, taxes = _line_amounts(option, component, rate, len(months))
            sign = -1 if component.kind == "discount" else 1
            total = _bounded(total + sign * value)
            for tax, amount in taxes:
                tax_bases[tax.id] = tax_bases.get(tax.id, Decimal(0)) + sign * value
                total = _bounded(total + sign * amount)
            if rate is not None:
                rates[rate.id] = rate
            inputs.append(CalculationInput(label=component.label, amount=component.amount, unit=component.currency, source_ref=component.source_ref))
            price = component.amount if rate is None else f"{component.amount} {component.currency} × {rate.rate} {rate.to_currency}/{rate.from_currency}"
            terms.append(f"{'−' if sign < 0 else '+'} {price} × {component.quantity}" + _schedule_text(component, months, horizon_months))
        for tax in option.tax_rates:
            if tax.id in tax_bases:
                base = tax_bases[tax.id]
                inputs.append(_tax_input(tax))
                terms.append(f"{'−' if base < 0 else '+'} {tax.percent}% × {abs(base):f} ({_label(tax.label, 120)})")
        inputs.extend(_exchange_input(rate) for rate in rates.values())
        if total < 0:
            raise CalculationError("Discounts cannot create a negative all-in cost")
        context.traps[Inexact] = False
        rounded = total.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)
        flags = ["final currency rounding"] if context.flags[Inexact] else []
        known = format(rounded, f".{places}f")
    formula = _label(" ".join(terms).lstrip("+ ") or "No included cost amounts", 2000)
    return Calculation(id=calculation_id, label=f"{_label(option.label, 470)}: {horizon_months}-month cost", operation="lifecycle_total", inputs=inputs, formula=formula, output=None if missing else known, unit=currency, currency=currency, horizon_months=horizon_months, rounding=f"{currency} minor unit ({places} decimal places), ROUND_HALF_EVEN (after exact component arithmetic)", flags=flags, missing_components=missing, known_subtotal=known)


# --- What an incomplete quote proves (calculation-readiness-4) ------------------------------------------------------
#
# A quote with open lines has no total, but its current priced lines can still bound one. Every amount is a nonnegative
# decimal (schemas/common.py) and only a discount subtracts (lifecycle_total), so an open charge can only raise the total
# and an open discount can only lower it. The report's cost verdicts (orchestration/reporting.py comparison_data) and its
# question ranking (reports/questions.py) take the open entries, the current subtotal and the interval arithmetic from
# here, so a failed cost limit and the questions' "lowest possible total" come from one lower bound.


def cost_direction(component: CostComponent) -> int:
    """How an amount on this line moves the total: 1 for a charge, -1 for a discount, 0 when its quantity is zero."""
    if Decimal(component.quantity) == 0:
        return 0
    return -1 if component.kind == "discount" else 1


def charged_units(option: Option, component: CostComponent, horizon_months: int, currency: str) -> Decimal | None:
    """How far the total moves for each unit of the line's amount: its quantity times its charges in the horizon
    (charge_months), times one plus the percentages of its option's taxes on it.

    None when that has no single value: terms that charge_months refuses, or a line in another currency than
    ``currency``, whose amount is not in the total's currency.
    """
    try:
        count = len(charge_months(component, horizon_months))
    except CalculationError:
        return None
    if component.currency != currency:
        return None
    with localcontext(Context(prec=64, rounding=ROUND_HALF_EVEN)):
        return Decimal(component.quantity) * count * (1 + sum((Decimal(tax.percent) / 100 for tax in _taxes(option, component)), Decimal(0)))


@dataclass(frozen=True)
class OpenCost:
    """An entry that can still change an option's total.

    It is either one current line whose amount is unknown or that the quote excludes, or the renewal of every applicable
    line that one expired quote covered: the included and excluded lines that share a source and an expiry date, because
    a current quote may price or exclude each of them differently. A not-applicable line is left out of every total, so
    it is never open and its dates are never read (prior-audit-recheck-a-7; docs/adr/0018).
    """

    lines: tuple[CostComponent, ...]
    #: The lines whose amount can move the total (a nonzero quantity).
    priced: tuple[CostComponent, ...]
    #: 1 if the entry can only raise the total, -1 if it can only lower it, 0 if it cannot move it, and None if it can
    #: move it either way (the renewal of a quote that covered both charges and discounts).
    direction: int | None
    #: The charged units of its one priced line (charged_units), or None when it has several, none or no single value.
    units: Decimal | None
    #: The date its quote expired, for the renewal of an expired quote.
    expiry: date | None = None


def open_costs(option: Option, horizon_months: int, *, as_of: date, currency: str) -> list[OpenCost]:
    """The option's open entries: its unknown or excluded current lines in order, then one per expired quote."""
    if type(as_of) is not date:
        raise CalculationError("Quote freshness requires an explicit calendar date")
    entries, expired = [], {}
    for component in option.cost_components:
        if component.status == "not_applicable":
            continue
        if component.quote_valid_until is not None and component.quote_valid_until < as_of:
            expired.setdefault((component.source_ref, component.quote_valid_until), []).append(component)
        elif component.status == "excluded" or component.status == "included" and component.amount is None:
            direction = cost_direction(component)
            entries.append(OpenCost((component,), (component,) if direction else (), direction,
                                    charged_units(option, component, horizon_months, currency)))
    for (_, expiry), lines in expired.items():
        priced = tuple(line for line in lines if cost_direction(line))
        directions = {cost_direction(line) for line in priced}
        direction = next(iter(directions), 0) if len(directions) <= 1 else None
        units = charged_units(option, priced[0], horizon_months, currency) if len(priced) == 1 else None
        entries.append(OpenCost(tuple(lines), priced, direction, units, expiry))
    return entries


def cost_interval(subtotal: Decimal | None, moves: Iterable[tuple[int | None, Decimal | None]], *,
                  charge_limit: Decimal | None = None) -> tuple[Decimal | None, Decimal | None]:
    """The lowest and highest totals that a known subtotal can reach once its open entries are settled.

    Each move is an entry's ``(direction, units)``. None stands for no limit on that side. The lower bound has none once
    any move can lower the total: only the input ceiling limits an unknown discount, and a lowest possible total never
    rests on that ceiling. The upper bound has none once any move can raise it, unless ``charge_limit`` caps each raising
    move that has a unit count at that amount per unit. Question ranking passes ``LINE_AMOUNT_LIMIT`` so that its
    intervals stay finite; cost_bounds, which the verdicts use, passes no cap.
    """
    if subtotal is None:
        return None, None
    lower = upper = subtotal
    with localcontext(Context(prec=64, rounding=ROUND_HALF_EVEN)):
        for direction, units in moves:
            if direction in {None, -1}:
                lower = None
            if direction in {None, 1} and upper is not None:
                upper = None if charge_limit is None or units is None else upper + charge_limit * units
    return lower, upper


@dataclass(frozen=True)
class CostBounds:
    """What an option's entered lines prove about its lifecycle total at a horizon, on a date."""

    #: The current known subtotal: the included, priced lines whose quotes have not expired, net of their discounts and
    #: rounded as lifecycle_total rounds. None when lifecycle_total refuses the lines (for example mixed currencies, or
    #: discounts larger than the charges they reduce).
    subtotal: Decimal | None
    #: True when the subtotal kept every input digit (no final currency rounding).
    exact: bool
    #: The lowest total that a settlement of the open entries can give: the subtotal, or None (no lower limit) when an
    #: open entry can lower the total, such as an unknown, excluded or expired discount, or when there is no subtotal.
    lower: Decimal | None
    #: The highest such total: the subtotal, or None (no upper limit) when an open entry, a missing standard charge
    #: category or the lack of any included or excluded line can raise it, or when there is no subtotal.
    upper: Decimal | None
    #: The open entries, as open_costs gives them.
    open: tuple[OpenCost, ...]


def cost_bounds(option: Option, currency: str, horizon_months: int, *, as_of: date) -> CostBounds:
    """Bound the option's total at ``horizon_months`` from its current priced lines, as of ``as_of``.

    If lifecycle_total refuses the option's lines, or its current lines alone, there is no subtotal and neither bound.
    Otherwise the lower bound is the current known subtotal unless an open entry can lower the total, and the upper bound
    is the same subtotal unless something can raise it. ``as_of`` must be a calendar date (CalculationError otherwise).
    """
    entries = tuple(open_costs(option, horizon_months, as_of=as_of, currency=currency))
    current = [part for part in option.cost_components if part.quote_valid_until is None or part.quote_valid_until >= as_of]
    try:
        lifecycle_total(option, horizon_months, currency, calculation_id="calc_cost_bounds", as_of=as_of)
        calculation = lifecycle_total(option.model_copy(update={"cost_components": current}), horizon_months, currency,
                                      calculation_id="calc_cost_bounds", as_of=as_of)
    except (CalculationError, ValueError):
        return CostBounds(None, False, None, None, entries)
    moves = [(entry.direction, entry.units) for entry in entries]
    present = {part.kind for part in option.cost_components}
    moves.extend((1, None) for kind in STANDARD_COST_KINDS if kind not in present)
    if not any(part.status in {"included", "excluded"} for part in option.cost_components):
        moves.append((1, None))
    subtotal = Decimal(calculation.known_subtotal)
    lower, upper = cost_interval(subtotal, moves)
    return CostBounds(subtotal, not calculation.flags, lower, upper, entries)


def _linear(component: CostComponent) -> bool:
    """True for a line charged once in month 1, or every month from month 1 for the whole horizon."""
    return component.frequency in {"once", "monthly"} and (component.start_month or 1) == 1 and component.term_months is None


def cost_schedule(option: Option, currency: str, *, as_of: date) -> tuple[Decimal, Decimal]:
    """Net one-time and monthly charges under the supplied, current terms, converted and taxed as lifecycle_total counts them.

    Only a quote whose included lines are each charged once in month 1, or every month from month 1 with no term, splits
    this way.
    Any other schedule (a start month, a term, a quarterly or annual charge) raises CalculationError, as do the refusals
    of lifecycle_total (an ambiguous line, a line in another currency with no rate line to convert it).
    """
    if type(as_of) is not date:
        raise CalculationError("Quote freshness requires an explicit calendar date")
    _check_rate_dates(option, as_of)
    with localcontext(Context(prec=64, rounding=ROUND_HALF_EVEN)):
        if not any(component.status == "included" for component in option.cost_components) or any(component.status == "excluded" for component in option.cost_components):
            raise CalculationError("Break-even requires explicit complete costs in both options")
        upfront, monthly = Decimal(0), Decimal(0)
        for component in option.cost_components:
            if component.status != "included":
                continue
            if component.amount is None:
                raise CalculationError("Break-even requires complete costs in one currency")
            rate = _exchange_rate(option, component, currency)
            if component.quote_valid_until is not None and component.quote_valid_until < as_of:
                raise CalculationError("Break-even requires current quotes as of the comparison date")
            _check_terms(component)
            if not _linear(component):
                raise CalculationError("A one-time and monthly split needs one-time charges in month 1 and monthly charges "
                                       "from month 1 for the whole horizon; this quote has a start month, a term, or a "
                                       "quarterly or annual charge")
            value, taxes = _line_amounts(option, component, rate, 1)
            amount = value + sum((tax_amount for _, tax_amount in taxes), Decimal(0))
            amount = -amount if component.kind == "discount" else amount
            if component.frequency == "monthly":
                monthly += amount
            else:
                upfront += amount
        return upfront, monthly


def break_even(first: Option, second: Option, currency: str, *, as_of: date | None = None) -> Calculation:
    as_of = as_of if as_of is not None else datetime.now(timezone.utc).date()
    with localcontext(Context(prec=64, rounding=ROUND_HALF_EVEN)) as context:
        a_upfront, a_monthly = cost_schedule(first, currency, as_of=as_of)
        b_upfront, b_monthly = cost_schedule(second, currency, as_of=as_of)
        divisor = a_monthly - b_monthly
        if divisor == 0:
            raise CalculationError("No unique break-even month exists for equal recurring costs")
        result = _bounded((b_upfront - a_upfront) / divisor)
        if result < 0:
            raise CalculationError("No nonnegative break-even month exists")
        rendered = format(result, "f")
        if len(rendered) > 96:
            raise CalculationError("Break-even result exceeds output bounds")
        flags = ["division rounded at Decimal precision 64"] if context.flags[Inexact] else []
    inputs = [CalculationInput(label=f"{_label(option.label, 240)}: {_label(component.label, 258)}", amount=component.amount, unit=f"{component.currency}/month" if component.frequency == "monthly" else component.currency, source_ref=component.source_ref) for option in (first, second) for component in option.cost_components if component.status == "included"]
    for option in (first, second):
        inputs.extend(_rate_inputs(option, [component for component in option.cost_components if component.status == "included"], currency))
    return Calculation(id="calc_break_even", label="A/B break-even horizon", operation="break_even", inputs=inputs, formula=f"({b_upfront} − {a_upfront}) ÷ ({a_monthly} − {b_monthly})", output=rendered, unit="months", rounding="Decimal precision 64; division flags retained", flags=flags)


# --- The owner's present-value sensitivity (calculation-readiness-7) ---------------------------------------------------


def present_value(option: Option, horizon_months: int, currency: str, annual_rate: str, *, as_of: date) -> PresentValue:
    """The present value, at the valuation month, of the option's charges over the horizon at ``annual_rate`` % a year.

    A sensitivity beside the nominal total, never a replacement for it. Each charge (charge_months), converted and taxed
    as lifecycle_total counts it, is discounted from the start of the month it falls in at annual_rate / 12 % a month,
    compounded monthly; month 1, the valuation month, is not discounted. An option that lifecycle_total cannot total
    completely raises CalculationError.
    """
    calculation = lifecycle_total(option, horizon_months, currency, calculation_id="calc_present_value", as_of=as_of)
    if calculation.output is None:
        raise CalculationError("A present value needs a complete nominal total")
    places = minor_units(currency)
    with localcontext(Context(prec=64, rounding=ROUND_HALF_EVEN)):
        factor = 1 / (1 + Decimal(annual_rate) / 1200)
        discounts = [factor ** elapsed for elapsed in range(horizon_months)]
        value = Decimal(0)
        for component in option.cost_components:
            if component.status != "included":
                continue
            charge, taxes = _line_amounts(option, component, _exchange_rate(option, component, currency), 1)
            charge += sum((amount for _, amount in taxes), Decimal(0))
            weight = sum((discounts[month - 1] for month in charge_months(component, horizon_months)), Decimal(0))
            value += -charge * weight if component.kind == "discount" else charge * weight
        rounded = value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)
        if rounded.is_zero():
            rounded = abs(rounded)  # a zero is written without a sign
    method = (f"Each charge, converted and taxed as in the nominal total, is discounted from the start of the month it falls "
              f"in at {annual_rate}% a year ({annual_rate}/12% a month, compounded monthly); month 1, the valuation month, is "
              f"not discounted. Decimal precision 64, rounded to {currency} minor units (ROUND_HALF_EVEN).")
    return PresentValue(annual_rate=annual_rate, value=format(rounded, f".{places}f"), method=method)
