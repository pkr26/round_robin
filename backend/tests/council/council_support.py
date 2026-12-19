"""Builders and Hypothesis strategies for the Council's decision tests (backend/tests/council). Not a test module: the
tests import it, and it imports no test module (IMPROVEMENT_PLAN 3.7, rule 4)."""

from __future__ import annotations

from collections import deque
from dataclasses import fields, is_dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import enum
from fractions import Fraction
import json
from types import MappingProxyType

from hypothesis import strategies as st

from round_robin.domain.calculator import CostComponent, ExchangeRate, Option, TaxRate
from round_robin.domain.frame import DEFER, Budget, Criterion, Deadline, Frame, FrameOption
from round_robin.deliberation.board import Board, Cell, KnownUnknown, OwnerAttestation, Position, Seat, Verification

VALUATION = date(2026, 12, 10)
VENDORS = ("anthropic", "openai", "google")
LENSES = {"A": "Evidence & numbers", "B": "Risk & execution", "C": "Fit & alternatives", "D": "Customer & people", "E": "Evidence analyst"}
STANDARD = (("upfront", "Upfront", "once"), ("recurring", "Monthly fee", "monthly"), ("installation", "Installation", "once"),
            ("maintenance", "Maintenance", "monthly"), ("tax_delivery", "Tax and delivery", "once"))


def line(identity: str, label: str, kind: str, amount: str | None, *, frequency: str = "once", source: str = "quote_x",
         status: str = "included", **terms) -> CostComponent:
    """One quote line; an included line without an amount is unknown ("Quoted separately")."""
    reason = "Quoted separately" if amount is None and status == "included" else None
    unit = "month" if frequency == "monthly" else "item"
    return CostComponent(id=identity, label=label, kind=kind, amount=amount, currency="USD", frequency=frequency, status=status,
                         unknown_reason=reason, source_ref=source, unit=unit, **terms)


def quote(option: str, source: str, *, dated: dict | None = None, **amounts) -> tuple[CostComponent, ...]:
    """The five standard lines of a quote: an amount, "?" for unknown, or absent for not applicable. ``dated`` adds
    quote terms (quote_valid_until, quote_date) to every line."""
    lines = []
    for kind, label, frequency in STANDARD:
        value = amounts.get(kind)
        status = "not_applicable" if value is None else "included"
        lines.append(line(f"{option.lower()}_{kind}", label, kind, None if value in (None, "?") else value, frequency=frequency, source=source,
                          status=status, **(dated or {})))
    return tuple(lines)


def option(identity: str, label: str | None = None, *, baseline: bool = False, lines: tuple = ()) -> FrameOption:
    return FrameOption(identity, label or f"Option {identity}", "baseline" if baseline else "candidate", lines)


def criterion(identity: str, rank: int, label: str | None = None, *, must: bool = True, limit=None) -> Criterion:
    return Criterion(identity, label or f"Criterion {identity}", rank, must, limit)


def make_frame(options, criteria=(), *, kind="choose_one", unknowns=(), currency=None, horizon=None) -> Frame:
    priced = any(item.priced for item in options) or any(isinstance(item.limit, Budget) for item in criteria)
    return Frame(kind, "Which option should we choose?", tuple(options), "America/Phoenix", tuple(criteria), unknowns=tuple(unknowns),
                 currency=currency or ("USD" if priced else None), horizon_months=horizon or (12 if priced else None))


def seat(letter: str, ranking, *, statement: str | None = None, duty: str = "seat", vendor: str = "anthropic", lean=(), decisive=(),
         peers=()) -> Seat:
    position = None if ranking is None else Position(tuple(ranking), lean, f"Seat {letter} ranks {ranking[0]} first." if statement is None else statement,
                                                     tuple(decisive))
    return Seat(letter, LENSES.get(letter, f"Lens {letter}"), vendor, "model-x", duty, tuple(peers), position)


