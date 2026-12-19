"""The Frame's rules (domain/frame.py; IMPROVEMENT_PLAN 2.2 step 2 and 3.3): each part checks its own fields when it is built,
and the Frame checks the rest."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
import decimal
from decimal import Decimal
import errno
from fractions import Fraction
import inspect

from hypothesis import HealthCheck, event, given, settings, strategies as st
import pytest

from round_robin.decision.readiness import QUOTE_FRESHNESS_DAYS, frame_quote_lines
from round_robin.deliberation.board import board_sha256
from round_robin.deliberation.decide import decide
from round_robin.domain.calculator import CostComponent, ExchangeRate, Option, TaxRate
import round_robin.domain.frame as frame_module
from round_robin.domain.frame import (DEFER, Budget, Criterion, Deadline, Fact, Frame, FrameOption, InvalidFrame, LeadTime, Unknown)

from backend.tests.council.council_support import (EURO_RATE, HOSTILE, KEPT, SIZED, TYPED, UNSTORABLE_IDS, UNSTORABLE_VALUES, VALUATION, Named,
                                                   Text, Unhashed, board, criterion, line, lookalikes, make_frame, nested, not_plain, option, quote,
                                                   seat, swapped_fields)

O1, O2 = option("O1", "Amber Supply"), option("O2", "Keep current", baseline=True)


def tax(*lines: str) -> TaxRate:
    return TaxRate(id="tax", label="Sales tax", percent="8", applies_to=list(lines), rate_date=date(2026, 1, 1), source_ref="quote_a")


def frame(**changes) -> Frame:
    values = dict(kind="choose_one", question="Which supplier?", options=(O1, O2), timezone="America/Phoenix")
    return Frame(**{**values, **changes})


def test_a_frame_names_its_alternatives_baseline_must_haves_budget_and_deadline():
    budget, deadline = Budget("2500", "USD"), Deadline(date(2026, 12, 15))
    built = frame(criteria=(criterion("K1", 2, "Within budget", limit=budget), criterion("K2", 1, "Installed in time", must=False, limit=deadline),
                            criterion("K3", 3, "Lead time", limit=LeadTime(10))),
                  currency="USD", horizon_months=12)
    assert built.option_ids == ("O1", "O2") and built.alternatives == ("O1", "O2", DEFER) and built.baseline == "O2"
    assert built.criterion_ids == ("K1", "K2", "K3") and built.must_haves == ("K1", "K3")
    assert built.budget.id == "K1" and built.budget.limit.cap == Decimal("2500") and built.deadline == date(2026, 12, 15)
    assert built.option("O1") is O1 and built.criterion("K2").limit == deadline
    assert frame().budget is None and frame().deadline is None and frame().criterion_ids == ()
    assert frame(kind="yes_no").kind == "yes_no"


def test_a_priced_option_carries_the_calculators_view_of_its_quote():
    lines = (line("a_up", "Printer", "upfront", "1600", source="quote_a"),)
    priced = option("O1", "Amber Supply", lines=lines)
    assert priced.priced and not O1.priced and O1.quote is None
    assert isinstance(priced.quote, Option) and priced.quote.id == "option_o1" and priced.quote.role == "candidate"
    assert option("O2", "Keep", baseline=True, lines=lines).quote.role == "status_quo"
    assert make_frame([priced, O2]).currency == "USD"


@pytest.mark.parametrize("changes, message", [
    ({"kind": "plan_review"}, "reserved for a later phase"),
    ({"kind": "open_ideas"}, "choose_one or yes_no"),
    ({"question": " "}, "The question must be nonblank"),
    ({"options": [O1, O2]}, "a tuple of FrameOption"),
    ({"options": (O1,)}, "from 2 to 8 options"),
    ({"options": (O1, replace(O1, role="baseline"))}, "Option IDs are unique"),
    ({"options": (O1, option("O2"))}, "Exactly one option is the baseline"),
    ({"kind": "yes_no", "options": (O1, option("O2"), option("O3", baseline=True))}, "one candidate and the baseline"),
    ({"criteria": [criterion("K1", 1)]}, "a tuple of Criterion"),
    ({"criteria": (criterion("K1", 1), criterion("K1", 2))}, "unique IDs"),
    ({"criteria": (criterion("K1", 1), criterion("K2", 3))}, "each rank from 1 to their number is used once"),
    ({"criteria": (criterion("K1", 1, limit=Deadline(date(2026, 1, 1))), criterion("K2", 2, limit=Deadline(date(2026, 1, 2))))}, "at most one deadline"),
    ({"criteria": (criterion("K1", 1, limit=Budget("1", "USD")),)}, "currency, which quote lines or a budget require, has a pinned ISO 4217 minor unit"),
    ({"criteria": (criterion("K1", 1, limit=Budget("1", "USD")),), "currency": "USD"}, "horizon, which quote lines or a budget require, is a whole number of months"),
    ({"currency": "USD", "horizon_months": 121}, "horizon, which quote lines or a budget require, is a whole number of months"),
    ({"currency": "XXX"}, "currency, which quote lines or a budget require, has a pinned ISO 4217 minor unit"),
    ({"criteria": (criterion("K1", 1, limit=Budget("1", "EUR")),), "currency": "USD", "horizon_months": 12}, "in the Frame's currency"),
    ({"facts": [Fact("F1", "We open in March", "owner")]}, "a tuple of Fact"),
    ({"facts": (Fact("F1", "a", "owner"), Fact("F1", "b", "owner"))}, "Fact IDs are unique"),
    ({"facts": (Fact("F1", "Quote", "document", "O7"),)}, "not an option of this Frame"),
    ({"unknowns": [Unknown("U1", "Rent")]}, "a tuple of Unknown"),
    ({"unknowns": (Unknown("U1", "Rent"), Unknown("U1", "Lease"))}, "Unknown IDs are unique"),
    ({"unknowns": (Unknown("U1", "Rent", option="O5"),)}, "not in this Frame"),
    ({"unknowns": (Unknown("U1", "Rent", criterion="K1"),)}, "not in this Frame"),
    ({"timezone": "Mars/Olympus"}, "Use an IANA timezone"),
    ({"timezone": "/etc/passwd"}, "Use an IANA timezone"),
])
def test_a_frame_that_breaks_a_rule_is_refused(changes, message):
    with pytest.raises(InvalidFrame, match=message):
        frame(**changes)


@pytest.mark.parametrize("build, message", [
    (lambda: Budget("-1", "USD"), "Budget"),
    (lambda: Budget("10", "usd"), "Budget"),
    (lambda: Deadline(datetime(2026, 1, 1)), "calendar date"),
    (lambda: LeadTime(True), "whole number of days"),
    (lambda: LeadTime(3651), "whole number of days"),
    (lambda: Criterion("K13", "x", 1), "K13|criterion ID"),
    (lambda: Criterion("K1", "", 1), "label"),
    (lambda: Criterion("K1", "x", 13), "rank"),
    (lambda: Criterion("K1", "x", 1, must_have=1), "must-have flag"),
    (lambda: Criterion("K1", "x", 1, limit="2500"), "budget, a deadline or a lead time"),
    (lambda: FrameOption("O9", "x"), "option ID"),
    (lambda: FrameOption("O1", "x" * 501), "label"),
    (lambda: FrameOption("O1", "x", role="status_quo"), "candidate or baseline"),
    (lambda: FrameOption("O1", "x", cost_lines=[line("a_up", "a", "upfront", "1")]), "cost lines are a tuple"),
    (lambda: FrameOption("O1", "x", tax_rates=("7%",)), "tax rates are a tuple"),
    (lambda: FrameOption("O1", "x", tax_rates=(tax("a_up"),)), "rate lines but no quote lines"),
    (lambda: FrameOption("O1", "x", cost_lines=(line("a_up", "a", "upfront", "1"), line("a_up", "b", "upfront", "2"))), "quote line IDs are unique"),
    (lambda: FrameOption("O1", "x", cost_lines=(line("a_up", "a", "upfront", "1"),), tax_rates=(tax("a_missing"),)), "quote lines are invalid"),
    (lambda: Fact("F0", "x", "owner"), "fact ID"),
    (lambda: Fact("F1", "", "owner"), "text"),
    (lambda: Fact("F1", "x", "rumour"), "owner, document or calculation"),
    (lambda: Fact("F1", "x", "owner", "O1"), "does not fit its origin"),
    (lambda: Fact("F1", "x", "calculation", "owner"), "does not fit its origin"),
    (lambda: Fact("F1", "x", "document", "owner"), "does not fit its origin"),
    (lambda: Fact("F1", "x", "document", "O1", source="1bad"), "source"),
    (lambda: Fact("F1", "x", "document", Named("O1")), "does not fit its origin"),
    (lambda: Unknown("X1", "x"), "unknown's ID"),
    (lambda: Unknown("U1", "x", decisive="yes"), "decisive flag"),
])
def test_a_part_that_breaks_a_rule_is_refused(build, message):
    with pytest.raises(InvalidFrame, match=message):
        build()


def test_facts_name_their_party():
    assert Fact("F1", "Our lease ends in March", "owner").party == "owner"
    assert Fact("F2", "Total 1,840", "calculation", "neutral", source="calc_o1").party == "neutral"
    assert {Fact("F3", "Dispatch in 6-8 weeks", "document", party).party for party in ("O1", "neutral", "unbound")} == {"O1", "neutral", "unbound"}
    assert frame(facts=(Fact("F1", "Dispatch in 6-8 weeks", "document", "O1"),)).facts[0].party == "O1"

# --- Text the project can store ---------------------------------------------------------------------------------------

#: Each free-text field of a Frame and its parts, built with ``text`` in it.
FRAME_TEXT = {
    "question": lambda text: frame(question=text),
    "option-label": lambda text: FrameOption("O1", text),
    "criterion-label": lambda text: Criterion("K1", text, 1),
    "fact-text": lambda text: Fact("F1", text, "owner"),
    "unknown-text": lambda text: Unknown("U1", text),
}


@pytest.mark.parametrize("text", UNSTORABLE_VALUES, ids=UNSTORABLE_IDS)
@pytest.mark.parametrize("part", FRAME_TEXT)
def test_frame_text_with_a_nul_character_or_a_surrogate_code_point_is_refused(part, text):
    with pytest.raises(InvalidFrame, match="no NUL character or surrogate code point"):
        FRAME_TEXT[part](text)


@pytest.mark.parametrize("part", FRAME_TEXT)
def test_other_frame_text_is_kept_as_it_is(part):
    """Text with no NUL character or surrogate code point (KEPT) builds each part and is kept as it is."""
    assert KEPT in vars(FRAME_TEXT[part](KEPT)).values()


#: Changes made to a quote line with model_copy, which does not validate them; a strict validation of the line refuses each.
UNVALIDATED = {"amount-not-a-number": {"amount": "abc"}, "amount-a-number": {"amount": 5}, "quantity-not-a-number": {"quantity": "x"},
               "weekly": {"frequency": "weekly"}, "date-as-text": {"quote_date": "2026-01-01"}, "valid-until-a-number": {"quote_valid_until": 5},
               "surrogate-label": {"label": "x" + chr(0xD800)}, "id-a-list": {"id": ["a_up"]}, "status-unknown": {"status": "maybe"},
               "dated-after-its-expiry": {"quote_date": date(2026, 2, 1), "quote_valid_until": date(2026, 1, 1)}}


@pytest.mark.parametrize("update", UNVALIDATED.values(), ids=UNVALIDATED.keys())
def test_a_quote_line_changed_without_validation_is_refused(update):
    """model_copy skips validation; a FrameOption validates each of its quote lines again, strictly, so each of these changes
    is refused, while a valid change is kept."""
    valid = line("a_up", "Printer", "upfront", "1600", source="quote_a")
    with pytest.raises(InvalidFrame, match="quote lines are invalid"):
        FrameOption("O1", "Amber", cost_lines=(valid.model_copy(update=update),))
    changed = valid.model_copy(update={"amount": "1700", "quote_date": date(2026, 1, 1)})
    assert FrameOption("O1", "Amber", cost_lines=(changed,)).quote.cost_components[0].amount == "1700"


@pytest.mark.parametrize("value", [1, ["O1"], {"O1": "1"}, b"O1", Named("O1")], ids=["int", "list", "dict", "bytes", "named"])
def test_an_unknown_naming_an_option_or_criterion_with_a_value_that_is_not_text_is_refused(value):
    for build in (lambda: Unknown("U1", "Rent", option=value), lambda: Unknown("U1", "Rent", criterion=value)):
        with pytest.raises(InvalidFrame, match="option and criterion are text or None"):
            build()


# --- Hostile values and the calendar's ends: refused, or decided --------------------------------------------------------

#: The calendar's first and last days, the last day less 29 and 30 days, and the valuation day.
EDGES = (date.min, date.max, date.max - timedelta(days=29), date.max - timedelta(days=30), VALUATION)
#: Any day, or one of EDGES (two of the three branches).
EDGE_DATES = st.one_of(st.dates(), st.sampled_from(EDGES), st.sampled_from(EDGES))
#: Fields of a priced Frame and its parts, with a valid value each; a hostile example swaps none, one or two of them for
#: HOSTILE values.
FRAME_FIELDS = {"kind": "choose_one", "question": "Which supplier?", "timezone": "America/Phoenix", "currency": "USD", "horizon": 12,
                "o1.label": "Amber", "o2.id": "O2", "o2.label": "Cobalt", "k1.id": "K1", "k1.label": "Prints labels", "k1.rank": 1,
                "k1.must": True, "fact.text": "Amber dispatches in 6-8 weeks", "fact.origin": "document", "fact.party": "O1",
                "unknown.text": "Lead time", "unknown.option": "O1", "unknown.criterion": None, "o1.line": None}


@st.composite
def hostile_frames(draw):
    """A priced Frame with no field, one or two of FRAME_FIELDS swapped for HOSTILE values ("o1.line" puts its value in one
    field of a quote line, through model_copy), its quote lines undated or dated at any day (the calendar's ends included), a
    must-have or preference budget, and sometimes a deadline at any such day; None when a part or the Frame refuses them."""
    swapped = draw(swapped_fields(FRAME_FIELDS))
    value = {name: draw(HOSTILE) if name in swapped else valid for name, valid in FRAME_FIELDS.items()}
    dated = draw(st.one_of(st.none(), st.builds(lambda day: {"quote_date": day}, EDGE_DATES), st.builds(lambda day: {"quote_valid_until": day}, EDGE_DATES)))
    lines = quote("O1", "quote_o1", dated=dated, upfront="1000", installation="?")
    if "o1.line" in swapped:
        lines = (lines[0].model_copy(update={draw(st.sampled_from(sorted(CostComponent.model_fields))): value["o1.line"]}), *lines[1:])
    deadline = draw(st.one_of(st.none(), EDGE_DATES))
    try:
        criteria = [Criterion(value["k1.id"], value["k1.label"], value["k1.rank"], value["k1.must"]),
                    Criterion("K2", "Within budget", 2, draw(st.booleans()), Budget("3000", "USD")),
                    *([Criterion("K3", "In time", 3, False, Deadline(deadline))] if deadline is not None else [])]
        options = (FrameOption("O1", value["o1.label"], "candidate", lines), FrameOption(value["o2.id"], value["o2.label"]), FrameOption("O3", "Keep", "baseline"))
        return Frame(value["kind"], value["question"], options, value["timezone"], tuple(criteria),
                     (Fact("F1", value["fact.text"], value["fact.origin"], value["fact.party"]),),
                     (Unknown("U1", value["unknown.text"], True, value["unknown.option"], value["unknown.criterion"]),), value["currency"], value["horizon"])
    except InvalidFrame:
        return None


@settings(max_examples=600, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much])
@given(hostile_frames(), EDGE_DATES, st.one_of(st.none(), EDGE_DATES))
def test_a_frame_built_from_hostile_values_is_refused_or_decided(meeting, valuation, recorded):
    """Building raises only InvalidFrame, and decide() on a Frame that builds, valued on any day with the run started on any
    day, returns a Decision with the Board's hash."""
    if meeting is None:
        event("refused while built")
        return
    seats = board([seat("A", meeting.alternatives), seat("B", tuple(reversed(meeting.alternatives)))])
    decision = decide(meeting, seats, valuation_date=valuation, recorded_on=recorded)
    assert decision.board_sha256 == board_sha256(seats)
    starts = [line.quote_date or recorded or valuation for line in frame_quote_lines(meeting) if line.applicable and line.valid_until is None]
    past = any(start > date.max - timedelta(days=QUOTE_FRESHNESS_DAYS) for start in starts)
    event("decided, with a freshness window past the calendar's last day" if past else "decided")

# --- Values at the extremes of size and structure: refused, or decided ---------------------------------------------------

O1_LINES = quote("O1", "quote_o1", upfront="1000", installation="?")
#: O1's installation line, quoted in euros.
EURO_LINE = CostComponent(id="o1_installation", label="Installation", kind="installation", amount="100", currency="EUR", frequency="once",
                          source_ref="quote_o1")
#: O1's quote with that line in place of its open installation line, and a tax rate on its upfront line.
RATED_LINES = (*O1_LINES[:2], EURO_LINE, *O1_LINES[3:])
TAX = tax("o1_upfront")
OPTIONS = (option("O1", "Amber", lines=O1_LINES), option("O2", "Cobalt"), option("O3", "Keep", baseline=True))
CRITERIA = (criterion("K1", 1, "Prints labels"), criterion("K2", 2, "Within budget", limit=Budget("3000", "USD")))


def priced_frame(**changes) -> Frame:
    values = dict(kind="choose_one", question="Which supplier?", options=OPTIONS, timezone="America/Phoenix", criteria=CRITERIA,
                  facts=(Fact("F1", "Amber dispatches in 6-8 weeks", "document", "O1"),), unknowns=(Unknown("U1", "Lead time", True, "O1"),),
                  currency="USD", horizon_months=12)
    return Frame(**{**values, **changes})


CRITERION = {"id": "K3", "label": "Fast", "rank": 3, "must_have": True, "limit": None}
OPTION = {"id": "O2", "label": "Cobalt", "role": "candidate", "cost_lines": (), "tax_rates": (), "exchange_rates": ()}
FACT = {"id": "F1", "text": "Dispatch", "origin": "document", "party": "O1", "source": "quote_o1"}
UNKNOWN = {"id": "U1", "text": "Lead time", "decisive": True, "option": "O1", "criterion": "K1"}
#: Each constructor argument of a Frame and of each of its parts, and each field of a quote, tax or exchange-rate line (changed
#: with model_copy): a builder that puts ``value`` in it, the rest valid, and the argument's valid value.
FRAME_SIZED_FIELDS = {
    **{f"frame.{name}": ((lambda name: lambda value: priced_frame(**{name: value}))(name), valid)
       for name, valid in (("kind", "choose_one"), ("question", "Which supplier?"), ("timezone", "America/Phoenix"), ("currency", "USD"),
                           ("horizon_months", 12), ("options", OPTIONS), ("criteria", CRITERIA), ("facts", ()), ("unknowns", ()))},
    "budget.amount": (lambda value: priced_frame(criteria=(CRITERIA[0], criterion("K2", 2, "Within budget", limit=Budget(value, "USD")))), "3000"),
    "budget.currency": (lambda value: priced_frame(criteria=(CRITERIA[0], criterion("K2", 2, "Within budget", limit=Budget("3000", value)))), "USD"),
    "deadline.on": (lambda value: priced_frame(criteria=(*CRITERIA, criterion("K3", 3, "In time", limit=Deadline(value)))), date(2027, 1, 1)),
    "lead-time.days": (lambda value: priced_frame(criteria=(*CRITERIA, criterion("K3", 3, "Fast", limit=LeadTime(value)))), 10),
    **{f"criterion.{name}": ((lambda name: lambda value: priced_frame(criteria=(*CRITERIA, Criterion(**{**CRITERION, name: value}))))(name), valid)
       for name, valid in CRITERION.items()},
    **{f"option.{name}": ((lambda name: lambda value: priced_frame(options=(OPTIONS[0], FrameOption(**{**OPTION, name: value}), OPTIONS[2])))(name), valid)
       for name, valid in OPTION.items()},
    **{f"fact.{name}": ((lambda name: lambda value: priced_frame(facts=(Fact(**{**FACT, name: value}),)))(name), valid) for name, valid in FACT.items()},
    **{f"unknown.{name}": ((lambda name: lambda value: priced_frame(unknowns=(Unknown(**{**UNKNOWN, name: value}),)))(name), valid)
       for name, valid in UNKNOWN.items()},
    **{f"quote-line.{name}": ((lambda name: lambda value: priced_frame(options=(option("O1", "Amber", lines=(O1_LINES[0].model_copy(update={name: value}),
                                                                                                              *O1_LINES[1:])), *OPTIONS[1:])))(name),
                              getattr(O1_LINES[0], name))
       for name in CostComponent.model_fields},
    **{f"tax-rate.{name}": ((lambda name: lambda value: priced_frame(options=(FrameOption("O1", "Amber", "candidate", RATED_LINES,
                                                                                          (TAX.model_copy(update={name: value}),), (EURO_RATE,)),
                                                                              *OPTIONS[1:])))(name), getattr(TAX, name))
       for name in TaxRate.model_fields},
    **{f"exchange-rate.{name}": ((lambda name: lambda value: priced_frame(options=(FrameOption("O1", "Amber", "candidate", RATED_LINES, (TAX,),
                                                                                               (EURO_RATE.model_copy(update={name: value}),)),
                                                                                   *OPTIONS[1:])))(name), getattr(EURO_RATE, name))
       for name in ExchangeRate.model_fields},
}


@pytest.mark.parametrize("field", FRAME_SIZED_FIELDS)
def test_each_frame_row_builds_with_its_valid_value(field):
    """Each row of FRAME_SIZED_FIELDS builds a Frame from its valid value, so a refusal in the sized test comes from the sized
    value."""
    build, valid = FRAME_SIZED_FIELDS[field]
    assert isinstance(build(valid), Frame)


@pytest.mark.parametrize("value", SIZED.values(), ids=SIZED.keys())
@pytest.mark.parametrize("field", FRAME_SIZED_FIELDS)
def test_a_sized_value_in_any_frame_field_is_refused_or_decided(field, value):
    """For each SIZED value in each row of FRAME_SIZED_FIELDS: building raises only InvalidFrame, and decide() on a Frame
    that builds returns a Decision with the Board's hash."""
    try:
        built = FRAME_SIZED_FIELDS[field][0](value)
    except InvalidFrame:
        return
    seats = board([seat("A", built.alternatives), seat("B", tuple(reversed(built.alternatives)))])
    assert decide(built, seats, valuation_date=VALUATION).board_sha256 == board_sha256(seats)


@pytest.mark.parametrize("name", ["/".join(["a"] * 246), "/".join(["a"] * 1000), "America/" + "/".join(["a"] * 300), "a" * 65, "a" * 5000],
                         ids=["parts-246", "parts-1000", "america-parts-300", "text-65", "text-5000"])
def test_a_timezone_of_many_parts_or_over_64_characters_is_refused(name):
    with pytest.raises(InvalidFrame, match="Use an IANA timezone"):
        priced_frame(timezone=name)


@pytest.mark.parametrize("name", ["America/Argentina/Buenos_Aires", "America/Indiana/Indianapolis", "Etc/GMT+5", "Europe/London"])
def test_a_timezone_zoneinfo_loads_is_kept(name):
    assert priced_frame(timezone=name).timezone == name


def test_zoneinfo_sees_only_text_of_at_most_64_characters(monkeypatch):
    """The timezone is checked as text of at most 64 characters before zoneinfo sees it."""
    seen = []

    def spy(key):
        seen.append(key)
        raise frame_module.ZoneInfoNotFoundError(key)

    monkeypatch.setattr(frame_module, "ZoneInfo", spy)
    for value in (Unhashed(), ["UTC"], None, b"UTC", "a" * 65, "/".join(["a"] * 246), "x" + chr(0) + "y"):
        with pytest.raises(InvalidFrame, match="Use an IANA timezone"):
            priced_frame(timezone=value)
    assert seen == []
    with pytest.raises(InvalidFrame, match="Use an IANA timezone"):
        priced_frame(timezone="a" * 64)
    assert seen == ["a" * 64]


@pytest.mark.parametrize("error", [IsADirectoryError(errno.EISDIR, "Is a directory"), PermissionError(errno.EACCES, "Permission denied"),
                                   OSError(errno.ENAMETOOLONG, "File name too long")], ids=["directory", "permission", "name-too-long"])
def test_an_os_error_while_zoneinfo_loads_the_timezone_is_refused(monkeypatch, error):
    """Where the tzdata package is installed (the lock installs it on Windows), zoneinfo tries to open a directory key such as
    "America" as a file and raises an OSError; the Frame refuses the timezone."""
    def raising(key):
        raise error

    monkeypatch.setattr(frame_module, "ZoneInfo", raising)
    with pytest.raises(InvalidFrame, match="Use an IANA timezone"):
        priced_frame(timezone="America")


@pytest.mark.parametrize("error", [OverflowError("too large"), decimal.InvalidOperation(), ValueError("bad"), TypeError("bad")],
                         ids=["overflow", "invalid-operation", "value-error", "type-error"])
@pytest.mark.parametrize("name, build, message", [
    ("money", lambda: Budget("1", "USD"), "Budget"),
    ("_checked", lambda: FrameOption("O1", "Amber", cost_lines=O1_LINES), "O1's quote lines are invalid"),
    ("Option", lambda: FrameOption("O1", "Amber", cost_lines=O1_LINES), "O1's quote lines are invalid"),
], ids=["budget-amount", "line-check", "calculator-option"])
def test_an_arithmetic_value_or_type_error_while_a_budget_or_a_quote_is_checked_is_refused(monkeypatch, error, name, build, message):
    """A Budget checks its amount, and an option its quote lines and the calculator's Option, inside a handler of
    ArithmeticError, ValueError and TypeError: each of these errors, raised by the check in place of money(), _checked() or
    Option(), is refused with InvalidFrame."""
    def failing(*args, **kwargs):
        raise error

    monkeypatch.setattr(frame_module, name, failing)
    with pytest.raises(InvalidFrame, match=message):
        build()


def test_a_currency_that_is_not_text_is_refused_before_it_is_looked_up():
    with pytest.raises(InvalidFrame, match="Budget: Currency has no supported ISO 4217 minor unit"):
        Budget("1", Unhashed())
    with pytest.raises(InvalidFrame, match="currency, which quote lines or a budget require, has a pinned ISO 4217 minor unit"):
        priced_frame(currency=Unhashed())


@pytest.mark.parametrize("value", [("upfront",), Unhashed(), nested(tuple, 1000), {"once": 1}], ids=["tuple", "unhashed", "tuple-depth-1000", "dict"])
@pytest.mark.parametrize("name", ["kind", "frequency", "status", "unit", "label", "amount", "quote_date", "term_months"])
def test_a_quote_line_field_that_is_not_a_plain_value_is_refused_before_it_is_validated(name, value):
    changed = O1_LINES[0].model_copy(update={name: value})
    with pytest.raises(InvalidFrame, match="a line holds a value that is not None, a str, an int, a date or a list of str"):
        FrameOption("O1", "Amber", cost_lines=(changed, *O1_LINES[1:]))


def test_a_tax_rate_naming_a_line_with_a_value_that_is_not_text_is_refused_before_it_is_validated():
    for applies_to in (["o1_upfront", ("o1_installation",)], ["o1_upfront", Unhashed()]):
        with pytest.raises(InvalidFrame, match="a line holds a value that is not None, a str, an int, a date or a list of str"):
            FrameOption("O1", "Amber", cost_lines=O1_LINES, tax_rates=(TAX.model_copy(update={"applies_to": applies_to}),))


def test_quote_and_rate_lines_of_every_kind_of_plain_value_build():
    """None, a str, an int, a date and a list of str, each in a field that holds that type, pass the check and the strict
    validation."""
    monthly = line("o1_support", "Support", "recurring", "19", frequency="monthly", source="quote_o1", term_months=12, start_month=2,
                   quote_date=date(2026, 12, 1), quote_valid_until=date(2027, 1, 31))
    built = FrameOption("O1", "Amber", cost_lines=(*O1_LINES, monthly), tax_rates=(tax("o1_upfront", "o1_support"),))
    assert built.priced and built.quote.cost_components[-1].term_months == 12 and built.quote.tax_rates[0].applies_to == ["o1_upfront", "o1_support"]


@pytest.mark.parametrize("value", TYPED.values(), ids=TYPED.keys())
@pytest.mark.parametrize("field", FRAME_SIZED_FIELDS)
def test_a_typed_value_in_any_frame_field_is_refused_or_decided(field, value):
    """For each TYPED value in each row of FRAME_SIZED_FIELDS: building raises only InvalidFrame, a Frame that builds holds
    only PLAIN values, and decide() on it returns a Decision with the Board's hash."""
    try:
        built = FRAME_SIZED_FIELDS[field][0](value)
    except InvalidFrame:
        return
    assert not_plain(built) == []
    seats = board([seat("A", built.alternatives), seat("B", tuple(reversed(built.alternatives)))])
    assert decide(built, seats, valuation_date=VALUATION).board_sha256 == board_sha256(seats)


@pytest.mark.parametrize("value", [Fraction(1, 2), Fraction(12, 1)], ids=["fraction", "fraction-whole"])
@pytest.mark.parametrize("field", ["quote-line.label", "quote-line.amount", "quote-line.quantity", "tax-rate.label", "tax-rate.percent",
                                   "exchange-rate.label", "exchange-rate.rate"])
def test_a_line_value_whose_serialized_copy_is_text_is_refused(field, value):
    """pydantic serializes a Fraction as text ("1/2", "12"); the option checks the value the line holds, so it refuses it."""
    with pytest.raises(InvalidFrame, match="a line holds a value that is not None, a str, an int, a date or a list of str"):
        FRAME_SIZED_FIELDS[field][0](value)


class Line(CostComponent):
    """A subclass of the quote line that changes nothing."""


def test_an_option_keeps_its_own_validated_copy_of_each_line():
    """The option keeps the lines its strict validation builds: a CostComponent, here where it was given an instance of a
    subclass, holding a str where it was given a subclass of str; and a change to the caller's line after the Frame is
    built does not reach the Frame."""
    upfront = Line.model_validate(vars(O1_LINES[0])).model_copy(update={"label": Text("Upfront")})
    assert type(upfront) is Line and type(upfront.label) is Text
    frame = priced_frame(options=(option("O1", "Amber", lines=(upfront, *O1_LINES[1:])), *OPTIONS[1:]))
    kept = frame.option("O1").cost_lines[0]
    assert kept == O1_LINES[0] and kept is not upfront and type(kept) is CostComponent and type(kept.label) is str
    upfront.amount = "999"
    assert frame.option("O1").cost_lines[0].amount == frame.option("O1").quote.cost_components[0].amount == "1000"


@pytest.mark.parametrize("field", [field for field, (_, valid) in FRAME_SIZED_FIELDS.items() if type(valid) is str])
def test_a_str_subclass_or_enumeration_of_a_valid_text_is_refused_or_held_as_a_str(field):
    """Each row whose valid value is text, given a subclass of str and a str enumeration member equal to that text:
    building raises InvalidFrame, or the built Frame holds only PLAIN values (a quote or rate line holds the str its
    strict validation makes of it)."""
    build, valid = FRAME_SIZED_FIELDS[field]
    for value in lookalikes(valid):
        try:
            built = build(value)
        except InvalidFrame:
            continue
        assert not_plain(built) == []


#: The parts of a Frame, with the prefix of their rows in FRAME_SIZED_FIELDS.
FRAME_PARTS = {Frame: "frame.", Budget: "budget.", Deadline: "deadline.", LeadTime: "lead-time.", Criterion: "criterion.", FrameOption: "option.",
               Fact: "fact.", Unknown: "unknown."}


@pytest.mark.parametrize("part", FRAME_PARTS, ids=lambda part: part.__name__)
def test_each_constructor_argument_of_each_frame_part_has_a_row(part):
    assert {FRAME_PARTS[part] + name for name in inspect.signature(part).parameters} <= set(FRAME_SIZED_FIELDS)
