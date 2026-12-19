"""The Board's rules and cell aggregation (deliberation/board.py; IMPROVEMENT_PLAN 2.6 and 2.7; redesign note section 4)."""

from __future__ import annotations

import builtins
from dataclasses import is_dataclass
from datetime import date, datetime
import decimal
import inspect
from decimal import ROUND_DOWN, Context, Decimal, Inexact, localcontext
from fractions import Fraction
import json

from hypothesis import HealthCheck, event, given, settings, strategies as st
import pytest

import round_robin.decision.readiness as readiness_module
from round_robin.deliberation import board as board_module, decide as decide_module, eliminate as eliminate_module, vote as vote_module
from round_robin.deliberation.board import (BUDGET_SET_ASIDE, Aggregate, Board, Cell, InvalidBoard, KnownUnknown, OwnerAttestation, Position, Seat,
                                            Verification, aggregate, board_sha256, canonical, check_board, lean_ranges, seats_phrase, set_aside)
from round_robin.deliberation.decide import Change, Crux, Decision, Dissent, decide
from round_robin.deliberation.eliminate import CostCheck, Elimination
import round_robin.domain.frame as frame_module
from round_robin.domain.frame import (DEFER, Budget, Criterion, Deadline, Fact, Frame, FrameOption, InvalidFrame, LeadTime, Unknown,
                                      frame_from_brief, storable)
from round_robin.schemas.briefs import DraftBrief

from backend.tests.council.council_support import (HOSTILE, KEPT, LONE_SURROGATE, SIZED, STORABLE_TEXT, TYPED, UNSTORABLE_IDS, UNSTORABLE_VALUES,
                                                   VALUATION, Amount, Count, Named, Text, Unhashed, attest, board, criterion, lookalikes,
                                                   make_frame, not_plain, option, quote, reading, seat, swapped_fields)

FRAME = make_frame([option("O1"), option("O2"), option("O3", baseline=True)], [criterion("K1", 1), criterion("K2", 2, must=False)])
RANKING = ("O1", "O2", "O3", DEFER)


def test_a_lean_is_normalized_within_its_tolerance():
    position = Position(RANKING, {"O1": "0.50", "O2": "0.30", "O3": "0.19"})
    assert position.p_best == (("O1", Decimal("0.5051")), ("O2", Decimal("0.3030")), ("O3", Decimal("0.1919")))
    assert Position(RANKING, (("O2", Decimal("0.5")), ("O1", "0.49"))).p_best == (("O1", Decimal("0.4949")), ("O2", Decimal("0.5051")))
    assert Position(RANKING, (("O1", 1),)).p_best == (("O1", Decimal("1")),)
    assert Position(RANKING).p_best == () and Position(RANKING, decisive=(("O2", "K1"), ("O1", "K1"), ("O1", "K1"))).decisive == (("O1", "K1"), ("O2", "K1"))


@pytest.mark.parametrize("build, message", [
    (lambda: Position(["O1", DEFER]), "tuple of alternatives"),
    (lambda: Position(("O1", "O1", DEFER)), "strict and ranks DEFER"),
    (lambda: Position(("O1", "O2")), "strict and ranks DEFER"),
    (lambda: Position(RANKING, {"O1": "lots"}), "decimal numbers"),
    (lambda: Position(RANKING, None), "a mapping, or a tuple of \\(alternative, value\\) pairs"),
    (lambda: Position(RANKING, {"O1": 0.5, "O2": "0.5"}), "decimal numbers"),
    (lambda: Position(RANKING, (("O1", "0.5"), ("O1", "0.5"))), "each alternative once"),
    (lambda: Position(RANKING, {"O1": "1.5"}), "a decimal from 0 to 1"),
    (lambda: Position(RANKING, {"O1": "NaN"}), "a decimal from 0 to 1"),
    (lambda: Position(RANKING, {"O1": "0.5", "O2": "0.47"}), "sum to 1 within 0.02"),
    (lambda: Position(RANKING, statement="x" * 2001), "statement"),
    (lambda: Position(RANKING, decisive=[("O1", "K1")]), "Decisive cells"),
    (lambda: Position(RANKING, decisive=(("O1", 1),)), "Decisive cells"),
    (lambda: Seat("a", "Lens"), "one capital letter"),
    (lambda: Seat("A", " "), "lens must be nonblank text"),
    (lambda: Seat("A", "Lens", vendor=None), "vendor"),
    (lambda: Seat("A", "Lens", model="m" * 121), "model"),
    (lambda: Seat("A", "Lens", duty="chair"), "seat or advocate"),
    (lambda: Seat("A", "Lens", peer_order=("b",)), "peer order"),
    (lambda: Seat("A", "Lens", position=RANKING), "Position or None"),
    (lambda: Cell("A", 1, "K1", "pass"), "names an option"),
    (lambda: Cell("A", "O1", "K1", "maybe"), "names an option"),
    (lambda: Cell("A", "O1", "K1", "pass", reason=None), "reason"),
    (lambda: Cell("A", "O1", "K1", "pass", handles=["E1"]), "handles are a tuple"),
    (lambda: Cell("A", "O1", "K1", "pass", handles=("1E",)), "handles are a tuple"),
    (lambda: Cell("A", "O1", "K1", "pass", evidence="rumour", handles=("E1",)), "verified, calculation, owner or unverified"),
    (lambda: Cell("A", "O1", "K1", "pass", evidence="verified"), "only unverified cites nothing"),
    (lambda: Cell("A", "O1", "K1", "pass", handles=("E1",), evidence="owner", party="O1"), "belongs to the owner"),
    (lambda: Cell("A", "O1", "K1", "pass", handles=("E1",), evidence="calculation", party="owner"), "belongs to the owner"),
    (lambda: Cell("A", "O1", "K1", "pass", party=None), "belongs to the owner"),
    (lambda: Verification("O1", "K1", "unknown", "upheld"), "rules on a pass"),
    (lambda: Verification("O1", "K1", "fail", "supported"), "rules on a pass"),
    (lambda: OwnerAttestation("O1", "K1", "unknown"), "attests pass, fail or not_applicable"),
    (lambda: OwnerAttestation("O1", "K1", "pass", valid_until=datetime(2026, 1, 1)), "calendar date"),
    (lambda: KnownUnknown("1x", "Rent", "A"), "short name"),
    (lambda: KnownUnknown("N1", " ", "A"), "Known unknown N1"),
    (lambda: KnownUnknown("N1", "Rent", "a"), "one capital letter"),
    (lambda: Board([seat("A", RANKING)]), "seats are a tuple of Seat"),
    (lambda: board([seat("A", RANKING), seat("A", RANKING)]), "one seat for each letter"),
    (lambda: board([seat("A", RANKING)], [reading("A", "O1", "K1", "pass"), reading("A", "O1", "K1", "fail")]), "one cell for each"),
    (lambda: board([seat("A", RANKING)], verifications=[Verification("O1", "K1", "fail", "upheld")] * 2), "one verification"),
    (lambda: board([seat("A", RANKING)], attestations=[attest("O1", "K1")] * 2), "one attestation"),
    (lambda: board([seat("A", RANKING)], unknowns=[KnownUnknown("N1", "x", "A")] * 2), "one known unknown"),
    (lambda: board([seat("A", RANKING)], [reading("B", "O1", "K1", "pass")]), "belongs to a seat"),
    (lambda: board([seat("A", RANKING)], unknowns=[KnownUnknown("N1", "x", "B")]), "belongs to a seat"),
])
def test_a_board_part_that_breaks_a_rule_is_refused(build, message):
    with pytest.raises(InvalidBoard, match=message):
        build()