def reading(letter: str, option_id: str, criterion_id: str, verdict: str, *, evidence: str = "verified", party: str | None = None,
            handles: tuple[str, ...] | None = None) -> Cell:
    """A seat's reading of a cell; by default verified evidence from the option's own party."""
    party = {"owner": "owner", "calculation": "neutral"}.get(evidence, party if party is not None else option_id)
    cited = handles if handles is not None else (() if evidence == "unverified" else ("E1",))
    return Cell(letter, option_id, criterion_id, verdict, f"{letter} reads {option_id}/{criterion_id} as {verdict}", cited, evidence, party)


def agree(letters: str, option_id: str, criterion_id: str, verdict: str, **kw) -> tuple[Cell, ...]:
    return tuple(reading(letter, option_id, criterion_id, verdict, **kw) for letter in letters)


def board(seats, cells=(), *, verifications=(), attestations=(), unknowns=()) -> Board:
    return Board(tuple(seats), tuple(cells), tuple(verifications), tuple(attestations), tuple(unknowns))


def attest(option_id: str, criterion_id: str, verdict: str = "pass", valid_until: date | None = None) -> OwnerAttestation:
    return OwnerAttestation(option_id, criterion_id, verdict, f"Owner: {option_id} {verdict} {criterion_id}", valid_until)


#: The day the plan's label-printer example is valued on.
LABEL_PRINTER_DAY = date(2026, 11, 2)


def label_printer(budget_verdict: str | None = None) -> tuple[Frame, Board]:
    """IMPROVEMENT_PLAN 2.13: Supplier A (O1) cannot meet the 15 December deadline by its own terms; Supplier B's (O2)
    installation is quoted separately; the status quo (O3) is the baseline. The owner attests that Supplier B is installed
    in time and, with ``budget_verdict``, gives that verdict on Supplier B's budget (K2)."""
    a = (line("a_printer", "Printer", "upfront", "1600", source="quote_a"), line("a_support", "Support", "recurring", "19", frequency="monthly", source="quote_a"),
         *(line(f"a_{kind}", kind, kind, None, status="not_applicable", source="quote_a") for kind in ("installation", "maintenance", "tax_delivery")))
    b = (line("b_printer", "Printer", "upfront", "1860", source="quote_b"), line("b_installation", "Installation", "installation", None, source="quote_b"),
         *(line(f"b_{kind}", kind, kind, None, status="not_applicable", source="quote_b") for kind in ("recurring", "maintenance", "tax_delivery")))
    criteria = (criterion("K1", 1, "Installed by 15 December", limit=Deadline(date(2026, 12, 15))),
                criterion("K2", 2, "Total at most USD 2,500", limit=Budget("2500", "USD")))
    frame = make_frame([option("O1", "Supplier A", lines=a), option("O2", "Supplier B", lines=b), option("O3", "Keep the current printer", baseline=True)],
                       criteria)
    seats = [seat("A", ("O2", "O1", DEFER, "O3"), vendor="anthropic"), seat("B", ("O2", DEFER, "O1", "O3"), vendor="google"),
             seat("C", ("O2", "O1", DEFER, "O3"), vendor="openai")]
    # Risk's verified quote E5 from A's own terms ("dispatch within 6-8 weeks of order"); both others conceded, citing it.
    cells = agree("ABC", "O1", "K1", "fail", handles=("E5",), party="O1")
    attestations = [attest("O2", "K1", "pass"), *([attest("O2", "K2", budget_verdict)] if budget_verdict else [])]
    return frame, board(seats, cells, attestations=attestations)


# --- Hypothesis strategies --------------------------------------------------------------------------------------------

READING_VERDICTS = ("pass", "pass", "fail", "fail", "fail", "not_applicable", "unknown")
#: The owner's verdict on a candidate's budget in budget_meetings: none, a pass (three times as often), not applicable or a
#: fail.
BUDGET_VERDICTS = (None, "pass", "pass", "pass", "not_applicable", "fail")
EVIDENCE_KINDS = ("verified", "verified", "verified", "owner", "calculation", "unverified")
READINGS = ("pass", "fail", "not_applicable")
OUTCOMES = ("upheld", "rejected", "cannot_tell")
AMOUNTS = ("0", "400", "900", "1500", "2600", "123.45", "?", None)
#: Monthly amounts small enough that a year of them often fits a budget, and one-time amounts that often do.
MONTHLY_AMOUNTS = ("0", "19", "40", "123.45", "?", None)
FITTING_AMOUNTS = ("0", "400", "900", "1500", "123.45", "?", None)
CAPS = ("1000", "2500", "4000", "2999.99")
#: How a priced option's quote is dated: undated (current for 30 days from the valuation date, the run's start here),
#: valid through a later day, expired, or dated so long ago that it is past its freshness window.
DATINGS = (None, None, {"quote_valid_until": VALUATION + timedelta(days=20)}, {"quote_valid_until": VALUATION - timedelta(days=5)},
           {"quote_date": VALUATION - timedelta(days=40)})
