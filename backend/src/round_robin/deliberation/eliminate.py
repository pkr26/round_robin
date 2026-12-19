"""Rule 1 of board-decision-v2: which options are eliminated, and why (IMPROVEMENT_PLAN 2.8; redesign note section 4).

An option is eliminated when one of its must-haves fails in one of three ways:

- 1a, the calculator: its cost over the Frame's horizon exceeds a must-have budget, or, while its quote is incomplete,
  its lowest possible total does (domain/calculator.py cost_bounds: its current priced lines, when nothing still open
  can lower the total; calculation-readiness-4, docs/adr/0015). The calculator also settles a budget as passed when the
  total, or while the quote is incomplete its highest possible total, is within it. The owner decides the budget's
  scope and the calculator its arithmetic: an owner's attestation that the budget does not apply to an option takes
  that option out of the budget, so 1a never checks it (``exempt_from_budget``), while an owner's "pass" never stops 1a;
- 1b, the owner: the owner attests that it fails a must-have (calculation-readiness-3);
- 1c, the Board: its aggregated cell is a failure that two counted seats agree on, or that an uninvolved verification
  upheld (deliberation/board.py), so on evidence of its own party, the owner or a neutral source (security-1). A
  contested cell, or one seat's reading alone, never eliminates (calculation-readiness-2). No reading on the Frame's
  budget criterion counts, so 1c never applies to the budget: only 1a and 1b do.

A budget that is not a must-have eliminates nothing, whatever the calculator or the owner says of it. DEFER is never
eliminated.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR, Context, Decimal, localcontext

from round_robin.deliberation.board import Aggregate, Board, seats_phrase
from round_robin.domain.calculator import LINE_AMOUNT_LIMIT, STANDARD_COST_KINDS, CalculationError, CostBounds, Option, cost_bounds, lifecycle_total
from round_robin.domain.frame import Frame, FrameOption
from round_robin.domain.money import minor_units

__all__ = ["CostCheck", "Elimination"]


def excerpt(text: str, limit: int = 80) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def sentence(text: str) -> str:
    """``text`` with its first letter capitalized and the rest unchanged."""
    return text[:1].upper() + text[1:]


def amount(currency: str, value: Decimal) -> str:
    """``value`` in ``currency``, to the currency's minor unit when that loses nothing, otherwise as it is."""
    with localcontext(Context(prec=96)):
        places = Decimal(1).scaleb(-minor_units(currency))
        shown = value.quantize(places) if value == value.quantize(places, rounding=ROUND_FLOOR) else value.normalize()
    return f"{currency} {shown:f}"


@dataclass(frozen=True)
class CostCheck:
    """What the calculator proves about a priced option's cost on the valuation date."""

    option: str
    #: unavailable when the calculator refuses the quote; otherwise unlimited when the Frame has no budget, and else, against
    #: the budget, pass, fail or open (not settled).
    status: str
    #: The total, when the calculator totals a complete quote: it has an applicable line, every applicable line is priced
    #: and its quote has not expired, and every standard cost category has a line; None otherwise.
    total: Decimal | None
    #: The lowest and highest totals the open entries allow (cost_bounds; None when no limit is proven).
    lower: Decimal | None
    upper: Decimal | None
    #: What keeps the total open, in words.
    open: tuple[str, ...]
    #: While the status is open and the quote has a lowest possible total: for each open entry that is one priced charge
    #: line in the total's currency, its ID, its label and the least amount on the currency's minor-unit grid at which the
    #: calculator fails the budget whatever else is still open, found with the calculator itself (_thresholds); such an
    #: entry that no amount up to LINE_AMOUNT_LIMIT makes fail is left out. Empty in every other case.
    thresholds: tuple[tuple[str, str, Decimal], ...]
    reason: str

    @property
    def high(self) -> Decimal | None:
        """The total, or the highest possible total while the quote is incomplete."""
        return self.total if self.total is not None else self.upper


def _open_entries(bounds: CostBounds, missing: tuple[str, ...], stated: bool) -> tuple[str, ...]:
    entries = []
    for entry in bounds.open:
        first = entry.lines[0]
        why = (f"quote expired {entry.expiry}" if entry.expiry is not None else "excluded from the quote" if first.status == "excluded"
               else first.unknown_reason or "amount not given")
        entries.append(f"{excerpt(', '.join(line.label for line in entry.lines), 120)} ({excerpt(why, 120)})")
    entries.extend(f"no {kind.replace('_', ' ')} line" for kind in missing)
    return tuple(entries) if stated else (*entries, "no line states a cost")


def _least(needed: Decimal, units: Decimal, step: Decimal, exact: bool) -> Decimal:
    """An amount on the ``step`` grid at which the charge (the amount times ``units``) already breaks the budget: the least
    multiple of ``step`` whose charge reaches ``needed`` or, when the subtotal was rounded, exceeds it (see _thresholds)."""
    ratio = needed / units
    return ratio.quantize(step, rounding=ROUND_CEILING) if exact else ratio.quantize(step, rounding=ROUND_FLOOR) + step