@pytest.mark.parametrize("meeting, message", [
    (board([seat("A", ("O1", "O2", DEFER))]), "rank exactly the Frame's options and DEFER"),
    (board([seat("A", RANKING, lean={"O4": "1"})]), "lean or decisive cells"),
    (board([seat("A", RANKING, decisive=(("O1", "K9"),))]), "lean or decisive cells"),
    (board([seat("A", RANKING)], [reading("A", "O4", "K1", "pass")]), "option, criterion or party"),
    (board([seat("A", RANKING)], [reading("A", "O1", "K3", "pass")]), "option, criterion or party"),
    (board([seat("A", RANKING)], [reading("A", "O1", "K1", "pass", party="O7")]), "option, criterion or party"),
    (board([seat("A", RANKING)], verifications=[Verification("O1", "K4", "fail", "upheld")]), "verification or attestation"),
    (board([seat("A", RANKING)], attestations=[attest("O9", "K1")]), "verification or attestation"),
    (board([seat("A", RANKING)], unknowns=[KnownUnknown("N1", "x", "A", "O8")]), "known unknown names"),
    (board([seat("A", RANKING)], unknowns=[KnownUnknown("N1", "x", "A", "O1", "K7")]), "known unknown names"),
])
def test_a_board_that_does_not_fit_its_frame_is_refused(meeting, message):
    with pytest.raises(InvalidBoard, match=message):
        check_board(FRAME, meeting)


def test_check_board_accepts_a_board_that_fits():
    meeting = board([seat("A", RANKING, lean={"O1": "1"}, decisive=(("O1", "K1"),)), seat("B", None)], [reading("A", "O1", "K1", "pass", party="unbound")],
                    verifications=[Verification("O1", "K1", "pass", "upheld")], attestations=[attest("O2", "K2")],
                    unknowns=[KnownUnknown("N1", "Rent", "B", "O2", "K1"), KnownUnknown("N2", "Lease", "A")])
    assert check_board(FRAME, meeting) is None


def cell_of(meeting, key=("O1", "K1"), **kw):
    return aggregate(meeting, [key], **kw)[key]


VOTERS = [seat(letter, RANKING) for letter in "ABC"]


@pytest.mark.parametrize("cells, verification, value, basis", [
    ((), None, "unknown", "none"),
    ((reading("A", "O1", "K1", "fail"),), None, "unknown", "single"),
    ((reading("A", "O1", "K1", "pass"), reading("B", "O1", "K1", "pass")), None, "pass", "agreement"),
    ((reading("A", "O1", "K1", "not_applicable"), reading("B", "O1", "K1", "not_applicable")), None, "not_applicable", "agreement"),
    ((reading("A", "O1", "K1", "not_applicable"), reading("B", "O1", "K1", "pass")), None, "pass", "agreement"),
    ((reading("A", "O1", "K1", "fail"), reading("B", "O1", "K1", "pass")), None, "contested", "contested"),
    ((reading("A", "O1", "K1", "fail"), reading("B", "O1", "K1", "pass")), Verification("O1", "K1", "pass", "upheld"), "pass", "verification"),
    ((reading("A", "O1", "K1", "not_applicable"),), Verification("O1", "K1", "not_applicable", "upheld"), "not_applicable", "verification"),
    ((reading("A", "O1", "K1", "fail"), reading("B", "O1", "K1", "pass")), Verification("O1", "K1", "fail", "upheld"), "fail", "verification"),
    ((reading("A", "O1", "K1", "fail"), reading("B", "O1", "K1", "pass")), Verification("O1", "K1", "pass", "rejected"), "unknown", "single"),
    ((reading("A", "O1", "K1", "fail"), reading("B", "O1", "K1", "fail"), reading("C", "O1", "K1", "pass")),
     Verification("O1", "K1", "fail", "rejected"), "unknown", "single"),
    ((reading("A", "O1", "K1", "fail"), reading("B", "O1", "K1", "pass")), Verification("O1", "K1", "fail", "cannot_tell"), "contested", "contested"),
    # An upheld reading with no counted support does nothing.
    ((reading("A", "O1", "K1", "pass"),), Verification("O1", "K1", "fail", "upheld"), "unknown", "single"),
])
def test_cell_aggregation(cells, verification, value, basis):
    meeting = board(VOTERS, cells, verifications=[verification] if verification else [])
    cell = cell_of(meeting)
    assert (cell.value, cell.basis) == (value, basis)
    assert cell.open == (value in ("contested", "unknown"))