#: The rate at which a line quoted in euros counts in the Frame's US dollars, stated before the valuation date.
EURO_RATE = ExchangeRate(id="rate_eur_usd", label="EUR to USD", from_currency="EUR", to_currency="USD", rate="1.1",
                         rate_date=VALUATION - timedelta(days=3), source_ref="rate_page")


@st.composite
def frames(draw, *, max_options: int = 4, max_criteria: int = 3, must: bool | None = None) -> Frame:
    count = draw(st.integers(2, max_options))
    identities = [f"O{index}" for index in range(1, count + 1)]
    baseline = draw(st.sampled_from(identities))
    criteria_count = draw(st.integers(1 if must else 0, max_criteria))
    ranks = draw(st.permutations(range(1, criteria_count + 1)))
    criteria = [criterion(f"K{index}", ranks[index - 1], must=draw(st.booleans()) if must is None else must) for index in range(1, criteria_count + 1)]
    return make_frame([option(identity, baseline=identity == baseline) for identity in identities], criteria)


@st.composite
def leans(draw, alternatives) -> dict:
    weights = draw(st.lists(st.integers(0, 9), min_size=len(alternatives), max_size=len(alternatives)))
    total = sum(weights)
    if not total or draw(st.booleans()):
        return {}
    return {alternative: str((Decimal(weight) / total).quantize(Decimal("0.0001"))) for alternative, weight in zip(alternatives, weights)}


@st.composite
def seats_for(draw, frame: Frame, letters: str, *, advocates: bool = True, missing: bool = True) -> list[Seat]:
    cells = [(option_id, criterion_id) for option_id in frame.option_ids for criterion_id in frame.criterion_ids]
    found = []
    for letter in letters:
        ranking = None if missing and draw(st.integers(0, 11)) == 0 else draw(st.permutations(frame.alternatives))
        decisive = draw(st.lists(st.sampled_from(cells), max_size=2, unique=True)) if cells else []
        found.append(seat(letter, ranking, duty="advocate" if advocates and draw(st.integers(0, 9)) == 0 else "seat",
                          vendor=draw(st.sampled_from(VENDORS)), lean=draw(leans(frame.alternatives)), decisive=decisive))
    return found


@st.composite
def claims(draw, frame: Frame, letters: str, *, max_claims: int = 7) -> list[Cell]:
    """Cells made by claims that several seats may share, so agreement and contest are frequent. A claim cites a document
    (E1) or the option's own quote, on any criterion, the budget included."""
    if not frame.criteria:
        return []
    cells, taken = [], set()
    for _ in range(draw(st.integers(0, max_claims))):
        option_id, criterion_id = draw(st.sampled_from(frame.option_ids)), draw(st.sampled_from(frame.criterion_ids))
        verdict, evidence = draw(st.sampled_from(READING_VERDICTS)), draw(st.sampled_from(EVIDENCE_KINDS))
        party = draw(st.sampled_from((option_id, option_id, option_id, "neutral", "unbound", *frame.option_ids)))
        handles = draw(st.sampled_from((("E1",), ("E1",), (f"quote_{option_id.lower()}",))))
        for letter in draw(st.lists(st.sampled_from(letters), min_size=1, unique=True)):
            if (letter, option_id, criterion_id) not in taken:
                taken.add((letter, option_id, criterion_id))
                cells.append(reading(letter, option_id, criterion_id, verdict, evidence=evidence, party=party,
                                     handles=None if evidence == "unverified" else handles))
    return cells


