"""board-decision-v2: the Council's computed, evidence-gated decision (IMPROVEMENT_PLAN 2.8 and 2.11; owner decision D1).

``decide(frame, board, valuation_date=..., recorded_on=...)`` reads nothing but its arguments and
``decimal.DefaultContext``, on which the decimal contexts that deliberation/eliminate.py and the calculator create are
based, and no model takes part: while ``decimal.DefaultContext`` is unchanged, the same Frame, Board and dates always give
the same Decision. It reads only the canonical Board (deliberation/board.py ``canonical``), so the order in which the
Board's parts arrived changes nothing in the Decision. Renaming the seats' letters changes the Decision only by that
renaming, by the letter order of the lists kept in seat order and by the Board's hash, and the seats' vendors and peer
order change nothing but the Board's hash. It applies the plan's rules in order:

1. eliminations by the calculator, the owner and the Board's counted readings (deliberation/eliminate.py);
2. to 4. the quorum, each voting seat's top among the remaining options and DEFER, and the status (deliberation/vote.py);
5. the criteria cross-check: when the owner's ranked criteria point elsewhere than the recommended option, that is a
   decisive crux, readiness is conditional and the status is unchanged;
6. readiness, a separate axis (decision/readiness.py): a consensus or majority is ready to choose only when the owner
   has attested every must-have of its option (on a priced option's must-have budget the owner's "pass" also waits for
   the calculation to settle the budget as passed, while the owner's "not applicable" takes the option out of the
   budget), none of its must-haves is contested or rests on one seat's reading, no owner attestation overturns a
   reading a voting seat cited as decisive, the criteria cross-check agrees, no known unknown that bears on the choice
   remains (one about a criterion on which the owner has attested the option no longer does), and every dated input it
   rests on is current; readiness never changes the vote;
7. the lean, for display only (deliberation/board.py ``lean_ranges``);
8. what would change: each open must-have cell (contested, one seat's reading, or unknown) of an option still in the
   running, and each must-have budget of such an option on which the owner's attestation is "pass" while the calculator
   leaves it open or cannot total the quote, is resolved as a failure, rules 1 to 4 are computed again, and every
   resolution that changes the status or the recommended option is listed with its new status. Resolving any of them as
   met never changes those, because neither an open cell nor a met one eliminates anything; and rules 5 and 6 never
   change the status or the option.

The plan's two clarifications (redesign note section 4) are built in: unsupported, rival-party and unbound readings never
enter aggregation, and a seat's failing reading eliminates only when two counted seats agree on it or an uninvolved
verification upholds it (deliberation/board.py); and an owner attestation that overturns a reading a voting seat cited as
decisive is a decisive crux, which keeps the choice from being ready and names reconvening the advisers as the way to
settle it. On the Frame's budget criterion no reading counts at all: only the calculation or the owner's attestation
settles a budget's cell, so only rules 1a and 1b eliminate on it. The owner decides the budget's scope and the calculator
its arithmetic. The owner's "not applicable" takes the option out of the budget, so rule 1a never checks it. The owner's
"pass" does not stop rule 1a from eliminating on a proven failure; and while the calculator leaves a priced option's
must-have budget open or cannot total its quote, the owner's "pass" on it waits for the calculation: the option, if
chosen, is not ready (rule 6), and rule 8 resolves the budget as a failure while the option is in the running. The
owner's "fail" on a must-have budget eliminates by rule 1b.

The lapses of an option rule 1 eliminated are notes only when one of that option's eliminations survives the renewal
of every kind of lapse the option has (``_survivals``); otherwise they keep the choice from being ready
(decision/readiness.py). A 1a elimination survives an expired quote: the calculator counts an expired line's renewal as
open, and it eliminates on a lowest possible total only while no open entry can lower the total (an open discount
leaves no lowest total), so a renewal can only raise it. It does not survive a quote past its freshness
window, whose price it still counts and a current price could lower. A 1b elimination on a criterion other than the
budget survives both. A 1c elimination survives a quote past its window, because that quote's readings still count,
and survives an expired quote when its cell is still a counted failure with every expired source counted as current. A
1b elimination on the budget survives neither, because a current price could change the owner's verdict on it. An
expired quote on a rival still in the running is a note only when the rival cannot undercut the choice and is not
revisable (``_revisable``): no reading on it would count but for citing one of its own expired quotes, and its budget's
cell in the matrix is not open or, settled as met, would leave the owner's ranked criteria pointing to the chosen option.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from fractions import Fraction

from round_robin.decision.readiness import (QuoteLine, answered, council_freshness, council_readiness, expired_sources, frame_quote_lines)
from round_robin.deliberation.board import (EXPIRED_SET_ASIDE, Aggregate, Board, InvalidBoard, aggregate, board_sha256, canonical, check_board,
                                            lean_ranges, satisfied, seats_phrase, set_aside)
from round_robin.deliberation.eliminate import (CostCheck, Elimination, amount, cost_checks, eliminations, excerpt, sentence,
                                                settled_by_calculator)
from round_robin.deliberation.vote import (Vote, borda, count_votes, criteria_leaders, criteria_scores, roc_weights, strongest)
from round_robin.domain.frame import DEFER, Frame

__all__ = ["RULE_VERSION", "Change", "Crux", "Decision", "Dissent", "decide"]

RULE_VERSION = "board-decision-v2"


@dataclass(frozen=True)
class Dissent:
    """A voting seat whose top is not the majority's pick, in its own words (the minority report)."""

    seat: str
    lens: str
    top: str
    statement: str