def test_the_owner_then_the_calculator_settle_a_cell_before_any_reading():
    meeting = board(VOTERS, [reading("A", "O1", "K1", "fail"), reading("B", "O1", "K1", "fail")], attestations=[attest("O1", "K1", "pass")])
    owner = cell_of(meeting, settled={("O1", "K1"): "fail"})
    assert (owner.value, owner.basis, owner.failed_by) == ("pass", "owner", ("A", "B"))
    calculated = cell_of(board(VOTERS, [reading("A", "O1", "K1", "pass")]), settled={("O1", "K1"): "fail"})
    assert (calculated.value, calculated.basis, calculated.met_by) == ("fail", "calculation", ("A",))


def test_a_side_a_verification_rejected_is_left_out_of_a_cell_the_readings_decide():
    """Seats A and B read the cell as met and an uninvolved verification rejects that side. The readings decide the cell,
    so the met side is left out of met_by; on a cell the owner or the calculator settled, met_by still lists A and B."""
    cells = [reading(letter, "O1", "K1", "pass") for letter in "AB"]
    rejected = [Verification("O1", "K1", "pass", "rejected")]
    readings = cell_of(board(VOTERS, cells, verifications=rejected))
    owner = cell_of(board(VOTERS, cells, verifications=rejected, attestations=[attest("O1", "K1")]))
    calculated = cell_of(board(VOTERS, cells, verifications=rejected), settled={("O1", "K1"): "pass"})
    assert [(cell.basis, cell.met_by) for cell in (readings, owner, calculated)] == [("none", ()), ("owner", ("A", "B")), ("calculation", ("A", "B"))]


def test_readings_that_do_not_count_are_set_aside_and_never_counted():
    cells = [reading("A", "O1", "K1", "fail", evidence="unverified"), reading("B", "O1", "K1", "fail", party="O2"),
             reading("C", "O1", "K1", "fail", party="unbound"), reading("D", "O1", "K1", "fail", handles=("quote_o1",)),
             reading("E", "O1", "K1", "fail"), reading("A", "O1", "K2", "unknown")]
    seats = [*(seat(letter, RANKING) for letter in "ABCD"), seat("E", RANKING, duty="advocate")]
    meeting = board(seats, cells)
    lapsed = {"O1": frozenset({"quote_o1"})}
    assert set_aside(meeting, lapsed) == (("A", "O1", "K1", "raised without evidence"), ("B", "O1", "K1", "rests on another party's document"),
                                          ("C", "O1", "K1", "rests on an unbound document"), ("D", "O1", "K1", "rests on a quote that has expired"))
    assert (cell_of(meeting, lapsed=lapsed).value, cell_of(meeting, lapsed=lapsed).basis) == ("unknown", "none")
    # Without the expiry, seat D's reading counts; the advocate's never does.
    assert cell_of(meeting).failed_by == ("D",)


def test_an_expired_quote_sets_aside_only_the_readings_on_its_own_option():
    """An expiry is bound to the option whose quote line expired: a reading on another option's cell that cites the same
    source (for example the owner's sheet of every supplier's prices) still counts, so renewing one option's quote can
    change only that option's cells."""
    cells = [*(reading(letter, "O1", "K1", "pass", evidence="owner", handles=("owner_sheet",)) for letter in "AB"),
             *(reading(letter, "O2", "K1", "pass", evidence="owner", handles=("owner_sheet",)) for letter in "AB")]
    meeting = board(VOTERS, cells)
    lapsed = {"O2": frozenset({"owner_sheet"})}
    assert set_aside(meeting, lapsed) == (("A", "O2", "K1", "rests on a quote that has expired"), ("B", "O2", "K1", "rests on a quote that has expired"))
    assert (cell_of(meeting, lapsed=lapsed).value, cell_of(meeting, ("O2", "K1"), lapsed=lapsed).value) == ("pass", "unknown")


def test_a_reading_on_the_budget_is_set_aside_and_never_counted():
    """Only the calculation or the owner's attestation settles a budget: the voting seats' pass and fail readings on it,
    verified or not, are set aside, and a verification of one has nothing to uphold."""
    cells = [*(reading(letter, "O1", "K2", "fail") for letter in "AB"), reading("C", "O1", "K2", "pass", evidence="unverified")]
    meeting = board(VOTERS, cells, verifications=[Verification("O1", "K2", "fail", "upheld")])
    assert set_aside(meeting, budget="K2") == tuple((letter, "O1", "K2", BUDGET_SET_ASIDE) for letter in "ABC")
    assert BUDGET_SET_ASIDE == "a budget is settled only by the calculation or the owner's attestation"
    budget = cell_of(meeting, ("O1", "K2"), budget="K2")
    assert (budget.value, budget.basis, budget.met_by, budget.failed_by) == ("unknown", "none", (), ())
    # Without a budget, the same two readings settle the cell and the verification upholds them.
    assert (cell_of(meeting, ("O1", "K2")).value, cell_of(meeting, ("O1", "K2")).basis) == ("fail", "verification")
    # The calculator and the owner still settle it.
    assert cell_of(meeting, ("O1", "K2"), budget="K2", settled={("O1", "K2"): "pass"}).basis == "calculation"
    attested = board(VOTERS, cells, attestations=[attest("O1", "K2", "fail")])
    assert (cell_of(attested, ("O1", "K2"), budget="K2").value, cell_of(attested, ("O1", "K2"), budget="K2").basis) == ("fail", "owner")


def test_lean_ranges_are_over_the_voting_seats_that_gave_one():
    seats = [seat("A", RANKING, lean={"O1": "0.6", "O2": "0.4"}), seat("B", RANKING, lean={"O1": "0.3", DEFER: "0.7"}), seat("C", RANKING),
             seat("D", RANKING, lean={"O3": "1"}, duty="advocate")]
    assert lean_ranges(board(seats), FRAME.alternatives) == (("O1", Decimal("0.3"), Decimal("0.6")), ("O2", Decimal("0"), Decimal("0.4")),
                                                             (DEFER, Decimal("0"), Decimal("0.7")))