@st.composite
def extras(draw, frame: Frame, letters: str, cells: list[Cell]) -> tuple[list, list, list]:
    """Up to three uninvolved verifications, up to four owner attestations (any verdict, some with a valid-through date) and
    up to two known unknowns. Verifications and attestations fall on any cell, more often on the cells the seats read."""
    keys = [*sorted({(cell.option, cell.criterion) for cell in cells}), *((option_id, criterion_id) for option_id in frame.option_ids
                                                                          for criterion_id in frame.criterion_ids)]
    verifications, attestations = [], []
    if keys:
        for key in draw(st.lists(st.sampled_from(keys), max_size=3, unique=True)):
            verifications.append(Verification(*key, draw(st.sampled_from(READINGS)), draw(st.sampled_from(OUTCOMES))))
        for key in draw(st.lists(st.sampled_from(keys), max_size=4, unique=True)):
            until = draw(st.one_of(st.none(), st.integers(-5, 30).map(lambda days: VALUATION + timedelta(days=days))))
            attestations.append(attest(*key, draw(st.sampled_from(READINGS)), until))
    unknowns = [KnownUnknown(f"N{index}", f"Unknown {index}: lead time not confirmed", draw(st.sampled_from(letters)),
                             draw(st.sampled_from((None, *frame.option_ids)))) for index in range(draw(st.integers(0, 2)))]
    return verifications, attestations, unknowns


@st.composite
def meetings(draw, *, max_options: int = 4, max_criteria: int = 3, letters: str | None = None, must: bool | None = None, extras_too: bool = True,
             advocates: bool = True, missing: bool = True) -> tuple[Frame, Board]:
    """A Frame and a final Board: random rankings, leans, shared claims and, with ``extras_too``, verifications, owner
    attestations and known unknowns."""
    frame = draw(frames(max_options=max_options, max_criteria=max_criteria, must=must))
    letters = letters or "ABCDE"[:draw(st.integers(1, 4))]
    seats = draw(seats_for(frame, letters, advocates=advocates, missing=missing))
    cells = draw(claims(frame, letters))
    verifications, attestations, unknowns = draw(extras(frame, letters, cells)) if extras_too else ([], [], [])
    return frame, board(seats, cells, verifications=verifications, attestations=attestations, unknowns=unknowns)


@st.composite
def priced_option(draw, item: FrameOption, *, once: tuple = AMOUNTS, monthly: tuple = AMOUNTS) -> FrameOption:
    """The candidate with a quote: amounts with cents, unknown ("?") or missing (None) lines, sometimes a fractional quantity
    on a one-time line, sometimes a tax rate on some lines and, one time in six, one line quoted in euros, with EURO_RATE
    two times in three and otherwise with no rate, which the calculator refuses; dated as one of DATINGS. ``once`` and
    ``monthly`` hold the amounts of the one-time and the monthly lines."""
    values = {kind: draw(st.sampled_from(monthly if frequency == "monthly" else once)) for kind, _, frequency in STANDARD}
    lines = list(quote(item.id, f"quote_{item.id.lower()}", dated=draw(st.sampled_from(DATINGS)), **values))
    index = draw(st.integers(0, len(lines) - 1))
    if lines[index].frequency == "once" and lines[index].status != "not_applicable" and draw(st.booleans()):
        lines[index] = lines[index].model_copy(update={"quantity": draw(st.sampled_from(("0.25", "1.5", "3")))})
    taxable = [part.id for part in lines if part.status != "not_applicable"]
    taxes, rates = (), ()
    if taxable and draw(st.booleans()):
        taxes = (TaxRate(id=f"tax_{item.id.lower()}", label="Sales tax", percent=draw(st.sampled_from(("7", "8.25", "20"))),
                         applies_to=draw(st.lists(st.sampled_from(taxable), min_size=1, unique=True)), rate_date=VALUATION - timedelta(days=3),
                         source_ref=f"quote_{item.id.lower()}"),)
    if taxable and draw(st.integers(0, 5)) == 0:
        euro = draw(st.sampled_from(taxable))
        lines = [part.model_copy(update={"currency": "EUR"}) if part.id == euro else part for part in lines]
        rates = (EURO_RATE,) if draw(st.integers(0, 2)) else ()
    return FrameOption(item.id, item.label, item.role, tuple(lines), taxes, rates)