@dataclass(frozen=True)
class Crux:
    id: str
    #: contested, single (one seat's reading), unknown (an open cell nothing has settled, or a must-have budget whose
    #: owner's "pass" waits for the calculation to settle it), owner_overturn or criteria.
    kind: str
    option: str | None
    criterion: str | None
    #: For a cell, whether its failure would change the recommended option. An owner's overturn and the criteria
    #: cross-check are always decisive: each keeps a choice from being ready.
    decisive: bool
    text: str
    settle: str


@dataclass(frozen=True)
class Change:
    """One resolution of a crux that changes the status or the recommended option (rule 8)."""

    crux: str
    option: str
    criterion: str
    resolution: str
    status: str
    recommended: str | None
    #: For a budget of a priced option, its cost check's thresholds (deliberation/eliminate.py CostCheck.thresholds); empty
    #: otherwise.
    thresholds: tuple[tuple[str, str, Decimal], ...]
    text: str


@dataclass(frozen=True)
class Decision:
    rule_version: str
    status: str
    recommended: str | None
    #: "3-0", "2-1" and so on for a consensus or majority; None otherwise.
    agreement: str | None
    tops: tuple[tuple[str, str], ...]
    tally: tuple[tuple[str, int], ...]
    borda: tuple[tuple[str, int], ...]
    #: For a split, the two strongest cases by Borda count.
    strongest: tuple[str, ...]
    minority: tuple[Dissent, ...]
    #: The seats with no vote: assigned advocates, and seats with no valid final position.
    not_voting: tuple[str, ...]
    eliminated: tuple[Elimination, ...]
    matrix: tuple[Aggregate, ...]
    costs: tuple[CostCheck, ...]
    weights: tuple[tuple[str, Fraction], ...]
    scores: tuple[tuple[str, Fraction], ...]
    cruxes: tuple[Crux, ...]
    what_would_change: tuple[Change, ...]
    #: The cell cruxes an uninvolved verification could settle: those that are contested or rest on one seat's reading
    #: (IMPROVEMENT_PLAN 2.4 R4).
    verify: tuple[tuple[str, str], ...]
    readiness: str
    #: Why the readiness is what it is: for ready_to_choose its reason; otherwise the lead sentence (without a pick) and
    #: the conditions. The freshness notes come last in every case: the lapses the freshness rules note rather than count
    #: as conditions (decision/readiness.py).
    reasons: tuple[str, ...]
    #: The conditions alone, which ``reasons`` holds between the lead sentence and the freshness notes: what keeps a chosen
    #: option from being ready or, without one, the lapses.
    conditions: tuple[str, ...]
    #: The scope notes (a criterion that does not apply to some, but not all, of the options in the running) and the cost
    #: notes (each quote the calculator refuses; each owner's pass on a budget the calculator fails, or fail on one it
    #: passes; and each owner's "not applicable" on a budget the calculator fails, which takes the option out of the
    #: budget).
    notes: tuple[str, ...]
    next_evidence: tuple[str, ...]
    decision_valid_through: date | None
    lean: tuple[tuple[str, Decimal, Decimal], ...]
    #: The voting seats' pass, fail and not-applicable readings that do not count, as (seat, option, criterion, why):
    #: shown, never counted.
    set_aside: tuple[tuple[str, str, str, str], ...]
    board_sha256: str

    @property
    def outcome(self) -> tuple[str, str | None]:
        return self.status, self.recommended

    @property
    def eliminated_options(self) -> frozenset[str]:
        return frozenset(item.option for item in self.eliminated)


