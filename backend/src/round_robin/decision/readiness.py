"""Readiness, the separate axis of board-decision-v2 (rule 6, IMPROVEMENT_PLAN 2.8), over the readiness core it takes over.

The legacy readiness core of reports/readiness.py (prior-audit-recheck-a-1 and -7; docs/adr/0018) is re-exported here
unchanged: the same objects, so ``derive_readiness`` and the freshness rules behave exactly as they do for legacy
reports. Those rules are: an applicable quote line holds through its valid-through date or, without one, through the
30-day window (``QUOTE_FRESHNESS_DAYS``) from its quote date or, undated, from the day its run started
(``line_valid_through``); a line expires from the day after its valid-through date (``expired``); a deadline holds through
its own day (``deadline_passed``); and a reading that cites a source whose quote expired cannot stand (``current_sources``).

The Council applies them with its own relevance (``council_freshness``); where line_valid_through raises OverflowError
because a freshness window would run past the calendar's last day, the Council ends that window on that day
(``_last_current_day``). It judges each option's lapsed lines from two
facts that deliberation/decide.py works out: ``eliminated``, which maps each option rule 1 eliminated to the kinds of lapse
(``expired``, ``stale``) each of its eliminations survives, and ``revisable``, the options decide.py ``_revisable`` names:
those with a reading that would count but for citing one of their own expired quotes, and the rivals in the running whose
budget's cell in the matrix is open and, settled as met, would leave rule 5 not pointing to the chosen option. The Council
binds an expired quote to its own option, so renewing it changes only that option's cells and prices
(deliberation/board.py). The rules:

- A lapse on the chosen option, a passed deadline and a lapsed owner attestation keep the choice from being ready.
- The lapses of an option rule 1 eliminated are notes when one of its eliminations survives every kind of lapse the
  option has: renewing all of them leaves it eliminated. Otherwise each keeps the choice from being ready, because a
  current quote may undo the elimination: a reading that contests it may count again, a current price may lower the
  lowest possible total it rests on or change the owner's verdict on its budget, or the renewal of both kinds may undo
  two eliminations at once.
- An expired quote on a rival still in the running keeps the choice from being ready unless the rival cannot undercut
  the choice (its lowest possible total and the chosen option's total, or highest possible total, are both known, and
  the first is not below the second) and is not revisable.
- A quote of a rival still in the running that is past its freshness window still counts at its price, so it keeps the
  choice from being ready.
- ``council_freshness`` never changes the vote. A lapse that keeps a choice from being ready makes readiness
  conditional, with a reason that names the quote and its date, the deadline and its date, or the day an owner
  attestation was valid through; any other lapse is a note.
- ``decision_valid_through`` is the earliest date the decision rests on: the deadline, every owner attestation's
  valid-through date and every applicable quote line's last current day, except the noted lapses. So it is before the
  valuation date exactly when a lapse is a condition.

``council_readiness`` maps the decision's choice, the conditions decide() gathers and the freshness notes to a readiness
value and its reasons. ``answered`` says when the owner's attestations have answered an unknown. This module imports the
domain layer and the core it re-exports, and never the deliberation layer (backend/tests/council/test_layering.py).
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from round_robin.domain.frame import Frame
from round_robin.reports.readiness import (QUOTE_FRESHNESS_DAYS, CurrentSources, Freshness, QuoteLine, applicable, assess_freshness,
                                           attested_dates, current_sources, deadline_passed, derive_readiness, expired, expired_sources,
                                           freshness_policy, lapsed_conditions, line_valid_through, quote_lines)

__all__ = ["QUOTE_FRESHNESS_DAYS", "READY_REASON", "CurrentSources", "Freshness", "QuoteLine", "applicable", "assess_freshness", "attested_dates",
           "current_sources", "deadline_passed", "derive_readiness", "expired", "expired_sources", "freshness_policy", "lapsed_conditions",
           "line_valid_through", "quote_lines"]

READY_REASON = ("Every must-have of the chosen option is settled by the owner's attestation, and a priced must-have budget also by the "
                "calculation unless the owner attests that it does not apply; no decisive crux remains; no known unknown bears on the "
                "choice; and every dated input the decision rests on is current. This states the scope of the evidence and "
                "attestations; it does not certify real-world truth.")


def frame_quote_lines(frame: Frame) -> list[QuoteLine]:
    """A Frame's quote lines as the core's QuoteLine values, in option and line order."""
    return [QuoteLine(option.id, option.label, line.label, line.source_ref, line.status, line.quote_valid_until, line.quote_date)
            for option in frame.options for line in option.cost_lines]


def _last_current_day(line: QuoteLine, recorded_on: date) -> date:
    """line_valid_through, or date.max when the line's freshness window would end after the calendar's last day."""
    try:
        return line_valid_through(line, recorded_on=recorded_on)
    except OverflowError:
        return date.max


def _excerpt(text: str, limit: int = 80) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _labels(lines: Sequence[QuoteLine]) -> str:
    shown = [_excerpt(line.label, 60) for line in lines[:3]]
    more = len(lines) - len(shown)
    if more:
        return ", ".join(shown) + f" and {more} more line{'' if more == 1 else 's'}"
    return shown[0] if len(shown) == 1 else ", ".join(shown[:-1]) + " and " + shown[-1]


@dataclass(frozen=True)
class _Choice:
    """The decision the freshness rules judge each lapse against."""

    chosen: str | None
    labels: Mapping[str, str]
    eliminated: Mapping[str, Collection[Collection[str]]]
    revisable: Collection[str]
    high: Decimal | None
    lowest: Mapping[str, Decimal | None]
    currency: str

    def name(self, option: str) -> str:
        return _excerpt(self.labels.get(option, option))

    def stays_eliminated(self, option: str, kinds: Collection[str]) -> bool:
        """Whether one of the option's rule-1 eliminations survives every kind of lapse in ``kinds``."""
        return any(set(kinds) <= set(survives) for survives in self.eliminated.get(option, ()))

    def money(self, value: Decimal) -> str:
        return f"{self.currency} {value:f}".strip()