@st.composite
def priced_meetings(draw, *, letters: str = "ABC") -> tuple[Frame, Board]:
    """A meeting whose candidates carry quotes against a budget that is a must-have or a preference. The priced Frame is
    built first, so the seats' claims and the extras can fall on any criterion, the budget included."""
    base = draw(frames(max_options=3, max_criteria=2))
    options = [item if item.role == "baseline" else draw(priced_option(item)) for item in base.options]
    budget = criterion(f"K{len(base.criteria) + 1}", len(base.criteria) + 1, "Within budget", must=draw(st.booleans()),
                       limit=Budget(draw(st.sampled_from(CAPS)), "USD"))
    frame = make_frame(options, (*base.criteria, budget))
    seats = draw(seats_for(frame, letters, advocates=False, missing=False))
    cells = draw(claims(frame, letters))
    verifications, attestations, unknowns = draw(extras(frame, letters, cells))
    return frame, board(seats, cells, verifications=verifications, attestations=attestations, unknowns=unknowns)


@st.composite
def budget_option(draw, item: FrameOption) -> FrameOption:
    """A priced_option whose lines often fit a budget and in which, three times in four, one more included line has an
    unknown amount (when it has a priced one to change), so that its budget is often open with a threshold."""
    priced = draw(priced_option(item, once=FITTING_AMOUNTS, monthly=MONTHLY_AMOUNTS))
    known = [part.id for part in priced.cost_lines if part.status == "included" and part.amount is not None]
    if not known or draw(st.integers(0, 3)) == 0:
        return priced
    unknown = draw(st.sampled_from(known))
    lines = tuple(part.model_copy(update={"amount": None, "unknown_reason": "Quoted separately"}) if part.id == unknown else part
                  for part in priced.cost_lines)
    return replace(priced, cost_lines=lines)


@st.composite
def budget_meetings(draw) -> tuple[Frame, Board]:
    """Two priced candidates (Amber, O1, and Cobalt, O2, from budget_option) and an unpriced baseline; a must-have other
    than the budget, and the budget, a must-have four times in five; three seats with random rankings, readings and
    extras; and for each candidate the owner's verdict on its budget, drawn from BUDGET_VERDICTS in place of any the extras
    gave."""
    options = [draw(budget_option(option("O1", "Amber Supply"))), draw(budget_option(option("O2", "Cobalt Systems"))), option("O3", "Keep", baseline=True)]
    budget = criterion("K2", 2, "Within budget", must=draw(st.integers(0, 4)) > 0, limit=Budget(draw(st.sampled_from(CAPS)), "USD"))
    frame = make_frame(options, (criterion("K1", 1, "Prints labels"), budget))
    seats = draw(seats_for(frame, "ABC", advocates=False, missing=False))
    cells = draw(claims(frame, "ABC"))
    verifications, extra, unknowns = draw(extras(frame, "ABC", cells))
    verdicts = {option_id: draw(st.sampled_from(BUDGET_VERDICTS)) for option_id in ("O1", "O2")}
    attestations = [*(item for item in extra if item.criterion != "K2" or item.option not in verdicts),
                    *(attest(option_id, "K2", verdict) for option_id, verdict in verdicts.items() if verdict is not None)]
    return frame, board(seats, cells, verifications=verifications, attestations=attestations, unknowns=unknowns)


