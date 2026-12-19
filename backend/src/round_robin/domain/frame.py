"""The Frame: what a meeting decides (IMPROVEMENT_PLAN 2.2 step 2, 3.1 and 3.3 ``frames``).

- ``kind``: ``choose_one`` or ``yes_no``. ``plan_review`` is reserved for a later phase (IMPROVEMENT_PLAN 8, D9) and is
  refused, as is any other kind.
- ``options``: O1 to O8, exactly one of them the baseline (the "keep current / not now" option). A ``yes_no`` question
  has exactly two: the candidate and the baseline. ``DEFER``, the pseudo-option "defer until we know more", is not an
  option: each seat ranks it with the options (``alternatives``), and no rule ever eliminates it.
- ``criteria``: K1 to K12, ranked by the owner (rank 1 matters most, and each rank from 1 to their number is used once),
  each optionally a must-have, with at most one typed limit: a budget (at most an amount over the Frame's horizon), a
  deadline (at most a date) or a lead time (at most a number of days). A Frame has at most one budget and one deadline.
- ``facts``, each with its origin: the owner, a document and the party it belongs to, or a calculation.
- ``unknowns``, each flagged decisive or not, optionally about one option and one criterion.
- ``timezone``: text of at most 64 characters (the legacy brief's limit) that zoneinfo loads, such as an IANA timezone name.
- An option may carry quote lines, which the calculator (domain/calculator.py) totals in ``currency`` over
  ``horizon_months``; a Frame with quote lines or a budget names both.

Each part checks its own fields when it is built, and the Frame checks the rest when it is built; a broken rule raises
InvalidFrame. Each argument of a part that is text, an ID or a word must be a str whose type is str itself, not a subclass
of str such as a str enumeration. The question, the options' and criteria's labels, and the facts' and unknowns' text must
hold no NUL character and no surrogate code point (``storable``). An option keeps, in place of each quote and rate line it
is given, a copy validated strictly from the values that line holds (``_checked``), so each value the copy holds is a str,
an int, a date, a list of str or None.

``frame_from_brief`` builds a choose_one Frame from a legacy brief (schemas/briefs.py DraftBrief); its docstring gives the
mapping.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from round_robin.domain.calculator import CostComponent, ExchangeRate, Option, TaxRate
from round_robin.domain.money import minor_units, money
from round_robin.schemas.briefs import Constraint, DraftBrief, deadline_requirement_description

__all__ = ["BASELINE_LABEL", "DEADLINE_IDS", "DEFER", "NEUTRAL", "OWNER", "UNBOUND", "Budget", "Criterion", "Deadline", "Fact", "Frame", "FrameOption",
           "InvalidFrame", "LeadTime", "Unknown", "frame_from_brief", "storable"]

DEFER = "DEFER"
KINDS = ("choose_one", "yes_no")
RESERVED_KINDS = ("plan_review",)
ROLES = ("candidate", "baseline")
ORIGINS = ("owner", "document", "calculation")
#: The parties evidence can belong to besides an option: the owner, a neutral source (a calculation or an independent
#: page) and an upload nobody has bound to a party yet.
OWNER, NEUTRAL, UNBOUND = "owner", "neutral", "unbound"
MAX_OPTIONS, MAX_CRITERIA = 8, 12
MAX_TEXT, MAX_QUESTION = 500, 4000
OPTION_ID = re.compile(r"O[1-8]")
CRITERION_ID = re.compile(r"K(?:[1-9]|1[0-2])")
FACT_ID = re.compile(r"F[1-9][0-9]{0,2}")
UNKNOWN_ID = re.compile(r"U[1-9][0-9]{0,2}")
SOURCE = re.compile(r"[A-Za-z][A-Za-z0-9_:.-]{0,95}")
#: A NUL character or a surrogate code point: the characters schemas/common.py Contract.database_safe_text refuses.
UNSTORABLE = re.compile("[\x00\ud800-\udfff]")
#: The longest timezone a Frame takes: the legacy brief's limit (schemas/briefs.py DraftBrief.timezone).
MAX_TIMEZONE = 64
#: The baseline frame_from_brief adds to a brief with no status quo option (IMPROVEMENT_PLAN 2.2).
BASELINE_LABEL = "Keep current / not now"
#: The IDs under which the workspace editor (frontend/app/live-workspace.tsx) and orchestration/controller.py resolved_brief
#: restate a brief's deadline as a manual hard requirement.
DEADLINE_IDS = ("requirement_deadline", "requirement_server_deadline")
#: resolved_brief's ID, with or without the suffix it adds when that ID is in use: the first of "_1", "_2" and so on that
#: gives an ID not in use.
_SERVER_DEADLINE = re.compile(re.escape(DEADLINE_IDS[1]) + r"(?:_[1-9][0-9]*)?")
#: The longest text of a Fact: the longest text frame_from_brief writes as one fact, a background of 12,000 characters
#: (schemas/briefs.py DraftBrief) after "Background: ".
MAX_FACT = 12_012


class InvalidFrame(ValueError):
    """A Frame, or a part of one, that breaks a rule of this module; Frame.option() and Frame.criterion() also raise it for an
    ID the Frame does not have."""


def storable(value: object) -> bool:
    """Whether ``value`` is a str, not an instance of a subclass of str such as a str enumeration, with no NUL character and no
    surrogate code point (UNSTORABLE)."""
    return type(value) is str and UNSTORABLE.search(value) is None


def _one_of(value: object, words: tuple[str, ...]) -> bool:
    """Whether ``value`` is a str, not an instance of a subclass of str, equal to one of ``words``."""
    return type(value) is str and value in words


def _text(value: object, name: str, limit: int = MAX_TEXT) -> None:
    if not storable(value) or not value.strip() or len(value) > limit:
        raise InvalidFrame(f"{name} must be nonblank text of at most {limit} characters, with no NUL character or surrogate code point")


def _minor_units(currency: object) -> int:
    """minor_units for a str (not a subclass of str); any other value is refused before it is looked up."""
    if type(currency) is not str:
        raise ValueError("Currency has no supported ISO 4217 minor unit")
    return minor_units(currency)


def _plain(value: object) -> bool:
    """Whether ``value`` is None, an instance of str, int or date, or a list of str: the types a quote or rate line's fields hold."""
    return value is None or isinstance(value, (str, int, date)) or isinstance(value, list) and all(isinstance(item, str) for item in value)