@dataclass(frozen=True)
class _Basis:
    """Values computed once for the rules: the quote lines, the Frame's budget criterion, each option's expired sources,
    the cost checks, the matrix, the eliminations, the voting seats' rankings and set_aside (deliberation/board.py)."""

    lines: tuple[QuoteLine, ...]
    budget: str | None
    lapsed: Mapping[str, frozenset[str]]
    costs: Mapping[str, CostCheck]
    matrix: Mapping[tuple[str, str], Aggregate]
    eliminations: tuple[Elimination, ...]
    rankings: Mapping[str, tuple[str, ...]]
    set_aside: tuple[tuple[str, str, str, str], ...]

    @property
    def eliminated(self) -> frozenset[str]:
        return frozenset(item.option for item in self.eliminations)


def _basis(frame: Frame, board: Board, valuation_date: date) -> _Basis:
    lines = tuple(frame_quote_lines(frame))
    budget = frame.budget.id if frame.budget is not None else None
    lapsed = {option: expired_sources([line for line in lines if line.option_id == option], valuation_date) for option in frame.option_ids}
    costs = cost_checks(frame, valuation_date)
    keys = [(option, criterion) for option in frame.option_ids for criterion in frame.criterion_ids]
    matrix = aggregate(board, keys, settled=settled_by_calculator(frame, costs), lapsed=lapsed, budget=budget)
    rankings = {seat.letter: seat.position.ranking for seat in board.voters}
    return _Basis(lines, budget, lapsed, costs, matrix, eliminations(frame, board, matrix, costs), rankings,
                  set_aside(board, lapsed, budget=budget))


def _name(frame: Frame, alternative: str) -> str:
    return "defer until more is known" if alternative == DEFER else excerpt(frame.option(alternative).label)


def _criterion(frame: Frame, criterion: str) -> str:
    return f"“{excerpt(frame.criterion(criterion).label)}”"


def _outcome_text(frame: Frame, status: str, recommended: str | None) -> str:
    return f"{status} for {_name(frame, recommended)}" if recommended is not None else status


def _budget_text(frame: Frame, option: str, cost: CostCheck | None) -> tuple[str, str]:
    """What keeps an option's budget open while the calculator cannot settle it, and what would settle it."""
    if cost is None:
        return (f"{_name(frame, option)} has no quote lines, so the calculation cannot check {_criterion(frame, frame.budget.id)}.",
                "its quote lines, or the owner's attestation")
    if cost.status == "open":
        return cost.reason, "a current quote for the open lines"
    return cost.reason, "quote lines the calculator can total"


def _awaiting(basis: _Basis, cell: Aggregate) -> CostCheck | None:
    """The cost check of a budget cell whose owner's attestation is "pass" while the calculator has not settled it: the
    option is priced, and the calculator leaves its budget open or cannot total its quote. None for every other cell."""
    cost = basis.costs.get(cell.option) if cell.criterion == basis.budget else None
    if cost is None or cell.basis != "owner" or cell.value != "pass" or cost.status not in ("open", "unavailable"):
        return None
    return cost


def _awaiting_text(frame: Frame, option: str, cost: CostCheck) -> str:
    return (f"{_name(frame, option)}: the owner's attestation that it meets {_criterion(frame, frame.budget.id)} waits for the calculation "
            f"to settle it. {cost.reason}")