def _expiry(option: str, lines: Sequence[QuoteLine], valuation_date: date, choice: _Choice, held: bool) -> tuple[bool, str]:
    """Whether an option's expired quote keeps the choice from being ready, and the reason that names it. ``held``: one of
    the option's eliminations survives every kind of lapse it has."""
    name = choice.name(option)
    text = (f"{name}: the quote for {_labels(lines)} expired on {min(line.valid_until for line in lines)}, before this valuation date, "
            f"{valuation_date}, so those amounts count as unknown")
    if held:
        return False, text + f"; this cannot change the decision, because {name} is eliminated by a must-have it fails."
    if choice.chosen is None:
        return True, text + "."
    chosen = choice.name(choice.chosen)
    waits = f"so the vote for {chosen} stands but is not ready to choose until a current quote is entered."
    if option == choice.chosen:
        return True, text + f"; the vote for {chosen} stands, but it is not ready to choose until a current quote is entered."
    if option in choice.eliminated:
        return True, text + f"; a current quote could undo {name}'s elimination, {waits}"
    low = choice.lowest.get(option)
    if low is None or choice.high is None or low < choice.high:
        detail = ("its lowest possible total is unknown" if low is None else f"{chosen}'s own total has no upper limit" if choice.high is None
                  else f"its lowest possible total, {choice.money(low)}, is below {chosen}'s {choice.money(choice.high)}")
        return True, text + f"; a current quote could still make it cheaper than {chosen} ({detail}), {waits}"
    if option in choice.revisable:
        return True, text + f"; a current quote could change how {name} meets the criteria, {waits}"
    return False, (text + f"; even its lowest possible total, {choice.money(low)}, is not below {chosen}'s {choice.money(choice.high)}, "
                   f"so a current quote cannot undercut {chosen}.")


def _stale(option: str, lapsed: Sequence[tuple[QuoteLine, date]], valuation_date: date, recorded_on: date, choice: _Choice,
           held: bool) -> tuple[bool, str]:
    """Whether an option's quote past its freshness window keeps the choice from being ready, and the reason."""
    first, end = min(lapsed, key=lambda item: item[1])
    basis = (f"it is dated {first.quote_date}" if first.quote_date is not None
             else f"it has no quote date, so its window started on {recorded_on}, when this run started")
    text = (f"{choice.name(option)}: the quote for {_labels([line for line, _ in lapsed])} is past its {QUOTE_FRESHNESS_DAYS}-day freshness "
            f"window, which ended on {end}, before this valuation date, {valuation_date}: {basis}.")
    if option != choice.chosen and held:
        return False, text + f" This cannot change the decision, because {choice.name(option)} fails a must-have on other grounds than its cost."
    return True, text + " Confirm its prices are still current, or enter a dated quote."


@dataclass(frozen=True)
class CouncilFreshness:
    #: decision_valid_through: the last day every dated input the decision rests on holds (see the module's docstring).
    valid_through: date | None
    #: The lapses that keep a choice from being ready: the passed deadline, then expired quotes, then quotes past their
    #: freshness window, then lapsed attestations.
    conditions: tuple[str, ...] = ()
    #: The other lapses: those the rules above note instead (see the module's docstring).
    notes: tuple[str, ...] = ()


def _lapses(option: str, lapsed: Sequence[tuple[QuoteLine, date]], valuation_date: date, recorded_on: date,
            choice: _Choice) -> list[tuple[str, bool, str, list[date]]]:
    """Each kind of lapse on one option, as (kind, whether it keeps the choice from being ready, reason, its dates)."""
    found = []
    expired_lines = [(line, end) for line, end in lapsed if line.valid_until is not None]
    stale_lines = [(line, end) for line, end in lapsed if line.valid_until is None]
    held = choice.stays_eliminated(option, {kind for kind, lines in (("expired", expired_lines), ("stale", stale_lines)) if lines})
    if expired_lines:
        holds, text = _expiry(option, [line for line, _ in expired_lines], valuation_date, choice, held)
        found.append(("expired", holds, text, [end for _, end in expired_lines]))
    if stale_lines:
        holds, text = _stale(option, stale_lines, valuation_date, recorded_on, choice, held)
        found.append(("stale", holds, text, [end for _, end in stale_lines]))
    return found