def test_the_board_hash_is_canonical():
    first = board([seat("A", RANKING, lean={"O1": "1"}), seat("B", RANKING)], [reading("A", "O1", "K1", "pass"), reading("B", "O1", "K1", "fail")],
                  verifications=[Verification("O1", "K1", "fail", "upheld"), Verification("O2", "K1", "pass", "rejected")],
                  attestations=[attest("O2", "K2", valid_until=date(2026, 12, 31)), attest("O1", "K2")],
                  unknowns=[KnownUnknown("N2", "Lease", "B"), KnownUnknown("N1", "Rent", "A")])
    reordered = Board(*(tuple(reversed(part)) for part in (first.seats, first.cells, first.verifications, first.attestations, first.unknowns)))
    assert board_sha256(first) == board_sha256(reordered)
    # The canonical Board sorts each part by its identity, so both orders give the same one.
    assert canonical(first) == canonical(reordered) != first
    assert [item.option for item in canonical(first).attestations] == ["O1", "O2"]
    assert [item.id for item in canonical(first).unknowns] == ["N1", "N2"]
    assert [(item.option, item.reading) for item in canonical(reordered).verifications] == [("O1", "fail"), ("O2", "pass")]
    assert len(board_sha256(first)) == 64 and board_sha256(first) != board_sha256(board([seat("A", RANKING), seat("B", RANKING)]))
    assert board_sha256(board([seat("A", RANKING, vendor="openai")])) != board_sha256(board([seat("A", RANKING, vendor="google")]))


def test_a_cells_handles_are_a_set():
    """A cell's handles are kept sorted and unique when it is built, so the order a seat cited them in changes neither the
    Board's hash nor the Decision."""
    assert reading("A", "O1", "K1", "pass", handles=("E2", "E1", "E2")).handles == ("E1", "E2")
    first, second = (board(VOTERS, [reading("A", "O1", "K1", "pass", handles=handles), reading("B", "O1", "K1", "pass", handles=("E3",))])
                     for handles in (("E1", "E2"), ("E2", "E1")))
    assert first == second and board_sha256(first) == board_sha256(second)
    assert decide(FRAME, first, valuation_date=VALUATION) == decide(FRAME, second, valuation_date=VALUATION)


def test_seats_are_named_in_letter_order():
    assert [seats_phrase(letters) for letters in ((), ("B",), ("C", "A"), ("C", "A", "B"))] == ["no seat", "seat B", "seats A and C", "seats A, B and C"]

# --- Text and names the project can store -----------------------------------------------------------------------------

#: Each free-text field of a Board's parts, built with ``text`` in it.
BOARD_TEXT = {
    "cell-reason": lambda text: Cell("A", "O1", "K1", "pass", text, ("E1",), "verified", "O1"),
    "position-statement": lambda text: Position(RANKING, statement=text),
    "attestation-statement": lambda text: OwnerAttestation("O1", "K1", "pass", text),
    "known-unknown-text": lambda text: KnownUnknown("N1", text, "A"),
    "seat-lens": lambda text: Seat("A", text),
    "seat-vendor": lambda text: Seat("A", "Lens", vendor=text),
    "seat-model": lambda text: Seat("A", "Lens", model=text),
    "verifier": lambda text: Verification("O1", "K1", "pass", "upheld", text),
}
#: Each option, criterion, party and alternative a Board's parts name, built with ``text`` as that name.
BOARD_NAMES = {
    "cell-option": lambda text: Cell("A", text, "K1", "pass"),
    "cell-criterion": lambda text: Cell("A", "O1", text, "pass"),
    "cell-party": lambda text: Cell("A", "O1", "K1", "pass", party=text),
    "ranking-alternative": lambda text: Position(("O1", text, DEFER)),
    "decisive-option": lambda text: Position(RANKING, decisive=((text, "K1"),)),
    "decisive-criterion": lambda text: Position(RANKING, decisive=(("O1", text),)),
    "lean-alternative": lambda text: Position(RANKING, ((text, "1"),)),
    "verification-option": lambda text: Verification(text, "K1", "pass", "upheld"),
    "verification-criterion": lambda text: Verification("O1", text, "pass", "upheld"),
    "attestation-option": lambda text: OwnerAttestation(text, "K1", "pass"),
    "attestation-criterion": lambda text: OwnerAttestation("O1", text, "pass"),
    "known-unknown-option": lambda text: KnownUnknown("N1", "Rent", "A", text),
    "known-unknown-criterion": lambda text: KnownUnknown("N1", "Rent", "A", None, text),
}


@pytest.mark.parametrize("part", BOARD_TEXT)
def test_a_lone_surrogate_in_board_text_never_crashes_decide(part):
    """Text decoded from JSON can hold a lone surrogate: json.loads keeps an escaped one. A part given it refuses it with
    InvalidBoard when the part is built."""
    with pytest.raises(InvalidBoard, match="no NUL character or surrogate code point"):
        BOARD_TEXT[part](LONE_SURROGATE)


@pytest.mark.parametrize("text", UNSTORABLE_VALUES, ids=UNSTORABLE_IDS)
@pytest.mark.parametrize("part", [*BOARD_TEXT, *BOARD_NAMES])
def test_board_text_with_a_nul_character_or_a_surrogate_code_point_is_refused(part, text):
    with pytest.raises(InvalidBoard):
        {**BOARD_TEXT, **BOARD_NAMES}[part](text)


@pytest.mark.parametrize("value", [None, 1, b"O1", ["O1"], {"O1": "1"}, ("O1",), Named("O1")], ids=["none", "int", "bytes", "list", "dict", "tuple", "named"])
@pytest.mark.parametrize("part", [name for name in BOARD_NAMES if name.startswith(("verification", "attestation", "known-unknown", "lean"))])
def test_a_board_part_naming_an_option_or_criterion_with_a_value_that_is_not_text_is_refused(part, value):
    """A verification's, an attestation's and a known unknown's option and criterion, and a lean's alternatives, are text; a
    known unknown's option and criterion may also be None, for no option or criterion."""
    if value is None and part.startswith("known-unknown"):
        assert BOARD_NAMES[part](value) is not None
        return
    with pytest.raises(InvalidBoard, match="alternatives are text" if part.startswith("lean") else "option and criterion"):
        BOARD_NAMES[part](value)


def texts(value) -> set[str]:
    """Every str a part holds, in its fields and in the tuples and parts they hold."""
    if isinstance(value, str):
        return {value}
    if isinstance(value, tuple):
        return set().union(*(texts(item) for item in value))
    if is_dataclass(value):
        return set().union(*(texts(item) for item in vars(value).values()))
    return set()


