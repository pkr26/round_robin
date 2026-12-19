"""Application readiness policy; this does not certify real-world correctness.

Two parts, both pure functions over plain values (no database, no saved run, no clock):

- ``derive_readiness``, the readiness reducer that every report is published with (orchestration/reporting.py
  build_report) and checked against at publication (schemas/runtime.py ``_decision_rules``);
- the freshness rules (prior-audit-recheck-a-1 and -7; docs/adr/0018): how long a decision that rests on dated and
  undated quote lines and on a deadline holds, when an expired quote withdraws the recommendation, which saved sources a
  verdict may still rest on, and how each lapse is worded and ordered among the reasons.

decision/readiness.py, the readiness axis of the Council's decision rule (rd-2-decide-rule; docs/adr/0024), re-exports
this core unchanged.
"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
import re

from round_robin.schemas.reports import EssentialDependency, OptionComparison, Readiness, ReviewCoverage

#: How many days a quote line without a valid-through date counts as current: from its quote date or, for an undated
#: line, from the day its run started (the run's creation day in the brief's timezone), the earliest day the quote is
#: known to exist. Typical supplier quotes are valid for 30 days.
QUOTE_FRESHNESS_DAYS = 30


def derive_readiness(*, selected_option_id: str | None, comparison: list[OptionComparison], dependencies: list[EssentialDependency],
                     coverage: ReviewCoverage, required_requirement_ids: set[str], withdrawal_reasons: Sequence[str] = (),
                     freshness_reasons: Sequence[str] = (), freshness_notes: Sequence[str] = ()) -> tuple[Readiness | None, list[str]]:
    """The report's readiness and its reasons.

    The three groups of a Freshness (assess_freshness) each keep a choice from being ready_to_choose, and each has its
    place among the reasons:

    - ``withdrawal_reasons`` name the expired quotes that withdrew the recommendation. They lead, so a withdrawn
      recommendation names the quote that withdrew it; the sentence for an undefendable result follows them.
    - Otherwise the sentence for an unavailable, infeasible or undefendable result leads.
    - ``freshness_reasons`` (the Freshness's conditions) are the lapses that bear on the decision. They come next, before
      the other conditions of a choice.
    - ``freshness_notes`` name expired quotes that cannot change the result. They come last, so a note is the largest
      uncertainty only of a report that has no other reason.
    """
    withdrawn, lapses, notes = list(withdrawal_reasons), list(freshness_reasons), list(freshness_notes)
    if not coverage.synthesis_valid:
        return None, ["No valid synthesis exists; recommendation and readiness are unavailable.", *withdrawn, *lapses, *notes]
    if comparison and all(any(result.result == "fail" and result.basis_refs and not result.disputed and result.requirement_id in required_requirement_ids for result in option.constraint_results) for option in comparison):
        return "no_feasible_option", ["Every considered option fails a hard requirement within its stated evidence or supplied-input scope; this is not independent supplier certification.",
                                      *withdrawn, *lapses, *notes]
    selected = next((option for option in comparison if option.option_id == selected_option_id), None)
    if selected is None or any(result.result == "fail" for result in selected.constraint_results):
        return "insufficient_evidence", [*withdrawn, "No defensible preferred option with a feasibility basis has been established.", *lapses, *notes]
    reasons = [*withdrawn, *lapses]
    if coverage.unresolved_critical_defect:
        reasons.append("The audit retains an unresolved critical defect.")
    if not coverage.audit_succeeded or not coverage.auditor or not coverage.synthesizer or coverage.auditor == coverage.synthesizer:
        reasons.append("A successful auditor distinct from the synthesizer is required.")
    if len(set(coverage.proposal_providers)) < 2:
        reasons.append("Fewer than two distinct validated proposals are available.")
    assessed_requirements = {result.requirement_id for result in selected.constraint_results}
    if required_requirement_ids - assessed_requirements:
        reasons.append("Required hard-requirement assessments are missing.")
    for result in selected.constraint_results:
        if result.result == "unknown" or result.disputed:
            reasons.append(f"A selected-option hard requirement remains unknown: {result.reason}")
        elif result.requirement_id in required_requirement_ids and not result.basis_refs:
            reasons.append(f"A selected-option hard requirement lacks a supporting reference: {result.reason}")
    for dependency in dependencies:
        if dependency.status != "supported" or not dependency.accepted_scoped_support or not dependency.reference_ids:
            reasons.append(f"Essential dependency remains {dependency.status}: {dependency.description}")
    reasons += notes
    if reasons:
        return "conditional", reasons
    return "ready_to_choose", ["The selected option passes applicable requirements under the stated evidence or owner-attestation scope, with accepted dependencies and a distinct audit. This does not certify real-world truth."]


# --- Freshness (prior-audit-recheck-a-1 and -7; docs/adr/0018) -------------------------------------------------------


@dataclass(frozen=True)
class QuoteLine:
    """One quote line of an option, as plain values (schemas/briefs.py CostComponent)."""

    option_id: str
    option_label: str
    label: str
    source: str
    status: str = "included"
    valid_until: date | None = None
    quote_date: date | None = None

    @property
    def applicable(self) -> bool:
        """A not-applicable line is left out of every total (research/calculator.py), so its dates are never read."""
        return applicable(self.status)


def applicable(status: str) -> bool:
    return status != "not_applicable"


def _day(value) -> date | None:
    """A saved date: None, a date, or its ISO text."""
    return None if value is None else value if isinstance(value, date) else date.fromisoformat(value)


def quote_lines(brief: Mapping) -> list[QuoteLine]:
    """The quote lines of a brief in its saved JSON form, in option and line order."""
    return [QuoteLine(option["id"], option["label"], line["label"], line["source_ref"], line.get("status", "included"),
                      _day(line.get("quote_valid_until")), _day(line.get("quote_date")))
            for option in brief.get("options", []) for line in option.get("cost_components", [])]


def expired(line: QuoteLine, valuation_date: date) -> bool:
    """An applicable line whose quote was valid through a day before the valuation date. An included one's amount counts
    as unknown (research/calculator.py lifecycle_total), and its renewal is open (open_costs)."""
    return line.applicable and line.valid_until is not None and line.valid_until < valuation_date


def expired_sources(lines: Iterable[QuoteLine], valuation_date: date) -> frozenset[str]:
    """The sources that an expired line cites."""
    return frozenset(line.source for line in lines if expired(line, valuation_date))


@dataclass(frozen=True)
class CurrentSources:
    """A report's saved sources on its valuation date (current_sources)."""

    #: The saved sources that no expired quote line cites: a model's verdict may rest on them.
    current: frozenset[str]
    #: The sources that an expired applicable quote line cites (expired_sources), saved or not.
    lapsed: frozenset[str]

    def admits(self, refs: Iterable[str]) -> bool:
        """Whether a verdict citing ``refs`` still stands on the valuation date: none of them is a lapsed source. A mixed
        set of premises cannot establish a verdict once one of its quoted terms expires."""
        return self.lapsed.isdisjoint(refs)


def current_sources(sources: Iterable[str], lines: Iterable[QuoteLine], valuation_date: date) -> CurrentSources:
    """Split the saved ``sources`` by the quote lines that have expired by ``valuation_date``."""
    lapsed = expired_sources(lines, valuation_date)
    return CurrentSources(frozenset(sources) - lapsed, lapsed)


def attested_dates(receipts: Iterable[Mapping]) -> list[date]:
    """The valid-through dates of accepted owner attestations (their saved form), skipping those that state none."""
    return [_day(receipt["valid_until"]) for receipt in receipts if receipt.get("valid_until")]


def line_valid_through(line: QuoteLine, *, recorded_on: date) -> date:
    """The last day the line counts as current: its valid-through date; otherwise the last day of its freshness window,
    QUOTE_FRESHNESS_DAYS after its quote date or, for an undated line, after ``recorded_on``."""
    if line.valid_until is not None:
        return line.valid_until
    return (line.quote_date or recorded_on) + timedelta(days=QUOTE_FRESHNESS_DAYS)


def deadline_passed(deadline: date | None, valuation_date: date) -> bool:
    """A deadline holds through its own day, so it has passed only from the next day."""
    return deadline is not None and valuation_date > deadline


def freshness_policy(version: str | None) -> bool:
    """Whether a report published under ``version``, its algorithm_policy_version, follows these rules: from
    comparable_cost_choices_v5 its evidence_valid_through is the last day its readiness holds (assess_freshness). An
    earlier report's date is only its earliest quote or attestation expiry, and it is read as published (docs/adr/0012)."""
    match = re.fullmatch(r"comparable_cost_choices_v(\d+)", version or "")
    return match is not None and int(match.group(1)) >= 5


@dataclass(frozen=True)
class Freshness:
    """What a decision's dated inputs mean on its valuation date (assess_freshness).

    Each lapse gives one reason, which names its quote lines or the deadline and the date. The reasons fall in three
    groups, which derive_readiness places apart: the withdrawals lead, the conditions follow the outcome, and the notes
    come last. A reason speaks of "the recommendation of X" only while X still stands, or when the reason itself
    withdraws X.
    """

    #: The last day the decision holds: the earliest of every applicable quote line's last current day
    #: (line_valid_through), the accepted owner attestations' valid-through dates and the deadline; None when nothing
    #: bounds it. A report publishes it as ``evidence_valid_through``. Every lapse counts, whichever group its reason is in.
    valid_through: date | None
    #: One reason for each option whose expired quote withdrew the recommendation: the recommended option itself, or a
    #: rival that no supported failure excludes and that a current quote could still make cheaper than it.
    withdrawals: tuple[str, ...] = ()
    #: The lapses that bear on the decision, in this order: a passed deadline; each option's expired quote when no
    #: recommendation stands and no supported failure excludes the option; each option's quote lines past their freshness
    #: window; and each lapsed attestation date.
    conditions: tuple[str, ...] = ()
    #: The expired quotes that cannot change the result: on an option that a supported, undisputed failure already
    #: excludes, or on a rival whose lowest possible total is not below the recommended option's total.
    notes: tuple[str, ...] = ()

    @property
    def withdraw(self) -> bool:
        """Whether an expired quote withdrew the recommendation."""
        return bool(self.withdrawals)

    @property
    def reasons(self) -> tuple[str, ...]:
        """Every reason: the withdrawals, the conditions, then the notes. Empty exactly when ``valid_through`` is not
        before the valuation date."""
        return (*self.withdrawals, *self.conditions, *self.notes)


def _excerpt(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _lines(labels: Sequence[str]) -> str:
    shown = [_excerpt(label, 60) for label in labels[:3]]
    if len(labels) > 3:
        more = len(labels) - 3
        return ", ".join(shown) + f" and {more} more line{'' if more == 1 else 's'}"
    return shown[0] if len(shown) == 1 else ", ".join(shown[:-1]) + " and " + shown[-1]


def _money(currency: str, value: Decimal) -> str:
    return f"{currency} {value:f}".strip()


@dataclass(frozen=True)
class _Choice:
    """The recommendation that an expired quote may withdraw (assess_freshness): None when none stands."""

    option_id: str | None
    label: str
    excluded: frozenset[str]
    high: Decimal | None
    lowest: Mapping[str, Decimal | None]
    currency: str


def _expiry_kind(option_id: str, choice: _Choice) -> str:
    """Whether an option's expired quote withdraws the recommendation ("withdrawal"), bears on a decision that has no
    recommendation ("condition"), or cannot change the result ("note").

    A supported failure that excludes an option rests on current sources, and the renewal of an expired charge can only
    add to the option's lowest possible total, so an excluded option's expiry cannot change the result. Nor can a rival's
    whose lowest possible total is not below the recommended option's total or highest possible total.
    """
    if option_id == choice.option_id:
        return "withdrawal"
    if option_id in choice.excluded:
        return "note"
    if choice.option_id is None:
        return "condition"
    low, high = choice.lowest.get(option_id), choice.high
    return "note" if low is not None and high is not None and low >= high else "withdrawal"


def _expiry_reason(option_id: str, name: str, lines: Sequence[QuoteLine], valuation_date: date, choice: _Choice, kind: str,
                   standing: bool) -> str:
    """The reason that names an option's expired lines and their date. ``standing`` says whether the recommendation stands
    once every expiry is classified: otherwise only a withdrawal reason speaks of it."""
    text = (f"{name}: the quote for {_lines([line.label for line in lines])} expired on {min(line.valid_until for line in lines)}, "
            f"before this valuation date, {valuation_date}, so those amounts count as unknown")
    if kind != "withdrawal" and not standing:
        return text + "."
    if option_id == choice.option_id:
        return text + f"; the recommendation of {name} is withdrawn until a current quote is entered."
    if option_id in choice.excluded:
        return text + f"; this does not change the recommendation of {choice.label}, because {name} already fails a hard requirement."
    low, high = choice.lowest.get(option_id), choice.high
    if kind == "note":
        return (text + f"; even {name}'s lowest possible total, {_money(choice.currency, low)}, is not below {choice.label}'s "
                f"{_money(choice.currency, high)}, so a current quote cannot undercut the recommendation of {choice.label}.")
    detail = (" (its lowest possible total is unknown)" if low is None else f" ({choice.label}'s own total has no upper limit)" if high is None
              else f" (its lowest possible total, {_money(choice.currency, low)}, is below {choice.label}'s {_money(choice.currency, high)})")
    return (text + f"; a current quote could still make {name} cheaper than {choice.label}{detail}, so the recommendation of "
            f"{choice.label} is withdrawn until a current quote is entered.")


def _stale_reason(name: str, lapsed: Sequence[tuple[QuoteLine, date]], valuation_date: date, recorded_on: date) -> str:
    """The reason that names an option's quote lines past their freshness window, the day it ended and its start."""
    first, end = min(lapsed, key=lambda item: item[1])
    basis = (f"it is dated {first.quote_date}" if first.quote_date is not None
             else f"it has no quote date, so its window started on {recorded_on}, when this run started")
    return (f"{name}: the quote for {_lines([line.label for line, _ in lapsed])} is past its {QUOTE_FRESHNESS_DAYS}-day freshness "
            f"window, which ended on {end}, before this valuation date, {valuation_date}: {basis}. Confirm its prices are still "
            "current, or enter a dated quote.")


def assess_freshness(*, valuation_date: date, recorded_on: date | None = None, deadline: date | None = None, lines: Iterable[QuoteLine] = (),
                     attested_through: Iterable[date] = (), chosen: str | None = None, chosen_label: str | None = None,
                     excluded: Collection[str] = (), chosen_high: Decimal | None = None,
                     lowest: Mapping[str, Decimal | None] | None = None, currency: str = "") -> Freshness:
    """Apply the freshness rules to a decision on ``valuation_date``.

    - Every applicable quote line holds through line_valid_through: its valid-through date, or its freshness window
      from its quote date or, undated, from ``recorded_on``, the day its run started (the valuation date when it is not
      known). A not-applicable line is ignored. The decision holds through the earliest of those days, the accepted
      attestations' valid-through dates and the deadline, which holds through its own day.
    - Each lapse gives a reason that names its quote or deadline and the date, and keeps the decision from being ready.
    - ``chosen`` is the recommendation that stands after every other rule (build_report vetoes a pick that fails a hard
      requirement first); a pick in ``excluded`` (the options that a supported, undisputed result already fails) is
      treated as none. An expired quote (a valid-through date before the valuation date) withdraws it only when it
      touches ``chosen`` itself, or a rival outside ``excluded`` whose lowest possible total (``lowest``; None when it has
      no lower limit) is below ``chosen_high``, the recommended option's total or highest possible total (None when it
      has no upper limit). An expiry on an excluded option, or on a rival that cannot undercut the recommendation, is a
      note. With no recommendation standing, an expiry on an option outside ``excluded`` is a condition.
    - Wording: while the recommendation stands, a note says why it leaves the recommendation standing. Once any expiry
      withdraws it, or when none stands, every expiry reason but a withdrawal ends "so those amounts count as unknown."
    - A quote past its freshness window never withdraws the recommendation and is always a condition: its prices still
      count, a current price could still change a cost limit's result, and the owner is asked to confirm them.
    """
    recorded_on = valuation_date if recorded_on is None else recorded_on
    lines = [line for line in lines if line.applicable]
    ends = [line_valid_through(line, recorded_on=recorded_on) for line in lines]
    attested_through = list(attested_through)
    valid_through = min([*ends, *attested_through, *([deadline] if deadline is not None else [])], default=None)
    excluded = frozenset(excluded)
    # A pick that a supported result already fails is no recommendation that an expiry could withdraw or leave standing.
    standing_choice = None if chosen in excluded else chosen
    choice = _Choice(standing_choice, _excerpt(chosen_label or standing_choice or "", 80), excluded, chosen_high, dict(lowest or {}), currency)
    expiries, stale = [], []
    for option_id, label in {line.option_id: line.option_label for line in lines}.items():
        name = _excerpt(label, 80)
        lapsed = [(line, end) for line, end in zip(lines, ends) if line.option_id == option_id and end < valuation_date]
        expired_lines = [line for line, _ in lapsed if line.valid_until is not None]
        if expired_lines:
            expiries.append((option_id, name, expired_lines, _expiry_kind(option_id, choice)))
        if any(line.valid_until is None for line, _ in lapsed):
            stale.append(_stale_reason(name, [item for item in lapsed if item[0].valid_until is None], valuation_date, recorded_on))
    standing = choice.option_id is not None and not any(kind == "withdrawal" for *_, kind in expiries)
    groups = {"withdrawal": [], "condition": [], "note": []}
    for option_id, name, expired_lines, kind in expiries:
        groups[kind].append(_expiry_reason(option_id, name, expired_lines, valuation_date, choice, kind, standing))
    deadline_reasons = ([f"Deadline passed: the decision deadline, {deadline}, is before this valuation date, {valuation_date}. "
                         "Confirm a new deadline, or that the choice can still be completed in time, in a follow-up."]
                        if deadline_passed(deadline, valuation_date) else [])
    attestations = [f"An owner attestation was valid through {day}, before this valuation date, {valuation_date}."
                    for day in sorted(set(attested_through)) if day < valuation_date]
    return Freshness(valid_through, tuple(groups["withdrawal"]), (*deadline_reasons, *groups["condition"], *stale, *attestations),
                     tuple(groups["note"]))


def lapsed_conditions(valuation_date: date | None, valid_through: date | None) -> tuple[str, ...]:
    """The freshness condition of a published report, from its own dates: a lapse exactly when its ``valid_through``
    (``evidence_valid_through``) is before its valuation date, as assess_freshness's reasons are."""
    if valuation_date is None or valid_through is None or valid_through >= valuation_date:
        return ()
    return (f"The report's dated inputs held through {valid_through}, before its valuation date, {valuation_date}.",)