def _checked(line: object, kind: type) -> CostComponent | TaxRate | ExchangeRate:
    """A new ``kind`` line, validated strictly from the values ``line`` holds (model_copy and model_construct skip validation),
    each first checked with _plain; the option keeps this line in place of ``line``."""
    values = dict(vars(line))
    if not all(_plain(value) for value in values.values()):
        raise ValueError("a line holds a value that is not None, a str, an int, a date or a list of str")
    return kind.model_validate(values, strict=True)


def _identity(value: object, pattern: re.Pattern, name: str) -> None:
    if type(value) is not str or not pattern.fullmatch(value):
        raise InvalidFrame(f"{name} must match {pattern.pattern}")


@dataclass(frozen=True)
class Budget:
    """At most ``amount`` in ``currency``, a plain decimal string, over the Frame's horizon."""

    amount: str
    currency: str

    def __post_init__(self) -> None:
        try:
            if type(self.amount) is not str:
                raise ValueError("Use a plain nonnegative decimal string")
            money(self.amount)
            _minor_units(self.currency)
        except (ArithmeticError, ValueError, TypeError) as error:
            raise InvalidFrame(f"Budget: {error}") from None

    @property
    def cap(self) -> Decimal:
        return Decimal(self.amount)


@dataclass(frozen=True)
class Deadline:
    """At most ``on``: the choice must be completed by the end of that day."""

    on: date

    def __post_init__(self) -> None:
        if type(self.on) is not date:
            raise InvalidFrame("A deadline is a calendar date")


@dataclass(frozen=True)
class LeadTime:
    """At most ``days`` days, from 0 to 3650."""

    days: int

    def __post_init__(self) -> None:
        if type(self.days) is not int or not 0 <= self.days <= 3650:
            raise InvalidFrame("A lead time is a whole number of days from 0 to 3650")


LIMITS = (Budget, Deadline, LeadTime)


@dataclass(frozen=True)
class Criterion:
    """What matters to the owner: ``rank`` 1 matters most."""

    id: str
    label: str
    rank: int
    must_have: bool = False
    limit: Budget | Deadline | LeadTime | None = None

    def __post_init__(self) -> None:
        _identity(self.id, CRITERION_ID, "A criterion ID")
        _text(self.label, f"{self.id}'s label")
        if type(self.rank) is not int or not 1 <= self.rank <= MAX_CRITERIA:
            raise InvalidFrame(f"{self.id}'s rank is a whole number from 1 to {MAX_CRITERIA}")
        if type(self.must_have) is not bool:
            raise InvalidFrame(f"{self.id}'s must-have flag is true or false")
        if self.limit is not None and not isinstance(self.limit, LIMITS):
            raise InvalidFrame(f"{self.id}'s limit is a budget, a deadline or a lead time")