@pytest.mark.parametrize("part", [*BOARD_TEXT, *BOARD_NAMES])
def test_other_text_is_kept_as_it_is(part):
    """Text with no NUL character or surrogate code point (KEPT) builds each part and is kept as it is."""
    assert KEPT in texts({**BOARD_TEXT, **BOARD_NAMES}[part](KEPT))


def test_a_negative_zero_lean_is_zero_and_equal_boards_hash_alike():
    """A lean value of -0 is normalized to 0, so this Board and the same Board with a lean of 0 are equal and hash alike."""
    assert str(dict(Position(RANKING, {"O1": "-0", "O2": "1"}).p_best)["O1"]) == "0.0000"
    negative, positive = (board([seat("A", RANKING, lean={"O1": zero, "O2": "1"}), seat("B", RANKING)]) for zero in ("-0", "0"))
    assert negative == positive and board_sha256(negative) == board_sha256(positive)


def normalized_and_refused() -> tuple:
    """Two leans normalized, one that needs no rounding and one that does, and the refusal of a lean that is not a number."""
    with pytest.raises(InvalidBoard) as refused:
        Position(RANKING, {"O1": "lots"})
    return Position(RANKING, {"O1": "0.3333", "O2": "0.6667"}).p_best, Position(RANKING, {"O1": "0.5", "O2": "0.49"}).p_best, str(refused.value)


def test_a_lean_is_normalized_alike_under_any_decimal_context():
    """A caller's context with three digits that rounds down, a caller's context that traps nothing, and a
    decimal.DefaultContext that traps inexact results each change neither a normalized lean nor the refusal of a lean that
    is not a number."""
    expected = ((("O1", Decimal("0.3333")), ("O2", Decimal("0.6667"))), (("O1", Decimal("0.5051")), ("O2", Decimal("0.4949"))),
                "A lean's values are decimal numbers")
    assert normalized_and_refused() == expected
    with localcontext(Context(prec=3, rounding=ROUND_DOWN)):
        assert normalized_and_refused() == expected
    with localcontext(Context(traps=[])):
        assert normalized_and_refused() == expected
    trapped = decimal.DefaultContext.traps[Inexact]
    decimal.DefaultContext.traps[Inexact] = True
    try:
        assert normalized_and_refused() == expected
    finally:
        decimal.DefaultContext.traps[Inexact] = trapped


# --- Hostile values: refused, or hashed and decided ---------------------------------------------------------------------

PRICED = make_frame([option("O1", "Amber", lines=quote("O1", "quote_o1", upfront="1000", installation="?")),
                     option("O2", "Cobalt", lines=quote("O2", "quote_o2", upfront="1200")), option("O3", "Keep", baseline=True)],
                    [criterion("K1", 1, "Prints labels"), criterion("K2", 2, "Within budget", limit=Budget("3000", "USD"))])
#: Fields of a Board's parts, with a valid value each; a hostile example swaps none, one or two of them for HOSTILE values.
BOARD_FIELDS = {"seat.lens": "Lens", "seat.vendor": "openai", "seat.model": "m", "seat.duty": "seat", "seat.peers": ("B",),
                "position.ranking": RANKING, "lean.key": "O1", "lean.value": "0.6", "position.statement": "I rank Amber first.",
                "position.decisive": (("O1", "K1"),), "cell.option": "O1", "cell.criterion": "K1", "cell.verdict": "pass", "cell.reason": "Quote E1",
                "cell.handles": ("E1",), "cell.evidence": "verified", "cell.party": "O1", "verification.option": "O1",
                "verification.criterion": "K1", "verification.reading": "pass", "verification.outcome": "upheld", "verification.verifier": "C",
                "attestation.option": "O2", "attestation.criterion": "K2", "attestation.verdict": "pass", "attestation.statement": "Checked",
                "attestation.until": None, "unknown.text": "Lead time", "unknown.option": "O1", "unknown.criterion": None}


@st.composite
def hostile_boards(draw):
    """A Board for PRICED with no field, one or two of BOARD_FIELDS swapped for HOSTILE values; None when a part or the
    Board refuses them."""
    swapped = draw(swapped_fields(BOARD_FIELDS))
    value = {name: draw(HOSTILE) if name in swapped else valid for name, valid in BOARD_FIELDS.items()}
    try:
        lean = ((value["lean.key"], value["lean.value"]), ("O2", "0.4"))
        position = Position(value["position.ranking"], lean, value["position.statement"], value["position.decisive"])
        seats = (Seat("A", value["seat.lens"], value["seat.vendor"], value["seat.model"], value["seat.duty"], value["seat.peers"], position),
                 Seat("B", "Lens", position=Position(("O2", "O1", DEFER, "O3"))), Seat("C", "Lens", position=Position(RANKING)))
        cells = (Cell("A", value["cell.option"], value["cell.criterion"], value["cell.verdict"], value["cell.reason"], value["cell.handles"],
                      value["cell.evidence"], value["cell.party"]), reading("B", "O1", "K1", "fail"))
        return Board(seats, cells, (Verification(value["verification.option"], value["verification.criterion"], value["verification.reading"],
                                                 value["verification.outcome"], value["verification.verifier"]),),
                     (OwnerAttestation(value["attestation.option"], value["attestation.criterion"], value["attestation.verdict"],
                                       value["attestation.statement"], value["attestation.until"]),),
                     (KnownUnknown("N1", value["unknown.text"], "B", value["unknown.option"], value["unknown.criterion"]),))
    except InvalidBoard:
        return None


@settings(max_examples=1000, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much])
@given(hostile_boards())
def test_a_board_built_from_hostile_values_is_refused_or_hashed_and_decided(meeting):
    """Building raises only InvalidBoard; a Board that builds has a hash its canonical Board shares, and decide() either
    returns a Decision with that hash or raises InvalidBoard."""
    if meeting is None:
        event("refused while built")
        return
    digest = board_sha256(meeting)
    assert board_sha256(canonical(meeting)) == digest
    try:
        decision = decide(PRICED, meeting, valuation_date=VALUATION)
    except InvalidBoard:
        event("built, refused by decide()")
        return
    event("built and decided")
    assert decision.board_sha256 == digest