def _cell_crux_text(frame: Frame, cell: Aggregate, costs: Mapping[str, CostCheck],
                    awaiting: CostCheck | None = None) -> tuple[str, str, str]:
    """The kind, text and way to settle an open must-have cell or, given its cost check ``awaiting`` (_awaiting), a budget
    whose owner's "pass" waits for the calculation. For that budget the text is the gate's own sentence (_gate_text), and
    the way to settle it names only what the calculation needs, because the owner has already attested."""
    name, criterion = _name(frame, cell.option), _criterion(frame, cell.criterion)
    if awaiting is not None:
        return ("unknown", _awaiting_text(frame, cell.option, awaiting),
                "a current quote for the open lines" if awaiting.status == "open" else "quote lines the calculator can total")
    if cell.basis == "contested":
        return ("contested", f"{name}: whether it meets {criterion} is contested: {seats_phrase(cell.met_by)} read it as met and "
                f"{seats_phrase(cell.failed_by)} as failed, each on evidence that counts.", "an uninvolved verification of the cited passages")
    if cell.basis == "single":
        reading = "met" if cell.met_by else "failed"
        return ("single", f"{name}: only {seats_phrase(cell.met_by or cell.failed_by)}'s reading of {criterion} counts, as {reading}, and one "
                "reading alone never settles a cell or eliminates an option.", "an uninvolved verification of the cited passages")
    if frame.budget is not None and cell.criterion == frame.budget.id:
        return ("unknown", *_budget_text(frame, cell.option, costs.get(cell.option)))
    return ("unknown", f"{name}: no reading that counts settles whether it meets {criterion}.",
            "a document from its own party or a neutral source, or the owner's attestation")


def _change_text(frame: Frame, cell: Aggregate, thresholds: tuple[tuple[str, str, Decimal], ...], vote: Vote) -> str:
    above = "; or ".join(f"{line} is {amount(frame.currency, value)} or more" for _, line, value in thresholds)
    when = f" (as it does once {above})" if above else ""
    return (f"If {_name(frame, cell.option)} fails {_criterion(frame, cell.criterion)}{when}, the status becomes "
            f"{_outcome_text(frame, vote.status, vote.recommended)}.")


def _cell_cruxes(frame: Frame, basis: _Basis, vote: Vote) -> list[tuple[Crux, Change]]:
    """Rule 8 over the must-have cells of the options still in the running that are open, or that are a budget awaiting
    the calculation (_awaiting): each failure that changes the outcome."""
    found = []
    for option in frame.option_ids:
        if option in basis.eliminated:
            continue
        for criterion in frame.must_haves:
            cell = basis.matrix[(option, criterion)]
            awaiting = _awaiting(basis, cell)
            after = count_votes(frame, basis.rankings, basis.eliminated | {option}) if cell.open or awaiting is not None else vote
            if (after.status, after.recommended) == (vote.status, vote.recommended):
                continue
            cost = basis.costs.get(option) if criterion == basis.budget else None
            kind, text, settle = _cell_crux_text(frame, cell, basis.costs, awaiting)
            thresholds = cost.thresholds if cost is not None else ()
            crux = Crux("", kind, option, criterion, after.recommended != vote.recommended, text, settle)
            found.append((crux, Change("", option, criterion, "fail", after.status, after.recommended, thresholds,
                                       _change_text(frame, cell, thresholds, after))))
    return found


def _overturns(frame: Frame, board: Board) -> list[Crux]:
    """An owner attestation that overturns a reading a voting seat cited as decisive (redesign note section 4, 2)."""
    found = []
    readings = {(cell.seat, cell.option, cell.criterion): cell.verdict for cell in board.cells if cell.verdict != "unknown"}
    for item in sorted(board.attestations, key=lambda attestation: (frame.option_ids.index(attestation.option),
                                                                   frame.criterion_ids.index(attestation.criterion))):
        seats = [seat.letter for seat in board.voters if (item.option, item.criterion) in seat.position.decisive
                 and (seat.letter, item.option, item.criterion) in readings
                 and satisfied(readings[(seat.letter, item.option, item.criterion)]) != satisfied(item.verdict)]
        if seats:
            found.append(Crux("", "owner_overturn", item.option, item.criterion, True,
                              f"The owner's attestation on {_name(frame, item.option)}, {_criterion(frame, item.criterion)}, overturns "
                              f"the reading {seats_phrase(seats)} cited as decisive for {'its' if len(seats) == 1 else 'their'} ranking.",
                              "reconvene the advisers with the owner's attestation"))
    return found