@dataclass(frozen=True)
class _Repricing:
    """One open line of a quote, priced at a trial amount as an included, current line, against the budget."""

    quote: Option
    line: str
    cap: Decimal
    currency: str
    months: int
    valuation_date: date

    def fails(self, value: Decimal) -> bool:
        """Whether the calculator fails the budget once the line is priced at ``value``: its lowest possible total, with
        whatever else is still open, exceeds the cap."""
        update = {"amount": format(value, "f"), "status": "included", "unknown_reason": None, "quote_valid_until": None}
        lines = [line.model_copy(update=update) if line.id == self.line else line for line in self.quote.cost_components]
        lower = cost_bounds(self.quote.model_copy(update={"cost_components": lines}), self.currency, self.months, as_of=self.valuation_date).lower
        return lower is not None and lower > self.cap


def _least_failing(trial: _Repricing, needed: Decimal, units: Decimal, step: Decimal, exact: bool) -> Decimal | None:
    """The least multiple of ``step``, up to LINE_AMOUNT_LIMIT, at which ``trial`` fails, or None when it fails at none:
    by bisection between a multiple at which it cannot fail and one at which it does (see _thresholds)."""
    high = min(int(_least(needed, units, step, exact) / step), int(LINE_AMOUNT_LIMIT / step))
    if not trial.fails(high * step):
        return None
    low = max(int((needed - step) / units / step) - 1, 0)
    while high - low > 1:
        middle = (low + high) // 2
        if trial.fails(middle * step):
            high = middle
        else:
            low = middle
    return high * step


def _thresholds(cap: Decimal, bounds: CostBounds, option: FrameOption, months: int, valuation_date: date,
                currency: str) -> tuple[tuple[str, str, Decimal], ...]:
    """Where an open charge alone breaks the budget: for each open entry that can only raise the total and has one priced
    line in the total's currency, the least amount on the currency's minor-unit grid at which the calculator, with that
    line priced and current, fails the budget whatever else is still open. It is found with the calculator itself.

    Why the search finds it. Let L be the current lowest possible total, S the exact sum it was rounded from, u the
    line's charged units, g the minor unit and c the budget floored to the grid. lifecycle_total rounds the exact total
    half-even to the grid, and |S - L| <= g/2, with S = L when nothing was rounded (CostBounds.exact). Priced at a, the
    total's exact value is S + a*u, which never falls as a grows (the line is a charge, u > 0), and rounding keeps that
    order, so the amounts at which it fails are every amount from the least one up. It fails exactly when the rounded
    total is at least c + g, the first grid value above the budget. _least's estimate fails: when S = L its charge
    reaches needed, which is c + g - L, so the total reaches c + g; otherwise its charge exceeds needed, so
    S + a*u > c + g/2, which rounds to c + g or more. The start of the bisection cannot fail: below (needed - g) / u,
    S + a*u < c + g/2, which rounds to c or less; and a = 0 cannot, because it leaves the current lowest total, within
    the budget while the status is open. The top of the bisection is the estimate, or LINE_AMOUNT_LIMIT, the most a
    line can hold per unit, when the estimate is above it; when the line does not fail even there, no amount a quote
    can state makes it fail, and that charge has no threshold."""
    if bounds.lower is None:
        return ()
    found = []
    with localcontext(Context(prec=64)):
        step = Decimal(1).scaleb(-minor_units(currency))
        needed = cap.quantize(step, rounding=ROUND_FLOOR) + step - bounds.lower
        for entry in bounds.open:
            if entry.direction != 1 or entry.units is None or entry.units <= 0:
                continue
            line = entry.priced[0]
            least = _least_failing(_Repricing(option.quote, line.id, cap, currency, months, valuation_date), needed, entry.units, step, bounds.exact)
            if least is not None:
                found.append((line.id, excerpt(line.label), least))
    return tuple(found)


def _status(cap: Decimal | None, total: Decimal | None, lower: Decimal | None, upper: Decimal | None) -> str:
    if cap is None:
        return "unlimited"
    if total is not None:
        return "pass" if total <= cap else "fail"
    if lower is not None and lower > cap:
        return "fail"
    return "pass" if upper is not None and upper <= cap else "open"


def _reason(frame: Frame, option: FrameOption, check: CostCheck, cap: Decimal | None) -> str:
    name, months, currency = excerpt(option.label), frame.horizon_months, frame.currency
    if check.status == "unlimited":
        return f"{name}'s {months}-month cost: " + (amount(currency, check.total) if check.total is not None else "not complete")
    budget = amount(currency, cap)
    if check.total is not None:
        verb = "is within" if check.status == "pass" else "exceeds"
        return f"{name}'s {months}-month cost, {amount(currency, check.total)}, {verb} the budget of {budget}."
    if check.status == "fail":
        return (f"Even the lowest possible {months}-month cost of {name}, {amount(currency, check.lower)}, exceeds the budget of {budget}: "
                "its current priced lines already total that, and nothing still open can lower it.")
    if check.status == "pass":
        return (f"Even the highest possible {months}-month cost of {name}, {amount(currency, check.upper)}, is within the budget of {budget}: "
                "its current priced lines total that, and nothing still open can raise it.")
    above = "".join(f" At {amount(currency, value)} or more for {line}, it fails the budget whatever else is still open."
                    for _, line, value in check.thresholds)
    return f"{name}'s {months}-month cost is not settled against the budget of {budget}: {'; '.join(check.open)}.{above}"