@settings(max_examples=300, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much])
@given(st.data())
def test_storable_text_in_every_text_field_of_a_board_is_kept_hashed_and_decided(data):
    """Text with no NUL character or surrogate code point in each free-text field of a Board's parts: the Board builds, two
    decide() calls give equal Decisions with the Board's hash, and the minority report quotes the dissenter's statement as
    it was given."""
    def text(limit=40, blank=True):
        return data.draw(STORABLE_TEXT.map(lambda value: value[:limit]).filter(lambda value: blank or value.strip()))

    dissent = text()
    seats = (Seat("A", text(80, blank=False), text(80), text(120), position=Position(RANKING, statement=text())),
             Seat("B", text(80, blank=False), position=Position(RANKING, statement=text())),
             Seat("C", text(80, blank=False), position=Position(("O2", "O1", DEFER, "O3"), statement=dissent)))
    meeting = Board(seats, (Cell("A", "O1", "K1", "pass", text(), ("E1",), "verified", "O1"),),
                    (Verification("O1", "K1", "pass", "upheld", text(120)),), (OwnerAttestation("O1", "K1", "pass", text()),),
                    (KnownUnknown("N1", text(blank=False), "A"),))
    first, second = (decide(PRICED, meeting, valuation_date=VALUATION) for _ in range(2))
    assert first == second and first.board_sha256 == board_sha256(meeting)
    assert first.status == "majority" and [item.statement for item in first.minority] == [dissent]

# --- Values at the extremes of size and structure: refused, or hashed and decided -----------------------------------------


def priced_board(**parts) -> Board:
    """A valid Board for PRICED, with any of its parts replaced."""
    values = {"position": Position(RANKING, (("O1", "0.6"), ("O2", "0.4")), "I rank Amber first.", (("O1", "K1"),)),
              "seat": None, "cell": Cell("A", "O1", "K1", "pass", "Quote E1", ("E1",), "verified", "O1"),
              "verification": Verification("O1", "K1", "pass", "upheld", "C"), "attestation": OwnerAttestation("O2", "K2", "pass", "Checked"),
              "unknown": KnownUnknown("N1", "Lead time", "B", "O1")}
    values.update(parts)
    first = values["seat"] or Seat("A", "Lens", "openai", "m", "seat", ("B",), values["position"])
    seats = (first, Seat("B", "Lens", position=Position(("O2", "O1", DEFER, "O3"))), Seat("C", "Lens", position=Position(RANKING)))
    return Board(seats, (values["cell"], reading("B", "O1", "K1", "fail")), (values["verification"],), (values["attestation"],), (values["unknown"],))


def _part(kind, defaults: dict, name: str, key: str):
    return lambda value: priced_board(**{key: kind(**{**defaults, name: value})})


POSITION = {"ranking": RANKING, "p_best": (("O1", "0.6"), ("O2", "0.4")), "statement": "s", "decisive": ()}
SEAT = {"letter": "A", "lens": "Lens", "vendor": "openai", "model": "m", "duty": "seat", "peer_order": (), "position": Position(RANKING)}
CELL = {"seat": "A", "option": "O1", "criterion": "K1", "verdict": "pass", "reason": "r", "handles": ("E1",), "evidence": "verified", "party": "O1"}
VERIFICATION = {"option": "O1", "criterion": "K1", "reading": "pass", "outcome": "upheld", "verifier": "v"}
ATTESTATION = {"option": "O2", "criterion": "K2", "verdict": "pass", "statement": "s", "valid_until": None}
KNOWN_UNKNOWN = {"id": "N1", "text": "Lead time", "raised_by": "B", "option": "O1", "criterion": "K1"}
#: Each constructor argument of a Board and of each of its parts, and a lean's alternative and value: a builder that puts
#: ``value`` in it, the rest valid, and the argument's valid value.
BOARD_SIZED_FIELDS = {
    **{f"position.{name}": (_part(Position, POSITION, name, "position"), valid) for name, valid in POSITION.items()},
    "lean.alternative": (lambda value: priced_board(position=Position(RANKING, ((value, "0.6"), ("O2", "0.4")))), "O1"),
    "lean.value": (lambda value: priced_board(position=Position(RANKING, (("O1", value), ("O2", "0.4")))), "0.6"),
    **{f"seat.{name}": (_part(Seat, SEAT, name, "seat"), valid) for name, valid in SEAT.items()},
    **{f"cell.{name}": (_part(Cell, CELL, name, "cell"), valid) for name, valid in CELL.items()},
    **{f"verification.{name}": (_part(Verification, VERIFICATION, name, "verification"), valid) for name, valid in VERIFICATION.items()},
    **{f"attestation.{name}": (_part(OwnerAttestation, ATTESTATION, name, "attestation"), valid) for name, valid in ATTESTATION.items()},
    **{f"known-unknown.{name}": (_part(KnownUnknown, KNOWN_UNKNOWN, name, "unknown"), valid) for name, valid in KNOWN_UNKNOWN.items()},
    **{f"board.{name}": ((lambda name: lambda value: Board(**{"seats": (), name: value}))(name), ())
       for name in ("seats", "cells", "verifications", "attestations", "unknowns")},
}


@pytest.mark.parametrize("field", BOARD_SIZED_FIELDS)
def test_each_board_row_builds_and_decides_with_its_valid_value(field):
    """Each row of BOARD_SIZED_FIELDS builds a Board from its valid value, and decide() decides it."""
    build, valid = BOARD_SIZED_FIELDS[field]
    built = build(valid)
    assert decide(PRICED, built, valuation_date=VALUATION).board_sha256 == board_sha256(built)


@pytest.mark.parametrize("value", SIZED.values(), ids=SIZED.keys())
@pytest.mark.parametrize("field", BOARD_SIZED_FIELDS)
def test_a_sized_value_in_any_board_field_is_refused_or_hashed_and_decided(field, value):
    """For each SIZED value in each row of BOARD_SIZED_FIELDS: building raises only InvalidBoard; a Board that builds is
    hashed, and decide() returns a Decision with that hash or raises InvalidBoard."""
    try:
        built = BOARD_SIZED_FIELDS[field][0](value)
    except InvalidBoard:
        return
    digest = board_sha256(built)
    try:
        assert decide(PRICED, built, valuation_date=VALUATION).board_sha256 == digest
    except InvalidBoard:
        pass