def _criteria_crux(frame: Frame, scores: tuple[tuple[str, Fraction], ...], vote: Vote) -> list[Crux]:
    """Rule 5: the owner's ranked criteria point elsewhere than the advisers' overall judgment."""
    leaders = criteria_leaders(scores)
    if vote.recommended is None or not frame.criteria or vote.recommended in leaders:
        return []
    pointed = " and ".join(_name(frame, option) for option in leaders)
    return [Crux("", "criteria", None, None, True, f"Your ranked criteria point to {pointed}; the advisers' overall judgment points to "
                 f"{_name(frame, vote.recommended)}.", "the owner's judgment between the ranked criteria and the advisers' overall view")]


def _cruxes(frame: Frame, board: Board, basis: _Basis, vote: Vote,
            scores: tuple[tuple[str, Fraction], ...]) -> tuple[tuple[Crux, ...], tuple[Change, ...]]:
    """Every crux, numbered X1, X2 and so on in Frame order (cells, then overturns, then the criteria cross-check), and
    the changes that rule 8 found for the cells."""
    cells = _cell_cruxes(frame, basis, vote)
    found = [crux for crux, _ in cells] + _overturns(frame, board) + _criteria_crux(frame, scores, vote)
    cruxes = tuple(replace(crux, id=f"X{index}") for index, crux in enumerate(found, start=1))
    return cruxes, tuple(replace(change, crux=cruxes[index].id) for index, (_, change) in enumerate(cells))


#: The kinds of a cell crux (rule 8): an open cell, or a must-have budget whose owner's "pass" waits for the calculation.
CELL_KINDS = ("contested", "single", "unknown")


def _attested(board: Board) -> frozenset[tuple[str, str]]:
    """The cells of the owner's verdicts, each an option and a criterion."""
    return frozenset((item.option, item.criterion) for item in board.attestations)


def _open_unknowns(frame: Frame, board: Board, unknowns: Iterable) -> list:
    """``unknowns`` without those the owner has answered (decision/readiness.py ``answered``)."""
    attested = _attested(board)
    return [item for item in unknowns if not answered(attested, frame, item.option, item.criterion)]


def _first_question(frame: Frame, board: Board, cruxes: tuple[Crux, ...]) -> str | None:
    """The question a needs_evidence status leads with: the first decisive Frame unknown, else the seats' first known
    unknown by ID, each that the owner has not answered (``_open_unknowns``), else the first cell crux."""
    owner = [item.text for item in _open_unknowns(frame, board, frame.unknowns) if item.decisive]
    seats = [item.text for item in sorted(_open_unknowns(frame, board, board.unknowns), key=lambda item: item.id)]
    cells = [crux.text for crux in cruxes if crux.kind in CELL_KINDS]
    return next(iter([*owner, *seats, *cells]), None)


def _lead(frame: Frame, vote: Vote, cruxes: tuple[Crux, ...], points: tuple[tuple[str, int], ...], board: Board) -> list[str]:
    """Why no option is recommended, for each status that recommends none."""
    if vote.status == "insufficient_openings":
        shown = "".join(f" The one vote, seat {seat}'s, is for {_name(frame, top)}; it is shown, not counted." for seat, top in vote.tops)
        return ["Fewer than two advisers have a vote (an assigned advocate never votes, and a seat without a valid final position "
                f"cannot), so no choice is made.{shown}"]
    if vote.status == "no_feasible_option":
        return ["Every option fails a must-have (rule 1); see the eliminations."]
    if vote.status == "needs_evidence":
        question = _first_question(frame, board, cruxes)
        return ["More advisers would defer than choose any one option." + (f" The question to settle first: {question}" if question else "")]
    if vote.status == "split":
        crux = next((crux.text for crux in cruxes if crux.kind in CELL_KINDS), None)
        cases = " and ".join(_name(frame, alternative) for alternative in strongest(points))
        return [f"The advisers are split: no option has a majority of the votes. The two strongest cases by Borda count are {cases}."
                + (f" The first crux: {crux}" if crux else "")]
    return []


