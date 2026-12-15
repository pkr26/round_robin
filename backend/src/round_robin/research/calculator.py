"""Bounded Decimal arithmetic; formulas are descriptive output, never executable input."""

from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Context, Decimal, Inexact, InvalidOperation, Overflow, ROUND_HALF_EVEN, localcontext
from typing import Iterable, Literal, Self

from pydantic import Field, model_validator

from round_robin.schemas.briefs import CostComponent, Option
from round_robin.schemas.common import Contract, checked_decimal
from round_robin.schemas.evidence import Calculation, CalculationInput
from .currencies import minor_units

MAX_INTERMEDIATE = Decimal("1e30")
#: The charge categories a complete quote states, each as an amount or as not applicable. An option without a line of
#: one of these kinds may still owe that charge, so its entered lines cannot prove the charge zero.
STANDARD_COST_KINDS = ("upfront", "installation", "recurring", "maintenance", "tax_delivery")
#: The largest amount one cost line can hold per unit (schemas/common.py ``money``).
LINE_AMOUNT_LIMIT = Decimal("1000000000000")


class CalculationError(ValueError):
    pass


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
    operation: Literal["add", "subtract", "multiply", "divide"]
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
    inputs = []
    missing = []
    terms = []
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
            if component.status == "excluded":
                missing.append(f"{_label(component.label, 380)}: excluded from the supplied cost; confirm the applicable charge or mark it not applicable.")
                continue
            if component.status != "included":
                continue
            if component.currency != currency:
                raise CalculationError("Currency conversion requires a separately dated rate; mixed currencies cannot be totaled")
            expired = component.quote_valid_until is not None and component.quote_valid_until < as_of
            if component.amount is None:
                detail = f"{_label(component.label, 200 if expired else 240)}: {_label(component.unknown_reason or 'Unknown', 220 if expired else 258)}"
                if expired:
                    detail = f"Quote expired {component.quote_valid_until}; obtain a current quote. {detail}"
                missing.append(_label(detail, 500))
                continue
            if expired:
                missing.append(f"{_label(component.label, 380)}: quote expired {component.quote_valid_until}; obtain a current quote for this comparison.")
            months = horizon_months if component.frequency == "monthly" else 1
            value = _bounded(Decimal(component.amount) * Decimal(component.quantity) * months)
            total = _bounded(total - value if component.kind == "discount" else total + value)
            inputs.append(CalculationInput(label=component.label, amount=component.amount, unit=currency, source_ref=component.source_ref))
            sign = "−" if component.kind == "discount" else "+"
            terms.append(f"{sign} {component.amount} × {component.quantity}" + (f" × {horizon_months} months" if component.frequency == "monthly" else ""))
        if total < 0:
            raise CalculationError("Discounts cannot create a negative all-in cost")
        context.traps[Inexact] = False
        rounded = total.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)
        flags = ["final currency rounding"] if context.flags[Inexact] else []
        known = format(rounded, f".{places}f")
    return Calculation(id=calculation_id, label=f"{_label(option.label, 470)}: {horizon_months}-month cost", operation="lifecycle_total", inputs=inputs, formula=" ".join(terms).lstrip("+ ") or "No included cost amounts", output=None if missing else known, unit=currency, currency=currency, horizon_months=horizon_months, rounding=f"{currency} minor unit ({places} decimal places), ROUND_HALF_EVEN (after exact component arithmetic)", flags=flags, missing_components=missing, known_subtotal=known)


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


def charged_units(component: CostComponent, horizon_months: int) -> Decimal:
    """How many times the total counts the line's amount: its quantity, times the horizon's months for a monthly line."""
    return Decimal(component.quantity) * (horizon_months if component.frequency == "monthly" else 1)


@dataclass(frozen=True)
class OpenCost:
    """An entry that can still change an option's total.

    It is either one current line whose amount is unknown or that the quote excludes, or the renewal of every line that
    one expired quote covered: the lines that share a source and an expiry date, whatever their status, because a current
    quote may price, exclude or apply each of them differently.
    """

    lines: tuple[CostComponent, ...]
    #: The lines whose amount can move the total (a nonzero quantity).
    priced: tuple[CostComponent, ...]
    #: 1 if the entry can only raise the total, -1 if it can only lower it, 0 if it cannot move it, and None if it can
    #: move it either way (the renewal of a quote that covered both charges and discounts).
    direction: int | None
    #: The charged units of its one priced line, or None when it has several or none.
    units: Decimal | None
    #: The date its quote expired, for the renewal of an expired quote.
    expiry: date | None = None


def open_costs(option: Option, horizon_months: int, *, as_of: date) -> list[OpenCost]:
    """The option's open entries: its unknown or excluded current lines in order, then one per expired quote."""
    if type(as_of) is not date:
        raise CalculationError("Quote freshness requires an explicit calendar date")
    entries, expired = [], {}
    for component in option.cost_components:
        if component.quote_valid_until is not None and component.quote_valid_until < as_of:
            expired.setdefault((component.source_ref, component.quote_valid_until), []).append(component)
        elif component.status == "excluded" or component.status == "included" and component.amount is None:
            direction = cost_direction(component)
            entries.append(OpenCost((component,), (component,) if direction else (), direction, charged_units(component, horizon_months)))
    for (_, expiry), lines in expired.items():
        priced = tuple(line for line in lines if cost_direction(line))
        directions = {cost_direction(line) for line in priced}
        direction = next(iter(directions), 0) if len(directions) <= 1 else None
        entries.append(OpenCost(tuple(lines), priced, direction, charged_units(priced[0], horizon_months) if len(priced) == 1 else None, expiry))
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
    entries = tuple(open_costs(option, horizon_months, as_of=as_of))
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


def cost_schedule(option: Option, currency: str, *, as_of: date) -> tuple[Decimal, Decimal]:
    """Net one-time and monthly charges under the supplied, current terms."""
    if type(as_of) is not date:
        raise CalculationError("Quote freshness requires an explicit calendar date")
    with localcontext(Context(prec=64, rounding=ROUND_HALF_EVEN)):
        if not any(component.status == "included" for component in option.cost_components) or any(component.status == "excluded" for component in option.cost_components):
            raise CalculationError("Break-even requires explicit complete costs in both options")
        upfront, monthly = Decimal(0), Decimal(0)
        for component in option.cost_components:
            if component.status != "included":
                continue
            if component.amount is None or component.currency != currency:
                raise CalculationError("Break-even requires complete costs in one currency")
            if component.quote_valid_until is not None and component.quote_valid_until < as_of:
                raise CalculationError("Break-even requires current quotes as of the comparison date")
            amount = Decimal(component.amount) * Decimal(component.quantity)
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
    inputs = [CalculationInput(label=f"{_label(option.label, 240)}: {_label(component.label, 258)}", amount=component.amount, unit=f"{currency}/month" if component.frequency == "monthly" else currency, source_ref=component.source_ref) for option in (first, second) for component in option.cost_components if component.status == "included"]
    return Calculation(id="calc_break_even", label="A/B break-even horizon", operation="break_even", inputs=inputs, formula=f"({b_upfront} − {a_upfront}) ÷ ({a_monthly} − {b_monthly})", output=rendered, unit="months", rounding="Decimal precision 64; division flags retained", flags=flags)