@st.composite
def ready_meetings(draw) -> tuple[Frame, Board]:
    """A meeting whose choice is often ready: Amber (O1) has a current quote with at most one open line (a charge or a
    discount whose amount is unknown), the owner attests its must-have and its budget (as met or as not applicable), and
    seats A and B rank it first. Cobalt (O2) has a random quote and sometimes owner verdicts on its cells; the baseline is
    unpriced and attested. The budget is a must-have three times in four."""
    current = {"quote_valid_until": VALUATION + timedelta(days=20)}
    values = {kind: draw(st.sampled_from(("0", "19", "40") if frequency == "monthly" else ("0", "123.45", "400", "900")))
              for kind, _, frequency in STANDARD}
    lines = list(quote("O1", "quote_o1", dated=current, **values))
    shape = draw(st.sampled_from(("complete", "charge", "charge", "discount")))
    if shape == "charge":
        index = draw(st.integers(0, len(lines) - 1))
        lines[index] = lines[index].model_copy(update={"amount": None, "unknown_reason": "Quoted separately"})
    elif shape == "discount":
        lines.append(line("o1_discount", "Loyalty discount", "discount", None, source="quote_o1", **current))
    cobalt = draw(priced_option(option("O2", "Cobalt Systems"), monthly=MONTHLY_AMOUNTS))
    budget = criterion("K2", 2, "Within budget", must=draw(st.integers(0, 3)) > 0, limit=Budget(draw(st.sampled_from(CAPS)), "USD"))
    frame = make_frame([option("O1", "Amber Supply", lines=tuple(lines)), cobalt, option("O3", "Keep", baseline=True)],
                       (criterion("K1", 1, "Prints labels"), budget))
    others = [alternative for alternative in frame.alternatives if alternative != "O1"]
    seats = [seat("A", ("O1", *draw(st.permutations(others)))), seat("B", ("O1", *draw(st.permutations(others)))),
             seat("C", draw(st.permutations(frame.alternatives)))]
    attestations = [attest("O1", "K1"), attest("O1", "K2", draw(st.sampled_from(("pass", "not_applicable")))), attest("O3", "K1"), attest("O3", "K2")]
    for key in ("K1", "K2"):
        verdict = draw(st.sampled_from((None, None, "pass", "not_applicable", "fail")))
        if verdict is not None:
            attestations.append(attest("O2", key, verdict))
    return frame, board(seats, attestations=attestations)

# --- Hostile values ---------------------------------------------------------------------------------------------------

#: A lone surrogate as JSON brings one: json.loads keeps an escaped surrogate that has no partner.
LONE_SURROGATE = json.loads('"x \\ud800 y"')
#: Text the Frame and the Board refuse: a lone high surrogate, a lone low one, the two code points of a surrogate pair as two
#: characters, and NUL. Built with json.loads and chr(), so this file holds no surrogate code point and no NUL.
UNSTORABLE_VALUES = (LONE_SURROGATE, "x" + chr(0xDFFF) + "y", chr(0xD83D) + chr(0xDE00), "x" + chr(0) + "y")
UNSTORABLE_IDS = ("lone-high", "lone-low", "two-code-points", "nul")
#: Accented letters, letters of other scripts, currency signs, an emoji, a dash and curly quotes.
KEPT = "Coût ₹ ₦ ź ș λ 中 😀 — “quoted”"


class Named:
    """An object that is not text but whose str() is the text it was given, such as an option ID."""

    def __init__(self, text: str) -> None:
        self.text = text

    def __str__(self) -> str:
        return self.text

    def __repr__(self) -> str:
        return f"Named({self.text!r})"


#: Text over every code point, NUL and the surrogates included (Hypothesis's default text leaves the surrogates out).
ANY_TEXT = st.text(st.characters(exclude_categories=()), max_size=8)
#: Text with a NUL character or a surrogate code point among any other characters.
UNSTORABLE_TEXT = st.builds(lambda before, character, after: before + character + after, ANY_TEXT,
                            st.one_of(st.characters(categories=("Cs",)), st.just(chr(0))), ANY_TEXT)
#: Text of every code point but the surrogates and NUL: the characters the Frame and the Board accept.
STORABLE_TEXT = st.text(st.characters(exclude_categories=("Cs",), exclude_characters=chr(0)), max_size=40)
#: Hostile values: text over every code point, text with a NUL character or a surrogate code point, None, integers,
#: booleans, floats, bytes, lists, dicts, dates, decimals with NaN and the infinities, and Named objects.
HOSTILE = st.one_of(ANY_TEXT, ANY_TEXT, ANY_TEXT, ANY_TEXT, UNSTORABLE_TEXT, st.none(), st.integers(-2, 2), st.booleans(), st.floats(),
                    st.binary(max_size=3), st.lists(st.text(max_size=2), max_size=2), st.dictionaries(st.text(max_size=2), st.text(max_size=2), max_size=1),
                    st.dates(), st.decimals(allow_nan=True, allow_infinity=True), st.builds(Named, st.sampled_from(("O1", "K1", "A", "owner", "DEFER"))))