def _lines(option_id: str, name: str, values: object, kind: type) -> None:
    if not isinstance(values, tuple) or not all(isinstance(item, kind) for item in values):
        raise InvalidFrame(f"{option_id}'s {name} are a tuple of {kind.__name__}")


@dataclass(frozen=True)
class FrameOption:
    """An option. ``quote`` is the calculator's view of its quote lines, built and checked with it; None when unpriced."""

    id: str
    label: str
    role: str = "candidate"
    cost_lines: tuple[CostComponent, ...] = ()
    tax_rates: tuple[TaxRate, ...] = ()
    exchange_rates: tuple[ExchangeRate, ...] = ()
    quote: Option | None = field(init=False, default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        _identity(self.id, OPTION_ID, "An option ID")
        _text(self.label, f"{self.id}'s label")
        if not _one_of(self.role, ROLES):
            raise InvalidFrame(f"{self.id}'s role is candidate or baseline")
        _lines(self.id, "cost lines", self.cost_lines, CostComponent)
        _lines(self.id, "tax rates", self.tax_rates, TaxRate)
        _lines(self.id, "exchange rates", self.exchange_rates, ExchangeRate)
        if not self.cost_lines:
            if self.tax_rates or self.exchange_rates:
                raise InvalidFrame(f"{self.id} has rate lines but no quote lines")
            return
        try:
            lines = [tuple(_checked(item, kind) for item in values)
                     for values, kind in ((self.cost_lines, CostComponent), (self.tax_rates, TaxRate), (self.exchange_rates, ExchangeRate))]
        except (ArithmeticError, ValueError, TypeError) as error:
            raise InvalidFrame(f"{self.id}'s quote lines are invalid: {error}") from None
        for name, checked in zip(("cost_lines", "tax_rates", "exchange_rates"), lines):
            object.__setattr__(self, name, checked)
        if len({line.id for line in self.cost_lines}) != len(self.cost_lines):
            raise InvalidFrame(f"{self.id}'s quote line IDs are unique")
        try:
            quote = Option(id=f"option_{self.id.lower()}", label=self.label, role="status_quo" if self.role == "baseline" else "candidate",
                           provenance="user_supplied", cost_components=list(self.cost_lines), tax_rates=list(self.tax_rates),
                           exchange_rates=list(self.exchange_rates))
        except (ArithmeticError, ValueError, TypeError) as error:
            raise InvalidFrame(f"{self.id}'s quote lines are invalid: {error}") from None
        object.__setattr__(self, "quote", quote)

    @property
    def priced(self) -> bool:
        return self.quote is not None


@dataclass(frozen=True)
class Fact:
    """A fact and where it comes from. An owner's fact belongs to the owner, a calculation is neutral, and a document
    belongs to the option whose party wrote it, to a neutral source, or to nobody yet (``unbound``)."""

    id: str
    text: str
    origin: str
    party: str = OWNER
    source: str | None = None

    def __post_init__(self) -> None:
        _identity(self.id, FACT_ID, "A fact ID")
        _text(self.text, f"{self.id}'s text", MAX_FACT)
        if not _one_of(self.origin, ORIGINS):
            raise InvalidFrame(f"{self.id}'s origin is owner, document or calculation")
        expected = {"owner": (OWNER,), "calculation": (NEUTRAL,)}.get(self.origin)
        named = type(self.party) is str and bool(OPTION_ID.fullmatch(self.party))
        valid = _one_of(self.party, expected) if expected else _one_of(self.party, (NEUTRAL, UNBOUND)) or named
        if not valid:
            raise InvalidFrame(f"{self.id}'s party does not fit its origin, {self.origin}")
        if self.source is not None:
            _identity(self.source, SOURCE, f"{self.id}'s source")


@dataclass(frozen=True)
class Unknown:
    """Something nobody knows yet; ``decisive`` when the owner or the agenda flags that it could change the decision."""

    id: str
    text: str
    decisive: bool = False
    option: str | None = None
    criterion: str | None = None

    def __post_init__(self) -> None:
        _identity(self.id, UNKNOWN_ID, "An unknown's ID")
        _text(self.text, f"{self.id}'s text", 2000)
        if type(self.decisive) is not bool:
            raise InvalidFrame(f"{self.id}'s decisive flag is true or false")
        if any(value is not None and type(value) is not str for value in (self.option, self.criterion)):
            raise InvalidFrame(f"{self.id}'s option and criterion are text or None")


def _check_kind(kind: object) -> None:
    if _one_of(kind, RESERVED_KINDS):
        raise InvalidFrame(f"The {kind} kind is reserved for a later phase; use choose_one or yes_no")
    if not _one_of(kind, KINDS):
        raise InvalidFrame("A Frame's kind is choose_one or yes_no")


def _check_options(kind: str, options: object) -> None:
    if not isinstance(options, tuple) or not all(isinstance(option, FrameOption) for option in options):
        raise InvalidFrame("A Frame's options are a tuple of FrameOption")
    if not 2 <= len(options) <= MAX_OPTIONS:
        raise InvalidFrame(f"A Frame has from 2 to {MAX_OPTIONS} options")
    if len({option.id for option in options}) != len(options):
        raise InvalidFrame("Option IDs are unique")
    if sum(option.role == "baseline" for option in options) != 1:
        raise InvalidFrame("Exactly one option is the baseline")
    if kind == "yes_no" and len(options) != 2:
        raise InvalidFrame("A yes_no Frame has one candidate and the baseline")


def _check_criteria(criteria: object) -> None:
    if not isinstance(criteria, tuple) or not all(isinstance(item, Criterion) for item in criteria):
        raise InvalidFrame("A Frame's criteria are a tuple of Criterion")
    if len(criteria) > MAX_CRITERIA or len({item.id for item in criteria}) != len(criteria):
        raise InvalidFrame(f"A Frame has at most {MAX_CRITERIA} criteria, with unique IDs")
    if sorted(item.rank for item in criteria) != list(range(1, len(criteria) + 1)):
        raise InvalidFrame("The owner ranks the criteria: each rank from 1 to their number is used once")
    for limit in (Budget, Deadline):
        if sum(isinstance(item.limit, limit) for item in criteria) > 1:
            raise InvalidFrame(f"A Frame has at most one {limit.__name__.lower()}")


def _check_costs(frame: Frame) -> None:
    """A Frame with quote lines or a budget names its currency and horizon; a currency or horizon given is valid."""
    budget = next((item.limit for item in frame.criteria if isinstance(item.limit, Budget)), None)
    required = budget is not None or any(option.priced for option in frame.options)
    if required or frame.currency is not None:
        try:
            _minor_units(frame.currency)
        except ValueError:
            raise InvalidFrame("A Frame's currency, which quote lines or a budget require, has a pinned ISO 4217 minor unit") from None
    if (required or frame.horizon_months is not None) and (type(frame.horizon_months) is not int or not 1 <= frame.horizon_months <= 120):
        raise InvalidFrame("A Frame's horizon, which quote lines or a budget require, is a whole number of months from 1 to 120")
    if budget is not None and budget.currency != frame.currency:
        raise InvalidFrame("The budget is in the Frame's currency")


def _check_facts(frame: Frame) -> None:
    if not isinstance(frame.facts, tuple) or not all(isinstance(item, Fact) for item in frame.facts):
        raise InvalidFrame("A Frame's facts are a tuple of Fact")
    if len({item.id for item in frame.facts}) != len(frame.facts):
        raise InvalidFrame("Fact IDs are unique")
    options = {option.id for option in frame.options}
    for item in frame.facts:
        if OPTION_ID.fullmatch(item.party) and item.party not in options:
            raise InvalidFrame(f"{item.id} belongs to {item.party}, which is not an option of this Frame")


def _check_unknowns(frame: Frame) -> None:
    if not isinstance(frame.unknowns, tuple) or not all(isinstance(item, Unknown) for item in frame.unknowns):
        raise InvalidFrame("A Frame's unknowns are a tuple of Unknown")
    if len({item.id for item in frame.unknowns}) != len(frame.unknowns):
        raise InvalidFrame("Unknown IDs are unique")
    options, criteria = {option.id for option in frame.options}, {item.id for item in frame.criteria}
    for item in frame.unknowns:
        if item.option is not None and item.option not in options or item.criterion is not None and item.criterion not in criteria:
            raise InvalidFrame(f"{item.id} names an option or a criterion that is not in this Frame")


def _check_timezone(name: object) -> None:
    if not storable(name) or len(name) > MAX_TIMEZONE:
        raise InvalidFrame("Use an IANA timezone")
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise InvalidFrame("Use an IANA timezone") from None


@dataclass(frozen=True)
class Frame:
    """What a meeting decides. See the module's docstring for its rules."""

    kind: str
    question: str
    options: tuple[FrameOption, ...]
    timezone: str
    criteria: tuple[Criterion, ...] = ()
    facts: tuple[Fact, ...] = ()
    unknowns: tuple[Unknown, ...] = ()
    currency: str | None = None
    horizon_months: int | None = None
    _options: dict = field(init=False, default_factory=dict, repr=False, compare=False)
    _criteria: dict = field(init=False, default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        _check_kind(self.kind)
        _text(self.question, "The question", MAX_QUESTION)
        _check_options(self.kind, self.options)
        _check_criteria(self.criteria)
        _check_costs(self)
        _check_facts(self)
        _check_unknowns(self)
        _check_timezone(self.timezone)
        self._options.update((option.id, option) for option in self.options)
        self._criteria.update((item.id, item) for item in self.criteria)

    @property
    def option_ids(self) -> tuple[str, ...]:
        return tuple(self._options)

    @property
    def alternatives(self) -> tuple[str, ...]:
        """What a seat ranks: the options in Frame order, then DEFER."""
        return (*self._options, DEFER)

    @property
    def criterion_ids(self) -> tuple[str, ...]:
        return tuple(self._criteria)

    @property
    def baseline(self) -> str:
        return next(option.id for option in self.options if option.role == "baseline")

    @property
    def must_haves(self) -> tuple[str, ...]:
        return tuple(item.id for item in self.criteria if item.must_have)

    @property
    def budget(self) -> Criterion | None:
        return next((item for item in self.criteria if isinstance(item.limit, Budget)), None)

    @property
    def deadline(self) -> date | None:
        """The date of the Frame's deadline criterion, whether or not it is a must-have."""
        return next((item.limit.on for item in self.criteria if isinstance(item.limit, Deadline)), None)

    def option(self, option_id: str) -> FrameOption:
        """The option with this ID; InvalidFrame when the Frame has none."""
        if not isinstance(option_id, str) or option_id not in self._options:
            raise InvalidFrame("The Frame has no option with that ID")
        return self._options[option_id]

    def criterion(self, criterion_id: str) -> Criterion:
        """The criterion with this ID; InvalidFrame when the Frame has none."""
        if not isinstance(criterion_id, str) or criterion_id not in self._criteria:
            raise InvalidFrame("The Frame has no criterion with that ID")
        return self._criteria[criterion_id]


# --- From a legacy brief ----------------------------------------------------------------------------------------------


def _revalidated(brief: object) -> DraftBrief:
    """The brief validated again from its own values, so that a DraftBrief built without validation (model_construct) or
    changed after it was built is checked like any other."""
    if not isinstance(brief, DraftBrief):
        raise InvalidFrame("frame_from_brief() takes a DraftBrief")
    try:
        return DraftBrief.model_validate(brief.model_dump(warnings=False))
    except (ArithmeticError, AttributeError, RecursionError, TypeError, ValueError):
        raise InvalidFrame("The brief is not a valid DraftBrief") from None


def _brief_options(brief: DraftBrief) -> tuple[FrameOption, ...]:
    options = [FrameOption(f"O{index}", item.label, "baseline" if item.role == "status_quo" else "candidate", tuple(item.cost_components),
                           tuple(item.tax_rates), tuple(item.exchange_rates)) for index, item in enumerate(brief.options, 1)]
    if not any(item.role == "status_quo" for item in brief.options):
        options.append(FrameOption(f"O{len(options) + 1}", BASELINE_LABEL, "baseline"))
    return tuple(options)


def _budget(brief: DraftBrief) -> Budget | None:
    """The least of the brief's budget and its total-cost "at most" thresholds, or None when it has none."""
    amounts = [*([brief.budget] if brief.budget is not None else []),
               *(item.threshold for item in brief.hard_requirements if item.metric == "total_cost" and item.operator == "lte")]
    return Budget(min(amounts, key=Decimal), brief.currency) if amounts else None


def _restates(item: Constraint, deadline: date) -> bool:
    """Whether a manual hard requirement restates the brief's deadline: its ID is requirement_deadline, or
    requirement_server_deadline with or without a suffix "_1", "_2" and so on, or its text is the one resolved_brief gives
    it."""
    return item.metric == "manual" and (item.id == DEADLINE_IDS[0] or _SERVER_DEADLINE.fullmatch(item.id) is not None
                                         or item.description == deadline_requirement_description(deadline))


def _requirement(item: Constraint) -> LeadTime | None:
    """The limit of a hard requirement that is neither a total-cost "at most" nor a restated deadline: none for a manual
    one, and a lead time for a lead time "at most" a whole number of days up to 3,650; InvalidFrame for any other."""
    if item.metric == "manual":
        return None
    days = Decimal(item.threshold)
    if item.metric == "lead_time_days" and item.operator == "lte" and int(days) == days <= 3650:
        return LeadTime(int(days))
    raise InvalidFrame(f"Hard requirement {item.id} has no Frame limit: a Frame takes a total cost at most an amount and a lead time at "
                       "most a whole number of days up to 3650")


def _brief_criteria(brief: DraftBrief) -> tuple[Criterion, ...]:
    budget = _budget(brief)
    rows = [(f"Total cost at most {budget.amount} {brief.currency}", True, budget)] if budget is not None else []
    if brief.deadline is not None:
        rows.append((f"Complete by {brief.deadline.isoformat()}", True, Deadline(brief.deadline)))
    for item in brief.hard_requirements:
        if not (item.metric == "total_cost" and item.operator == "lte" or brief.deadline is not None and _restates(item, brief.deadline)):
            rows.append((item.description, True, _requirement(item)))
    rows.extend((item.description, False, None) for item in sorted(brief.preferences, key=lambda item: item.rank))
    if len(rows) > MAX_CRITERIA:
        raise InvalidFrame(f"The brief gives {len(rows)} criteria (its budget, deadline, hard requirements and preferences); a Frame has at "
                           f"most {MAX_CRITERIA}")
    return tuple(Criterion(f"K{rank}", label, rank, must, limit) for rank, (label, must, limit) in enumerate(rows, 1))


def _brief_facts(brief: DraftBrief, options: tuple[FrameOption, ...]) -> tuple[Fact, ...]:
    texts = [prefix + value for prefix, value in (("The owner's goal: ", brief.goal), ("Location or site context: ", brief.location),
                                                  ("Background: ", brief.background)) if value.strip()]
    texts.extend(fact for fact in brief.user_facts if fact.strip())
    texts.extend(f"{option.id} {option.label}: {consequence}" for option, item in zip(options, brief.options) for consequence in item.consequences
                 if consequence.strip())
    return tuple(Fact(f"F{index}", text, "owner") for index, text in enumerate(texts, 1))


def frame_from_brief(brief: DraftBrief) -> Frame:
    """A choose_one Frame from a legacy brief, which is first validated again from its own values (``_revalidated``):

    - options: the brief's options in its order, as O1, O2 and so on, each with its quote, tax and exchange rate lines; its
      status quo option is the baseline, and a brief without one gets BASELINE_LABEL as the last option, the baseline;
    - criteria, ranked in this order, each a must-have except the preferences: the budget, at most the least of the brief's
      budget and its total-cost "at most" thresholds; the deadline, the brief's own (a manual requirement that restates it,
      ``_restates``, is not a criterion of its own); each other hard requirement in the brief's order, a lead time "at most"
      a whole number of days up to 3,650 with that limit and a manual one with none; then the preferences by the owner's
      rank;
    - facts, each the owner's: the goal, the location and the background that are not blank, each one fact after its
      prefix ("The owner's goal: " and so on); each user fact that is not blank; and each option's consequences that are
      not blank, after the option's ID and label;
    - the question, or the title when the question is blank; the brief's timezone, currency and horizon; no unknowns.

    Raises InvalidFrame when ``brief`` is not a valid DraftBrief; when a hard requirement has no Frame limit (a total cost
    "at least" or "exactly" an amount, or a lead time other than "at most" a whole number of days up to 3,650); when the
    brief gives more than 12 criteria; and when the Frame or a part refuses what this builds, such as a blank label, a
    brief with fewer than two options in all, or quote lines or a budget with no horizon."""
    checked = _revalidated(brief)
    options = _brief_options(checked)
    question = checked.question if checked.question.strip() else checked.title
    return Frame("choose_one", question, options, checked.timezone, _brief_criteria(checked), _brief_facts(checked, options), (), checked.currency,
                 checked.horizon_months)