def _gate_text(frame: Frame, basis: _Basis, cell: Aggregate) -> str | None:
    """Why one must-have of the chosen option keeps the choice from being ready, or None when the owner settled it."""
    if cell.basis == "owner":
        cost = _awaiting(basis, cell)
        return None if cost is None else _awaiting_text(frame, cell.option, cost)
    if cell.open:
        return _cell_crux_text(frame, cell, basis.costs)[1]
    settled = {"calculation": "the calculation", "verification": "an uninvolved verification"}.get(cell.basis, "the advisers' agreement")
    return (f"{_name(frame, cell.option)}: {_criterion(frame, cell.criterion)} needs the owner's attestation; {settled} alone is not "
            "the owner's acceptance.")


def _gate(frame: Frame, basis: _Basis, chosen: str, cruxes: tuple[Crux, ...]) -> list[str]:
    """Rule 6's owner-attestation gate on the chosen option's must-haves: each needs the owner's attestation, and the
    owner's "pass" on a priced option's budget also waits for the calculation to settle the budget as passed (_awaiting).
    The owner's "not applicable" takes the option out of the budget, so it settles the budget. A contested or
    single-reading must-have is already a blocking crux."""
    covered = {(crux.option, crux.criterion) for crux in cruxes if crux.kind in ("contested", "single")}
    found = (_gate_text(frame, basis, basis.matrix[(chosen, criterion)]) for criterion in frame.must_haves if (chosen, criterion) not in covered)
    return [text for text in found if text is not None]


def _known_unknowns(frame: Frame, board: Board, chosen: str) -> list[str]:
    """The decisive Frame unknowns and the seats' known unknowns on the chosen option or on no option, but for one about a
    criterion on which the owner has attested the chosen option, even while it is still asked for another option
    (``_open_unknowns``): each is a condition, never a further round. A seat's known unknown counts whichever seat raised it, an
    assigned advocate or a seat without a final position included: it is information, never a vote (deliberation/board.py)."""
    attested = _attested(board)

    def bears(item) -> bool:
        return item.option in (None, chosen) and (chosen, item.criterion) not in attested

    owner = [f"Unknown {item.id}: {item.text}" for item in frame.unknowns if item.decisive and bears(item)]
    seats = [f"Known unknown ({seats_phrase([item.raised_by])}): {item.text}" for item in sorted(board.unknowns, key=lambda item: item.id) if bears(item)]
    return [*owner, *seats]


def _scope_notes(frame: Frame, basis: _Basis) -> list[str]:
    """For each criterion whose matrix value is "not applicable" for some, but not all, of the options still in the
    running: a note that it does not apply to them, where it counts as met."""
    notes = []
    feasible = [option for option in frame.option_ids if option not in basis.eliminated]
    for criterion in frame.criterion_ids:
        exempt = [option for option in feasible if basis.matrix[(option, criterion)].value == "not_applicable"]
        if exempt and len(exempt) < len(feasible):
            notes.append(f"Scope: {_criterion(frame, criterion)} does not apply to {' and '.join(_name(frame, option) for option in exempt)}, "
                         "where it counts as met.")
    return notes


def _cost_notes(frame: Frame, board: Board, basis: _Basis) -> list[str]:
    """In Frame order: the calculator's refusals, then the owner's verdicts on a budget that the calculator contradicts (a
    pass it fails, a fail it passes) and the owner's "not applicable" on a budget it fails."""
    notes = [basis.costs[option].reason for option in frame.option_ids if option in basis.costs and basis.costs[option].status == "unavailable"]
    attested = {item.option: item.verdict for item in board.attestations if item.criterion == basis.budget}
    for option in frame.option_ids:
        check = basis.costs.get(option)
        if option not in attested or check is None or check.status not in ("pass", "fail"):
            continue
        if attested[option] == "not_applicable" and check.status == "fail" and frame.budget.must_have:
            notes.append(f"The owner attests that {_criterion(frame, basis.budget)} does not apply to {_name(frame, option)}, so its calculation "
                         f"does not eliminate it: {check.reason}")
        elif satisfied(attested[option]) != (check.status == "pass"):
            notes.append(f"The owner's attestation on {_name(frame, option)}'s budget differs from its calculation: {check.reason}")
    return notes