def swapped_fields(names) -> st.SearchStrategy:
    """No field, one field, or now and then two of ``names``, to swap for HOSTILE values."""
    one = st.builds(lambda name: [name], st.sampled_from(sorted(names)))
    return st.one_of(st.just([]), one, one, st.lists(st.sampled_from(sorted(names)), min_size=2, max_size=2, unique=True))


class Unhashed:
    """An object that fails the test when it is hashed: the parts must check a value's type before they hash it."""

    def __hash__(self) -> int:
        raise AssertionError("hashed before its type was checked")


def nested(kind: type, depth: int) -> object:
    """A list, tuple or dict nested ``depth`` levels deep."""
    value = kind()
    for _ in range(depth):
        value = {"k": value} if kind is dict else kind([value])
    return value


#: Values at the extremes of size and structure: text past each text limit, text of many "/"-separated parts, numbers with
#: thousands of digits or an exponent of plus or minus 999,999,999, values nested 1,000 deep, a long tuple and an object that
#: must not be hashed.
SIZED = {
    "text-65": "a" * 65, "text-121": "a" * 121, "text-501": "a" * 501, "text-2001": "a" * 2001, "text-4001": "a" * 4001,
    "text-100000": "a" * 100_000, "blank-4001": " " * 4001, "parts-32": "/".join(["a"] * 32), "parts-246": "/".join(["a"] * 246),
    "parts-1000": "/".join(["a"] * 1000), "dotdot-300": "../" * 300, "int-5000-digits": 10**5000, "negative-int-5000-digits": -(10**5000),
    "decimal-huge-exponent": Decimal("1E+999999999"), "decimal-tiny-exponent": Decimal("1E-999999999"),
    "decimal-100000-digits": Decimal("0." + "3" * 100_000), "list-depth-1000": nested(list, 1000), "dict-depth-1000": nested(dict, 1000),
    "tuple-depth-1000": nested(tuple, 1000), "tuple-100000": ("O1",) * 100_000, "unhashed": Unhashed(),
}


class Text(str):
    """A subclass of str that changes nothing."""


class Letter(str, enum.Enum):
    """An enumeration whose members are text."""

    O1 = "O1"


class Count(enum.IntEnum):
    """An enumeration whose members are whole numbers."""

    TWELVE = 12


class Amount(Decimal):
    """A subclass of Decimal that changes nothing."""


def self_referential() -> list:
    """A list that holds itself."""
    value: list = []
    value.append(value)
    return value