def _cost_check(frame: Frame, option: FrameOption, cap: Decimal | None, valuation_date: date) -> CostCheck:
    quote, currency, months = option.quote, frame.currency, frame.horizon_months
    try:
        calculation = lifecycle_total(quote, months, currency, calculation_id="calc_council", as_of=valuation_date)
    except ValueError as error:
        detail = f": {error}" if isinstance(error, CalculationError) else "; check its units and currencies"
        return CostCheck(option.id, "unavailable", None, None, None, (), (), f"{excerpt(option.label)}: cost calculation unavailable{detail}")
    bounds = cost_bounds(quote, currency, months, as_of=valuation_date)
    missing = tuple(kind for kind in STANDARD_COST_KINDS if kind not in {line.kind for line in quote.cost_components})
    total = Decimal(calculation.output) if calculation.output is not None and not missing else None
    status = _status(cap, total, bounds.lower, bounds.upper)
    stated = any(line.status in ("included", "excluded") for line in quote.cost_components)
    thresholds = _thresholds(cap, bounds, option, months, valuation_date, currency) if status == "open" else ()
    check = CostCheck(option.id, status, total, bounds.lower, bounds.upper, () if total is not None else _open_entries(bounds, missing, stated),
                      thresholds, "")
    return replace(check, reason=_reason(frame, option, check, cap))


def cost_checks(frame: Frame, valuation_date: date) -> dict[str, CostCheck]:
    """The calculator's check of every priced option's cost on ``valuation_date``, against the Frame's budget if any."""
    budget = frame.budget
    cap = budget.limit.cap if budget is not None else None
    return {option.id: _cost_check(frame, option, cap, valuation_date) for option in frame.options if option.priced}


def settled_by_calculator(frame: Frame, costs: Mapping[str, CostCheck]) -> dict[tuple[str, str], str]:
    """The budget cells the calculator settles: pass or fail, for every priced option it proves either way."""
    budget = frame.budget
    if budget is None:
        return {}
    return {(option, budget.id): check.status for option, check in costs.items() if check.status in ("pass", "fail")}


@dataclass(frozen=True)
class Elimination:
    option: str
    rule: str
    criterion: str
    reason: str


def exempt_from_budget(frame: Frame, board: Board) -> frozenset[str]:
    """The options the owner attests the Frame's budget does not apply to. The owner decides the budget's scope, so rule
    1a never checks them; the calculator still totals their quotes."""
    budget = frame.budget
    if budget is None:
        return frozenset()
    return frozenset(item.option for item in board.attestations if item.criterion == budget.id and item.verdict == "not_applicable")


def _by_calculator(frame: Frame, costs: Mapping[str, CostCheck], exempt: frozenset[str]) -> list[Elimination]:
    budget = frame.budget
    if budget is None or not budget.must_have:
        return []
    return [Elimination(option, "1a", budget.id, check.reason) for option, check in costs.items()
            if check.status == "fail" and option not in exempt]


def _by_owner(frame: Frame, board: Board) -> list[Elimination]:
    must = set(frame.must_haves)
    return [Elimination(item.option, "1b", item.criterion,
                        f"The owner attests that {excerpt(frame.option(item.option).label)} fails “{excerpt(frame.criterion(item.criterion).label)}”.")
            for item in board.attestations if item.verdict == "fail" and item.criterion in must]


def _by_board(frame: Frame, matrix: Mapping[tuple[str, str], Aggregate]) -> list[Elimination]:
    found = []
    for criterion in frame.must_haves:
        for option in frame.option_ids:
            cell = matrix[(option, criterion)]
            if cell.value != "fail" or cell.basis not in ("agreement", "verification"):
                continue
            what = f"{excerpt(frame.option(option).label)} fails “{excerpt(frame.criterion(criterion).label)}”"
            found.append(Elimination(option, "1c", criterion, f"{sentence(seats_phrase(cell.failed_by))} agree, on evidence that counts, that {what}."
                                     if cell.basis == "agreement" else f"An uninvolved verification upheld the reading that {what}."))
    return found


def eliminations(frame: Frame, board: Board, matrix: Mapping[tuple[str, str], Aggregate], costs: Mapping[str, CostCheck]) -> tuple[Elimination, ...]:
    """Every elimination by rule 1, in Frame order of option, then criterion, then rule."""
    options = {option: index for index, option in enumerate(frame.option_ids)}
    criteria = {criterion: index for index, criterion in enumerate(frame.criterion_ids)}
    found = [*_by_calculator(frame, costs, exempt_from_budget(frame, board)), *_by_owner(frame, board), *_by_board(frame, matrix)]
    return tuple(sorted(found, key=lambda item: (options[item.option], criteria[item.criterion], item.rule)))