def _holds_when_renewed(board: Board, basis: _Basis, item: Elimination) -> bool:
    """Whether a 1c elimination's cell is still a counted failure with every expired source counted as current. It is
    one now as well, and with more sources current both sides only gain readings, so the cell then stays a counted
    failure whichever of the expired quotes are renewed: a verification that upholds the failure keeps its counted
    support, and with no counted met reading even with every source current none can come back."""
    key = (item.option, item.criterion)
    cell = aggregate(board, [key], budget=basis.budget)[key]
    return cell.value == "fail" and cell.basis in ("agreement", "verification")


def _survives(board: Board, basis: _Basis, item: Elimination) -> tuple[str, ...]:
    """The kinds of lapse (expired, stale) that one rule-1 elimination survives (see the module's docstring)."""
    if item.rule == "1a":
        return ("expired",)
    if item.criterion == basis.budget:
        return ()
    return ("expired", "stale") if item.rule == "1b" or _holds_when_renewed(board, basis, item) else ("stale",)


def _survivals(board: Board, basis: _Basis) -> dict[str, tuple[frozenset[str], ...]]:
    """For each option rule 1 eliminated, the kinds of lapse each of its eliminations survives. decision/readiness.py notes
    its lapses only when one elimination survives all of them: two eliminations that each survive one kind can both be
    undone by renewing both."""
    found = {}
    for item in basis.eliminations:
        found.setdefault(item.option, []).append(frozenset(_survives(board, basis, item)))
    return {option: tuple(kinds) for option, kinds in found.items()}


def _could_lead(frame: Frame, basis: _Basis, chosen: str | None, option: str) -> bool:
    """Whether the option is a rival in the running whose budget's cell in the matrix is open and, settled as met, would
    leave the owner's ranked criteria not pointing to the chosen option (rule 5)."""
    if chosen is None or basis.budget is None or option == chosen or option in basis.eliminated:
        return False
    cell = basis.matrix[(option, basis.budget)]
    if not cell.open:
        return False
    matrix = {**basis.matrix, (option, basis.budget): replace(cell, value="pass")}
    return chosen not in criteria_leaders(criteria_scores(frame, matrix, basis.eliminated))


def _revisable(frame: Frame, basis: _Basis, chosen: str | None) -> frozenset[str]:
    """The options with a reading that would count but for citing one of their own expired quotes, and the rivals in the
    running whose budget's cell in the matrix is open and, settled as met, would leave the owner's ranked criteria not
    pointing to the chosen option (_could_lead). decision/readiness.py reads it only for a rival still in the running,
    whose expired quote it then counts as a condition."""
    rested = {option for _, option, _, why in basis.set_aside if why == EXPIRED_SET_ASIDE}
    return frozenset(rested | {option for option in frame.option_ids if _could_lead(frame, basis, chosen, option)})


def _freshness(frame: Frame, board: Board, basis: _Basis, chosen: str | None, valuation_date: date, recorded_on: date):
    """The freshness rules applied to this decision (decision/readiness.py council_freshness)."""
    check = basis.costs.get(chosen) if chosen is not None else None
    return council_freshness(valuation_date=valuation_date, recorded_on=recorded_on, deadline=frame.deadline, lines=basis.lines,
                             attested_through=[item.valid_until for item in board.attestations if item.valid_until is not None],
                             chosen=chosen, labels={option.id: option.label for option in frame.options}, eliminated=_survivals(board, basis),
                             revisable=_revisable(frame, basis, chosen), chosen_high=check.high if check is not None else None,
                             lowest={option: item.lower for option, item in basis.costs.items()}, currency=frame.currency or "")


def _readiness(frame: Frame, board: Board, basis: _Basis, vote: Vote, cruxes: tuple[Crux, ...], points: tuple[tuple[str, int], ...],
               valuation_date: date, recorded_on: date) -> tuple[str, tuple[str, ...], tuple[str, ...], date | None, tuple[str, ...]]:
    """Rule 6: the readiness value, its reasons (the freshness notes last), the conditions among them,
    decision_valid_through and the scope and cost notes."""
    chosen = vote.recommended
    freshness = _freshness(frame, board, basis, chosen, valuation_date, recorded_on)
    conditions = list(freshness.conditions)
    if chosen is not None:
        blocking = [crux.text for crux in cruxes if crux.kind in ("owner_overturn", "criteria")
                    or crux.option == chosen and crux.kind in ("contested", "single")]
        conditions += [*blocking, *_known_unknowns(frame, board, chosen), *_gate(frame, basis, chosen, cruxes)]
    readiness, reasons = council_readiness(chosen=chosen, no_feasible=vote.status == "no_feasible_option",
                                           lead=_lead(frame, vote, cruxes, points, board), conditions=conditions, notes=freshness.notes)
    return readiness, reasons, tuple(conditions), freshness.valid_through, (*_scope_notes(frame, basis), *_cost_notes(frame, board, basis))