@pytest.mark.parametrize("value", SIZED.values(), ids=SIZED.keys())
@pytest.mark.parametrize("argument", ["valuation_date", "recorded_on"])
def test_a_sized_value_as_a_date_decide_takes_is_refused(argument, value):
    dates = {"valuation_date": VALUATION, argument: value}
    with pytest.raises(InvalidBoard, match="decide\\(\\) takes calendar dates"):
        decide(PRICED, priced_board(), **dates)


def test_a_lean_alternative_that_is_not_text_is_refused_before_it_is_hashed():
    for value in (Unhashed(), ["O1"], {"O1": "1"}):
        with pytest.raises(InvalidBoard, match="A lean's alternatives are text"):
            Position(RANKING, ((value, "1"),))


@pytest.mark.parametrize("value", TYPED.values(), ids=TYPED.keys())
@pytest.mark.parametrize("field", BOARD_SIZED_FIELDS)
def test_a_typed_value_in_any_board_field_is_refused_or_hashed_and_decided(field, value):
    """For each TYPED value in each row of BOARD_SIZED_FIELDS: building raises only InvalidBoard; a Board that builds holds
    only PLAIN values and is hashed, and decide() returns a Decision with that hash or raises InvalidBoard."""
    try:
        built = BOARD_SIZED_FIELDS[field][0](value)
    except InvalidBoard:
        return
    assert not_plain(built) == []
    digest = board_sha256(built)
    try:
        assert decide(PRICED, built, valuation_date=VALUATION).board_sha256 == digest
    except InvalidBoard:
        pass


@pytest.mark.parametrize("value", [(0, (1,), 2**63), (0, (1,), -2**63 - 1), (0, (2**64,), 0), (2**64, (1,), 0), [0, [1], 10**30],
                                   json.loads("[0, [1], 100000000000000000000000000000]"), (0, (5,), -1), json.loads("[0, [5], -1]"),
                                   Fraction(1, 2), 0.5, True, complex(0.5, 0), b"0.5", None, Text("0.5"), Count.TWELVE, Amount("0.5")],
                         ids=["exponent-2**63", "exponent-below--2**63", "digit-2**64", "sign-2**64", "list-exponent-10**30", "json-exponent-10**29",
                              "tuple-half", "json-half", "fraction", "float", "bool", "complex", "bytes", "none", "str-subclass", "int-enum",
                              "decimal-subclass"])
def test_a_lean_value_that_is_not_text_a_whole_number_or_a_decimal_is_refused(value):
    """Each of these is refused as a lean value: decimal tuples and lists, as json.loads gives them too, whose exponent, digit
    or sign does not fit a machine integer, or that write 0.5; and a Fraction, a float, a bool, a complex number, bytes, None,
    a subclass of str, an int enumeration member and a subclass of Decimal, none of whose types is str, int or Decimal
    itself."""
    with pytest.raises(InvalidBoard, match="A lean's values are decimal numbers"):
        Position(RANKING, {"O1": value, "O2": "0.5"})


@pytest.mark.parametrize("value", [["O1"], [("O1", "1")], [["O1", "1"]], {("O1", "1")}, "O1", iter([("O1", "1")]), zip(["O1"], ["1"])],
                         ids=["list-of-text", "list-of-pairs", "list-of-lists", "set-of-pairs", "text", "iterator", "zip"])
def test_a_lean_that_is_neither_a_mapping_nor_a_tuple_of_pairs_is_refused(value):
    with pytest.raises(InvalidBoard, match="A lean is a mapping, or a tuple of \\(alternative, value\\) pairs"):
        Position(RANKING, value)


def test_a_lean_takes_text_whole_numbers_and_decimals():
    """Text, a whole number and a Decimal are each a lean value."""
    assert Position(RANKING, {"O1": "0.5", "O2": Decimal("0.25"), "O3": 0, DEFER: Decimal("0.25")}).p_best == (
        ("DEFER", Decimal("0.2500")), ("O1", Decimal("0.5000")), ("O2", Decimal("0.2500")), ("O3", Decimal("0")))
    assert Position(RANKING, {"O1": 1}).p_best == (("O1", Decimal("1")),)


@pytest.mark.parametrize("error", [OverflowError("too large"), decimal.InvalidOperation(), decimal.DivisionByZero(), ValueError("bad"), TypeError("bad")],
                         ids=["overflow", "invalid-operation", "division-by-zero", "value-error", "type-error"])
def test_an_arithmetic_value_or_type_error_while_a_lean_value_is_converted_is_refused(monkeypatch, error):
    """The lean converts its values inside a handler of ArithmeticError, ValueError and TypeError: each of these errors,
    raised by the conversion in place of Decimal(), is refused with InvalidBoard."""
    def failing(value):
        raise error

    monkeypatch.setattr(board_module, "Decimal", failing)
    with pytest.raises(InvalidBoard, match="A lean's values are decimal numbers"):
        Position(RANKING, {"O1": "0.5", "O2": "0.5"})


#: Each tuple of text, or of pairs that hold text, that a part of a Board takes, with a builder that puts ``value`` in it in
#: place of one text item, and that item's valid value.
TEXT_ITEMS = {"position.ranking": (lambda value: Position((value, "O2", "O3", DEFER)), "O1"),
              "position.p_best": (lambda value: Position(RANKING, ((value, "1"),)), "O1"),
              "position.decisive": (lambda value: Position(RANKING, decisive=((value, "K1"),)), "O1"),
              "seat.peer_order": (lambda value: Seat("A", "Lens", peer_order=(value,)), "B"),
              "cell.handles": (lambda value: Cell("A", "O1", "K1", "pass", "r", (value,), "verified", "O1"), "E1")}


@pytest.mark.parametrize("item", TEXT_ITEMS)
def test_a_str_subclass_or_enumeration_as_an_item_of_a_tuple_of_text_is_refused(item):
    build, valid = TEXT_ITEMS[item]
    assert not_plain(build(valid)) == []
    for value in lookalikes(valid):
        with pytest.raises(InvalidBoard):
            build(value)