#: Values of many types and shapes: numbers (int, bool, float, complex, Fraction, an int enumeration, Decimal with NaN, sNaN,
#: an infinity and -0, and a subclass of Decimal); decimal tuples and lists, some whose exponent, digit or sign does not fit a
#: machine integer, among them lists as json.loads gives them; a JSON document; text that writes a number in an unusual form,
#: NaN, sNaN or an infinity; a subclass of str, a str enumeration member and a Named object; bytes, bytearray and memoryview;
#: dates, a datetime, a time and a timedelta; containers, including empty single-use iterators and a list that holds itself;
#: and other objects. Together they hold a value of each type the builtins module names, besides its exceptions, for which one
#: exception stands.
TYPED = {
    "int-0": 0, "int-2": 2, "int-negative": -1, "bool": True, "float": 0.5, "float-nan": float("nan"), "float-infinity": float("inf"),
    "float-negative-zero": -0.0, "complex": complex(0.5, 0), "fraction": Fraction(1, 2), "fraction-whole": Fraction(12, 1), "int-enum": Count.TWELVE,
    "decimal": Decimal("0.5"), "decimal-nan": Decimal("NaN"), "decimal-snan": Decimal("sNaN"), "decimal-infinity": Decimal("Infinity"),
    "decimal-negative-zero": Decimal("-0"), "decimal-tuple": (0, (5,), -1), "decimal-list": [0, [5], -1],
    "decimal-tuple-exponent-2**63": (0, (1,), 2**63), "decimal-tuple-exponent-below--2**63": (0, (1,), -2**63 - 1),
    "decimal-list-exponent-10**30": json.loads("[0, [1], 1000000000000000000000000000000]"), "decimal-tuple-digit-2**64": (0, (2**64,), 0),
    "decimal-tuple-sign-2**64": (2**64, (1,), 0), "decimal-tuple-infinity": (0, (), "F"), "decimal-tuple-nan": (0, (), "n"),
    "text-exponent-2**63": "1E+9223372036854775808", "text-snan": "sNaN", "text-underscore": "0_5", "text-arabic-indic-digits": "\u0660.\u0665",
    "text-spaces": " 0.5 ", "str-subclass": Text("O1"), "str-enum": Letter.O1, "named": Named("O1"), "bytes": b"O1", "bytearray": bytearray(b"O1"),
    "memoryview": memoryview(b"O1"), "date-min": date.min, "date-max": date.max, "datetime": datetime(2026, 12, 10, 12, 0), "time": time(12, 0),
    "timedelta": timedelta(days=1), "tuple-empty": (), "list-empty": [], "dict-empty": {}, "set": {"O1"}, "frozenset": frozenset({"O1"}),
    "range": range(2), "deque": deque(["O1"]), "mapping-proxy": MappingProxyType({"O1": "1"}), "dict-keys": {"O1": "1"}.keys(),
    "pairs-list": [("O1", "1")], "self-referential-list": self_referential(), "generator-empty": (item for item in ()), "iterator-empty": iter(()),
    "none": None, "ellipsis": Ellipsis, "object": object(), "type": int, "function": len,
    "decimal-subclass": Amount("0.5"), "decimal-list-exponent-2**63": json.loads("[0, [1], 9223372036854775808]"),
    "decimal-list-exponent--2**63": json.loads("[0, [1], -9223372036854775808]"),
    "decimal-list-exponent--10**30": json.loads("[1, [1], -1000000000000000000000000000000]"),
    "json-document": json.loads('{"O1": [0.5, {"K1": null}], "O2": [true, "1"]}'), "text-nan": "NaN", "text-negative-infinity": "-Infinity",
    "text-snan-payload": "-sNaN123", "classmethod": classmethod(len), "enumerate-empty": enumerate(()), "filter-empty": filter(None, ()),
    "map-empty": map(str, ()), "property": property(), "reversed-empty": reversed(()), "slice": slice(1), "staticmethod": staticmethod(len),
    "super": super(int, 1), "zip-empty": zip(), "not-implemented": NotImplemented, "exception": ValueError("O1"),
}


#: The types of the values a built Frame or Board holds, besides its parts, its quote lines and the tuples, lists and dicts
#: that hold them.
PLAIN = (str, int, bool, date, Decimal, type(None))


def not_plain(value: object, path: str = "") -> list[str]:
    """The path and type of each value held in ``value`` (a Frame, a Board or a part of one, walked through its fields,
    tuples, lists, dicts and quote lines) whose type is not exactly one of PLAIN."""
    if type(value) in PLAIN:
        return []
    if isinstance(value, (tuple, list)):
        return [found for index, item in enumerate(value) for found in not_plain(item, f"{path}[{index}]")]
    if type(value) is dict:
        return [found for key, item in value.items() for found in (*not_plain(key, f"{path} key"), *not_plain(item, f"{path}[{key!r}]"))]
    if is_dataclass(value) and not isinstance(value, type):
        return [found for item in fields(value) for found in not_plain(getattr(value, item.name), f"{path}.{item.name}")]
    if type(value) in (CostComponent, TaxRate, ExchangeRate, Option):
        return [found for name, item in vars(value).items() for found in not_plain(item, f"{path}.{name}")]
    return [f"{path}: {type(value).__name__}"]


def lookalikes(text: str) -> tuple:
    """A subclass of str and a str enumeration member, each equal to ``text``."""
    return Text(text), enum.Enum("Words", {"VALUE": text}, type=str).VALUE