def _next_evidence(frame: Frame, board: Board, cruxes: tuple[Crux, ...]) -> tuple[str, ...]:
    """The next evidence: for each cell crux what would settle it, then every Frame unknown and every seat's known unknown
    that the owner has not answered (``_open_unknowns``)."""
    cells = [f"{sentence(crux.settle)}: {crux.text}" for crux in cruxes if crux.kind in CELL_KINDS]
    seats = sorted(_open_unknowns(frame, board, board.unknowns), key=lambda item: item.id)
    return (*cells, *(item.text for item in _open_unknowns(frame, board, frame.unknowns)), *(item.text for item in seats))


def _minority(board: Board, vote: Vote) -> tuple[Dissent, ...]:
    """A majority's minority report: each voting seat whose top is not the pick, in its own words."""
    if vote.status != "majority":
        return ()
    seats = {seat.letter: seat for seat in board.seats}
    return tuple(Dissent(letter, seats[letter].lens, top, seats[letter].position.statement) for letter, top in vote.tops if top != vote.recommended)


def _decision(frame: Frame, board: Board, basis: _Basis, vote: Vote, scores: tuple[tuple[str, Fraction], ...], cruxes: tuple[Crux, ...],
              changes: tuple[Change, ...], points: tuple[tuple[str, int], ...], readiness: tuple) -> Decision:
    agreed = dict(vote.tally).get(vote.recommended, 0)
    state, reasons, conditions, valid_through, notes = readiness
    return Decision(
        RULE_VERSION, vote.status, vote.recommended, f"{agreed}-{len(vote.tops) - agreed}" if vote.recommended is not None else None,
        vote.tops, vote.tally, points, strongest(points) if vote.status == "split" else (), _minority(board, vote),
        tuple(sorted(seat.letter for seat in board.seats if not seat.votes)), basis.eliminations,
        tuple(basis.matrix[(option, criterion)] for option in frame.option_ids for criterion in frame.criterion_ids),
        tuple(basis.costs[option] for option in frame.option_ids if option in basis.costs), roc_weights(frame), scores, cruxes, changes,
        tuple((crux.option, crux.criterion) for crux in cruxes if crux.kind in ("contested", "single")), state, reasons, conditions, notes,
        _next_evidence(frame, board, cruxes), valid_through, lean_ranges(board, frame.alternatives), basis.set_aside, board_sha256(board))


def decide(frame: Frame, board: Board, *, valuation_date: date, recorded_on: date | None = None) -> Decision:
    """board-decision-v2 on a Frame and its final Board, as of ``valuation_date``. ``recorded_on`` is the day the meeting
    started, from which an undated quote's freshness window runs; it is the valuation date when not given. Raises
    InvalidBoard when ``frame`` is not a Frame, ``board`` is not a Board, a date is not a calendar date, or the Board does
    not fit the Frame. Everything after the date check reads only the canonical Board (deliberation/board.py canonical)."""
    if not isinstance(frame, Frame) or not isinstance(board, Board):
        raise InvalidBoard("decide() takes a Frame and a Board")
    if type(valuation_date) is not date or recorded_on is not None and type(recorded_on) is not date:
        raise InvalidBoard("decide() takes calendar dates")
    board = canonical(board)
    check_board(frame, board)
    basis = _basis(frame, board, valuation_date)
    vote = count_votes(frame, basis.rankings, basis.eliminated)
    scores = criteria_scores(frame, basis.matrix, basis.eliminated)
    cruxes, changes = _cruxes(frame, board, basis, vote, scores)
    points = borda(frame, basis.rankings, basis.eliminated)
    readiness = _readiness(frame, board, basis, vote, cruxes, points, valuation_date, recorded_on or valuation_date)
    return _decision(frame, board, basis, vote, scores, cruxes, changes, points, readiness)