@pytest.mark.parametrize("field", [field for field, (_, valid) in BOARD_SIZED_FIELDS.items() if type(valid) is str])
def test_a_str_subclass_or_enumeration_of_a_valid_text_is_refused_or_held_as_a_str(field):
    """Each row whose valid value is text, given a subclass of str and a str enumeration member equal to that text:
    building raises InvalidBoard, or the built Board holds only PLAIN values."""
    build, valid = BOARD_SIZED_FIELDS[field]
    for value in lookalikes(valid):
        try:
            built = build(value)
        except InvalidBoard:
            continue
        assert not_plain(built) == []


# --- The interface: what each module's __all__ names -----------------------------------------------------------------------

MODULES = (frame_module, board_module, decide_module, eliminate_module, vote_module, readiness_module)
#: The parts of a Frame, whose constructor arguments test_frame.py sweeps, and the parts of a Board, with the prefix of their
#: rows in BOARD_SIZED_FIELDS.
FRAME_PARTS = (Frame, Budget, Deadline, LeadTime, Criterion, FrameOption, Fact, Unknown)
BOARD_PARTS = {Position: "position.", Seat: "seat.", Cell: "cell.", Verification: "verification.", OwnerAttestation: "attestation.",
               KnownUnknown: "known-unknown.", Board: "board."}
#: What decide() returns, and the parts of it.
OUTPUTS = (Decision, Dissent, Crux, Change, Aggregate, CostCheck, Elimination)
#: A legacy brief that frame_from_brief converts (rd-3).
BRIEF = DraftBrief.model_validate({
    "revision": 1, "title": "Replace the label system", "question": "Which label system?", "goal": "Repeatable labels", "currency": "USD", "budget": "2500",
    "horizon_months": 12, "options": [{"id": "candidate_a", "label": "Amber", "provenance": "user_supplied", "cost_components": [
        {"id": "a_up", "label": "Printer", "kind": "upfront", "amount": "1600", "currency": "USD", "frequency": "once", "source_ref": "quote_a"}]}]})
#: Each function and method that an interface names, with valid arguments.
CALLS = {
    "decide": (decide, lambda: {"frame": PRICED, "board": priced_board(), "valuation_date": VALUATION, "recorded_on": VALUATION}),
    "canonical": (canonical, lambda: {"board": priced_board()}),
    "check_board": (check_board, lambda: {"frame": PRICED, "board": priced_board()}),
    "board_sha256": (board_sha256, lambda: {"board": priced_board()}),
    "storable": (storable, lambda: {"value": "O1"}),
    "Frame.option": (PRICED.option, lambda: {"option_id": "O1"}),
    "Frame.criterion": (PRICED.criterion, lambda: {"criterion_id": "K1"}),
    "frame_from_brief": (frame_from_brief, lambda: {"brief": BRIEF}),
}


def test_each_name_in_an_interface_is_a_part_an_output_an_error_a_call_or_a_constant():
    """Each name in the __all__ of the six modules that the module defines itself (decision/readiness.py also names the
    legacy core it re-exports, test_harvested_core.py) is a Frame or Board part, an output of decide(), one of the two
    errors, a function or public method in CALLS, or a str, int or tuple constant; and CALLS holds nothing else."""
    calls = set()
    for module in MODULES:
        for name in module.__all__:
            value = getattr(module, name)
            if getattr(value, "__module__", module.__name__) != module.__name__:
                continue
            if inspect.isclass(value):
                assert value in (*FRAME_PARTS, *BOARD_PARTS, *OUTPUTS, InvalidFrame, InvalidBoard), name
                calls |= {f"{name}.{method}" for method, member in vars(value).items() if inspect.isfunction(member) and not method.startswith("_")}
            elif callable(value):
                calls.add(name)
            else:
                assert type(value) in (str, int, tuple), name
    assert calls == set(CALLS)


@pytest.mark.parametrize("part", BOARD_PARTS, ids=lambda part: part.__name__)
def test_each_constructor_argument_of_each_board_part_has_a_row(part):
    assert {BOARD_PARTS[part] + name for name in inspect.signature(part).parameters} <= set(BOARD_SIZED_FIELDS)


@pytest.mark.parametrize("call", CALLS)
def test_each_call_returns_for_its_valid_arguments(call):
    """Each call in CALLS returns for its valid arguments, which name each of its parameters."""
    function, valid = CALLS[call]
    assert set(valid()) == set(inspect.signature(function).parameters)
    function(**valid())


@pytest.mark.parametrize("value", [*SIZED.values(), *TYPED.values()], ids=[*SIZED, *TYPED])
@pytest.mark.parametrize("call, argument", [(call, argument) for call, (_, valid) in CALLS.items() for argument in valid()])
def test_each_call_refuses_a_value_with_its_own_error_or_returns(call, argument, value):
    """Each argument of each call in CALLS, given each SIZED and TYPED value: the call returns, or raises InvalidFrame or
    InvalidBoard."""
    function, valid = CALLS[call]
    try:
        function(**{**valid(), argument: value})
    except (InvalidFrame, InvalidBoard):
        pass


@pytest.mark.parametrize("call", ["decide", "canonical", "check_board", "board_sha256"])
def test_a_call_given_something_other_than_a_frame_or_a_board_names_itself(call):
    function, valid = CALLS[call]
    arguments = valid()
    for argument in {"frame", "board"} & set(arguments):
        with pytest.raises(InvalidBoard, match=f"{call}\\(\\) takes"):
            function(**{**arguments, argument: None})


def test_the_typed_values_hold_each_builtin_type_and_the_json_decimal_lists():
    """TYPED holds a value of each type the builtins module names, besides its exceptions, for which one exception stands;
    the text NaN and sNaN; and the decimal lists json.loads gives for exponents of 2**63, -2**63, 10**30 and -10**30."""
    named = {value for name, value in vars(builtins).items() if not name.startswith("_") and isinstance(value, type)
             and not issubclass(value, BaseException)}
    assert named <= {type(value) for value in TYPED.values()} and any(isinstance(value, BaseException) for value in TYPED.values())
    assert {"NaN", "sNaN"} <= {value for value in TYPED.values() if type(value) is str}
    lists = [value for value in TYPED.values() if type(value) is list and len(value) == 3 and type(value[2]) is int]
    assert {2**63, -2**63, 10**30, -10**30} <= {value[2] for value in lists}