def _judged(current: Sequence[QuoteLine], ends: Sequence[date], valuation_date: date, recorded_on: date,
            choice: _Choice) -> tuple[dict[str, list[str]], list[date]]:
    """Each option's lapses judged: their reasons by group (expired, stale, notes), and the dates of the lapses that bear on
    the decision."""
    found, dates = {"expired": [], "stale": [], "notes": []}, []
    for option in dict.fromkeys(line.option_id for line in current):
        lapsed = [(line, end) for line, end in zip(current, ends) if line.option_id == option and end < valuation_date]
        for kind, holds, text, lapsed_dates in _lapses(option, lapsed, valuation_date, recorded_on, choice):
            found[kind if holds else "notes"].append(text)
            dates.extend(lapsed_dates if holds else [])
    return found, dates


def council_freshness(*, valuation_date: date, recorded_on: date, deadline: date | None, lines: Iterable[QuoteLine],
                      attested_through: Iterable[date], chosen: str | None, labels: Mapping[str, str],
                      eliminated: Mapping[str, Collection[Collection[str]]], revisable: Collection[str], chosen_high: Decimal | None,
                      lowest: Mapping[str, Decimal | None], currency: str) -> CouncilFreshness:
    """The freshness rules as the Council applies them. ``eliminated`` maps each option rule 1 eliminated to the kinds of
    lapse each of its eliminations survives (it never names the chosen option); ``revisable`` holds the options
    deliberation/decide.py ``_revisable`` names, read only for a rival still in the running; ``chosen_high`` is the chosen
    option's total or highest possible total and ``lowest`` each option's lowest possible total (None stands for no
    limit)."""
    current = [line for line in lines if line.applicable]
    ends = [_last_current_day(line, recorded_on) for line in current]
    choice = _Choice(chosen, labels, eliminated, frozenset(revisable), chosen_high, lowest, currency)
    found, lapsed_dates = _judged(current, ends, valuation_date, recorded_on, choice)
    attested_through = sorted(set(attested_through))
    lapsed_attestations = [f"An owner attestation was valid through {day}, before this valuation date, {valuation_date}."
                           for day in attested_through if day < valuation_date]
    passed = ([f"Deadline passed: the decision deadline, {deadline}, is before this valuation date, {valuation_date}. Confirm a new "
               "deadline, or that the choice can still be completed in time."] if deadline_passed(deadline, valuation_date) else [])
    dates = [*(end for end in ends if end >= valuation_date), *lapsed_dates, *attested_through, *([deadline] if deadline is not None else [])]
    return CouncilFreshness(decision_valid_through(dates), (*passed, *found["expired"], *found["stale"], *lapsed_attestations), tuple(found["notes"]))


def decision_valid_through(dates: Iterable[date]) -> date | None:
    """The earliest of the dates the decision rests on, or None when nothing bounds it."""
    return min(dates, default=None)


def answered(attested: Collection[tuple[str, str]], frame: Frame, option: str | None, criterion: str | None) -> bool:
    """Whether the owner has answered an unknown that names ``option`` and ``criterion``; ``attested`` holds the cells (option,
    criterion) of the owner's verdicts. The unknown is about the option it names or, when it names none, about every option
    of the Frame, one that is out included, and it is answered once each of them is attested on its criterion, with any
    verdict. One that names no criterion is about none, so no attestation answers it. deliberation/decide.py and
    decision/build.py both read the rule here, so that a decision and its record ask the same questions."""
    return all((item, criterion) in attested for item in (frame.option_ids if option is None else (option,)))


def council_readiness(*, chosen: str | None, no_feasible: bool, lead: Sequence[str], conditions: Sequence[str],
                      notes: Sequence[str]) -> tuple[str, tuple[str, ...]]:
    """Rule 6's value and reasons. A chosen option (a consensus or a majority) is ``ready_to_choose`` when no condition
    remains, and ``conditional`` with its conditions otherwise. Without one, readiness is ``no_feasible_option`` when
    ``no_feasible`` is true (decide() passes the status no_feasible_option) and ``insufficient_evidence`` otherwise;
    ``lead`` explains why, before the conditions. The freshness ``notes`` come last in every case, as in the legacy
    reasons (docs/adr/0018)."""
    if chosen is not None:
        return ("conditional", (*conditions, *notes)) if conditions else ("ready_to_choose", (READY_REASON, *notes))
    return ("no_feasible_option" if no_feasible else "insufficient_evidence"), (*lead, *conditions, *notes)
