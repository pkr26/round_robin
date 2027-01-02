"""The Board: the final state of a meeting that board-decision-v2 decides from (IMPROVEMENT_PLAN 2.6, 2.7, 2.8 and 2.11).

- A **seat** is a lens on a vendor's model, named by a letter. An assigned advocate (``duty`` "advocate") argues a side
  it was given: it never votes and its cells never count (principle P4). A seat with no valid final position
  (``position`` None) does not vote, does not count toward the quorum, and its cells do not count.
- A **position** is a strict ranking over the Frame's options and DEFER, the seat's lean (``p_best``), its statement
  in its own words, and the cells it cited as decisive for its ranking. A lean, when given, is normalized when the
  position is built: its values must sum to 1 within 0.02, and each is divided by their sum and kept to four decimal
  places. A lean is a mapping, or a tuple of (alternative, value) pairs, and the type of each value is str, int or Decimal
  itself: a float, a bool, a decimal tuple or list, or an instance of a subclass of str, int or Decimal is refused.
- A **cell** is one seat's verdict on one option and criterion: its reason, evidence handles, evidence status
  (``verified``: a quote the server verified; ``calculation``: a calculator output; ``owner``: an owner's fact or
  attestation; ``unverified``: anything else) and the party its evidence belongs to. Its handles are a set: they are kept
  sorted and unique when the cell is built, so their order changes neither the Decision nor ``board_sha256``.
- A **verification** is an uninvolved verifier's ruling on one reading of a cell (IMPROVEMENT_PLAN 2.4, R4).
- An **owner attestation** is the owner's verdict on a cell. It is authoritative within its scope (2.10).
- A **known unknown** is something a seat marked as unknown: next evidence, and a condition of a choice it bears on, never
  a round (2.7, ``condition``), each until the owner's attestations end it (deliberation/decide.py). It counts whichever
  seat raised it, an assigned advocate or a seat without a final position included: it is information, never a vote.
- **Text**: each part takes its text, names, letters, handles and words only as a str whose type is str itself, not a
  subclass of str such as a str enumeration, and refuses a NUL character or a surrogate code point (domain/frame.py
  ``storable``) in its free text and in the options, criteria, parties and alternatives it names.

Cell aggregation (redesign note section 4, clarification 1). A cell's reading counts only when it comes from a voting
seat, gives pass, fail or not applicable, is not on the Frame's budget criterion (a budget is arithmetic over every quote
line, so only the calculation or the owner's attestation settles it: IMPROVEMENT_PLAN 2.7 and 2.8 rule 1(a)), is supported
(any evidence status but ``unverified``), rests on evidence of the option's own party, the owner or a neutral source
(never a rival's document or an unbound upload, security-1), and cites no source of one of its option's own expired
quote lines. That last rule follows the legacy one that a verdict citing an expired quote cannot stand (``current_sources``
in reports/readiness.py), bound to the option whose quote expired, so one option's lapse never changes another option's
cells. A voting seat's pass, fail or not-applicable reading that does not count is listed (``set_aside``). A cell's value
comes from the first of these that applies:

1. the owner's attestation;
2. the calculator, for a budget it proves passed or failed (deliberation/eliminate.py);
3. an uninvolved verification that upholds a reading with counted support; one that rejects a reading drops that side;
4. the counted readings: counted readings on both sides make it ``contested``; two or more on one side, with none on the
   other, settle it as failed or met (``not_applicable`` when every met reading says so, otherwise ``pass``); one alone
   leaves it ``unknown`` (a ``single`` reading, which can be a crux but never eliminates); none leaves it ``unknown``.

``canonical`` puts every part of a Board in the order of its identity, and decide() reads only that canonical Board, so
the order in which the parts arrived changes nothing it computes; ``board_sha256`` hashes the canonical Board's JSON.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Context, Decimal, DivisionByZero, InvalidOperation, Overflow, localcontext
import hashlib
import json
import re

from round_robin.domain.frame import DEFER, NEUTRAL, OWNER, UNBOUND, Frame, storable

__all__ = ["BUDGET_SET_ASIDE", "EXPIRED_SET_ASIDE", "Aggregate", "Board", "Cell", "InvalidBoard", "KnownUnknown", "OwnerAttestation", "Position",
           "Seat", "Verification", "board_sha256", "canonical", "check_board"]

VERDICTS = ("pass", "fail", "not_applicable", "unknown")
READINGS = ("pass", "fail", "not_applicable")
EVIDENCE = ("verified", "calculation", "owner", "unverified")
OUTCOMES = ("upheld", "rejected", "cannot_tell")
DUTIES = ("seat", "advocate")
LETTER = re.compile(r"[A-Z]")
HANDLE = re.compile(r"[A-Za-z][A-Za-z0-9_:.-]{0,95}")
KNOWN_UNKNOWN_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}")
LEAN_TOLERANCE = Decimal("0.02")
LEAN_PLACES = Decimal("0.0001")
#: The decimal context a lean is normalized in, with every field given so that none is copied from decimal.DefaultContext.
LEAN_CONTEXT = Context(prec=64, rounding=ROUND_HALF_EVEN, Emin=-999999, Emax=999999, capitals=1, clamp=0, flags=[],
                       traps=[InvalidOperation, DivisionByZero, Overflow])
MAX_STATEMENT = 2000
#: Why a voting seat's reading on the Frame's budget criterion never counts.
BUDGET_SET_ASIDE = "a budget is settled only by the calculation or the owner's attestation"
#: Why a reading that cites a source of its option's own expired quote does not count while that quote stays expired.
EXPIRED_SET_ASIDE = "rests on a quote that has expired"


class InvalidBoard(ValueError):
    """A Board, or a part of one, that breaks a rule of this module or does not fit its Frame; decide() also raises it for
    a date that is not a calendar date, and decide(), canonical(), check_board() and board_sha256() raise it when a frame
    they take is not a Frame or a board they take is not a Board."""


def seats_phrase(letters: Iterable[str]) -> str:
    """"no seat", "seat A", "seats A and B" or "seats A, B and C", in letter order."""
    ordered = sorted(letters)
    if len(ordered) < 2:
        return f"seat {ordered[0]}" if ordered else "no seat"
    return "seats " + ", ".join(ordered[:-1]) + " and " + ordered[-1]


def satisfied(verdict: str) -> bool:
    """A pass, or a criterion that does not apply to the option: both count as met (calculation-readiness-8)."""
    return verdict in ("pass", "not_applicable")


def _text(value: object, name: str, limit: int = MAX_STATEMENT, *, blank: bool = True) -> None:
    if not storable(value) or len(value) > limit or not blank and not value.strip():
        raise InvalidBoard(f"{name} must be {'' if blank else 'nonblank '}text of at most {limit} characters, with no NUL character or "
                           "surrogate code point")


def _names(values: Iterable[object], name: str) -> None:
    """Raise InvalidBoard unless each of ``values`` is text with no NUL character or surrogate code point (domain/frame.py
    ``storable``)."""
    if not all(storable(value) for value in values):
        raise InvalidBoard(f"{name} are text with no NUL character or surrogate code point")


def _one_of(value: object, words: tuple[str, ...]) -> bool:
    """Whether ``value`` is a str, not an instance of a subclass of str, equal to one of ``words``."""
    return type(value) is str and value in words


def _letter(value: object, name: str) -> None:
    if type(value) is not str or not LETTER.fullmatch(value):
        raise InvalidBoard(f"{name} must be one capital letter")


def _pairs(values: object) -> list[tuple[object, object]]:
    """A lean's (alternative, value) pairs: the items of a mapping, or a tuple of pairs (the form a Position keeps)."""
    if isinstance(values, Mapping):
        return list(values.items())
    if isinstance(values, tuple) and all(isinstance(pair, tuple) and len(pair) == 2 for pair in values):
        return list(values)
    raise InvalidBoard("A lean is a mapping, or a tuple of (alternative, value) pairs")


def _lean(values: object) -> tuple[tuple[str, Decimal], ...]:
    """The lean, normalized in a fixed decimal context, so the caller's context changes nothing: each value from 0 to 1, their
    sum within 1 +/- 0.02, each divided by the sum, kept to four places and never a negative zero."""
    with localcontext(LEAN_CONTEXT):
        pairs = _pairs(values)
        _names((alternative for alternative, _ in pairs), "A lean's alternatives")
        if not all(type(value) in (str, int, Decimal) for _, value in pairs):
            raise InvalidBoard("A lean's values are decimal numbers")
        try:
            lean = {alternative: Decimal(value) for alternative, value in pairs}
        except (ArithmeticError, ValueError, TypeError):
            raise InvalidBoard("A lean's values are decimal numbers") from None
        if len(lean) != len(pairs) or not all(value.is_finite() and 0 <= value <= 1 for value in lean.values()):
            raise InvalidBoard("A lean gives each alternative once, a decimal from 0 to 1")
        total = sum(lean.values(), Decimal(0))
        if lean and abs(total - 1) > LEAN_TOLERANCE:
            raise InvalidBoard("A lean's values sum to 1 within 0.02")
        return tuple(sorted((alternative, (value / total).quantize(LEAN_PLACES, rounding=ROUND_HALF_EVEN).copy_abs())
                            for alternative, value in lean.items()))


@dataclass(frozen=True)
class Position:
    """A seat's final position: ``ranking`` best first, over the Frame's options and DEFER."""

    ranking: tuple[str, ...]
    p_best: tuple[tuple[str, Decimal], ...] = ()
    statement: str = ""
    decisive: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.ranking, tuple) or not all(storable(item) for item in self.ranking):
            raise InvalidBoard("A ranking is a tuple of alternatives")
        if len(set(self.ranking)) != len(self.ranking) or DEFER not in self.ranking:
            raise InvalidBoard("A ranking is strict and ranks DEFER")
        object.__setattr__(self, "p_best", _lean(self.p_best))
        _text(self.statement, "A statement")
        if not isinstance(self.decisive, tuple) or not all(isinstance(item, tuple) and len(item) == 2 and all(storable(part) for part in item)
                                                           for item in self.decisive):
            raise InvalidBoard("Decisive cells are (option, criterion) pairs")
        object.__setattr__(self, "decisive", tuple(sorted(set(self.decisive))))


@dataclass(frozen=True)
class Seat:
    letter: str
    lens: str
    vendor: str = ""
    model: str = ""
    duty: str = "seat"
    peer_order: tuple[str, ...] = ()
    position: Position | None = None

    def __post_init__(self) -> None:
        _letter(self.letter, "A seat's letter")
        _text(self.lens, f"Seat {self.letter}'s lens", 80, blank=False)
        _text(self.vendor, f"Seat {self.letter}'s vendor", 80)
        _text(self.model, f"Seat {self.letter}'s model", 120)
        if not _one_of(self.duty, DUTIES):
            raise InvalidBoard(f"Seat {self.letter}'s duty is seat or advocate")
        if not isinstance(self.peer_order, tuple) or any(type(item) is not str or not LETTER.fullmatch(item) for item in self.peer_order):
            raise InvalidBoard(f"Seat {self.letter}'s peer order is a tuple of letters")
        if self.position is not None and not isinstance(self.position, Position):
            raise InvalidBoard(f"Seat {self.letter}'s position is a Position or None")

    @property
    def votes(self) -> bool:
        """Whether the seat votes: it is not an assigned advocate and it has a valid final position."""
        return self.duty == "seat" and self.position is not None


@dataclass(frozen=True)
class Cell:
    seat: str
    option: str
    criterion: str
    verdict: str
    reason: str = ""
    handles: tuple[str, ...] = ()
    evidence: str = "unverified"
    party: str = UNBOUND

    def __post_init__(self) -> None:
        _letter(self.seat, "A cell's seat")
        if not storable(self.option) or not storable(self.criterion) or not _one_of(self.verdict, VERDICTS):
            raise InvalidBoard("A cell names an option, a criterion and a verdict: pass, fail, not_applicable or unknown")
        _text(self.reason, "A cell's reason")
        if not isinstance(self.handles, tuple) or any(type(item) is not str or not HANDLE.fullmatch(item) for item in self.handles):
            raise InvalidBoard("A cell's handles are a tuple of handles")
        if not _one_of(self.evidence, EVIDENCE) or self.evidence != "unverified" and not self.handles:
            raise InvalidBoard("A cell's evidence is verified, calculation, owner or unverified; only unverified cites nothing")
        expected = {"owner": OWNER, "calculation": NEUTRAL}.get(self.evidence)
        if not storable(self.party) or expected is not None and self.party != expected:
            raise InvalidBoard("An owner's evidence belongs to the owner and a calculation is neutral")
        object.__setattr__(self, "handles", tuple(sorted(set(self.handles))))

    @property
    def supported(self) -> bool:
        return self.evidence != "unverified"

    @property
    def party_bound(self) -> bool:
        """Whether its evidence may settle this option's cell: the option's own party, the owner or a neutral source."""
        return self.party in (self.option, OWNER, NEUTRAL)


@dataclass(frozen=True)
class Verification:
    option: str
    criterion: str
    reading: str
    outcome: str
    verifier: str = ""

    def __post_init__(self) -> None:
        if not _one_of(self.reading, READINGS) or not _one_of(self.outcome, OUTCOMES):
            raise InvalidBoard("A verification rules on a pass, fail or not_applicable reading: upheld, rejected or cannot_tell")
        _names((self.option, self.criterion), "A verification's option and criterion")
        _text(self.verifier, "A verification's verifier", 120)


@dataclass(frozen=True)
class OwnerAttestation:
    option: str
    criterion: str
    verdict: str
    statement: str = ""
    valid_until: date | None = None

    def __post_init__(self) -> None:
        if not _one_of(self.verdict, READINGS):
            raise InvalidBoard("An owner attests pass, fail or not_applicable")
        _names((self.option, self.criterion), "An attestation's option and criterion")
        _text(self.statement, "An attestation's statement")
        if self.valid_until is not None and type(self.valid_until) is not date:
            raise InvalidBoard("An attestation's valid-through date is a calendar date")


@dataclass(frozen=True)
class KnownUnknown:
    id: str
    text: str
    raised_by: str
    option: str | None = None
    criterion: str | None = None

    def __post_init__(self) -> None:
        if type(self.id) is not str or not KNOWN_UNKNOWN_ID.fullmatch(self.id):
            raise InvalidBoard("A known unknown's ID is a short name")
        _text(self.text, f"Known unknown {self.id}", blank=False)
        _letter(self.raised_by, f"Known unknown {self.id}'s seat")
        _names((value for value in (self.option, self.criterion) if value is not None), f"Known unknown {self.id}'s option and criterion, when given,")


def _tuple_of(values: object, kind: type, name: str) -> None:
    if not isinstance(values, tuple) or not all(isinstance(item, kind) for item in values):
        raise InvalidBoard(f"A Board's {name} are a tuple of {kind.__name__}")


def _unique(keys: list, name: str) -> None:
    if len(set(keys)) != len(keys):
        raise InvalidBoard(f"A Board holds at most one {name}")


@dataclass(frozen=True)
class Board:
    seats: tuple[Seat, ...]
    cells: tuple[Cell, ...] = ()
    verifications: tuple[Verification, ...] = ()
    attestations: tuple[OwnerAttestation, ...] = ()
    unknowns: tuple[KnownUnknown, ...] = ()

    def __post_init__(self) -> None:
        for values, kind, name in ((self.seats, Seat, "seats"), (self.cells, Cell, "cells"), (self.verifications, Verification, "verifications"),
                                   (self.attestations, OwnerAttestation, "attestations"), (self.unknowns, KnownUnknown, "unknowns")):
            _tuple_of(values, kind, name)
        letters = {seat.letter for seat in self.seats}
        _unique([seat.letter for seat in self.seats], "seat for each letter")
        _unique([(cell.seat, cell.option, cell.criterion) for cell in self.cells], "cell for each seat, option and criterion")
        _unique([(item.option, item.criterion) for item in self.verifications], "verification for each cell")
        _unique([(item.option, item.criterion) for item in self.attestations], "attestation for each cell")
        _unique([item.id for item in self.unknowns], "known unknown for each ID")
        if any(cell.seat not in letters for cell in self.cells) or any(item.raised_by not in letters for item in self.unknowns):
            raise InvalidBoard("Every cell and known unknown belongs to a seat of the Board")

    @property
    def voters(self) -> tuple[Seat, ...]:
        """The seats that vote, by letter."""
        return tuple(sorted((seat for seat in self.seats if seat.votes), key=lambda seat: seat.letter))


def _a_board(board: object, name: str) -> None:
    if not isinstance(board, Board):
        raise InvalidBoard(f"{name} takes a Board")


def _a_frame_and_board(frame: object, board: object, name: str) -> None:
    if not isinstance(frame, Frame) or not isinstance(board, Board):
        raise InvalidBoard(f"{name} takes a Frame and a Board")


#: Each part of a Board with its identity, which the Board's checks keep unique within the part.
IDENTITIES = (("seats", lambda seat: seat.letter), ("cells", lambda cell: (cell.seat, cell.option, cell.criterion)),
              ("verifications", lambda item: (item.option, item.criterion)), ("attestations", lambda item: (item.option, item.criterion)),
              ("unknowns", lambda item: item.id))


def canonical(board: Board) -> Board:
    """The same Board with every part sorted by its identity. Identities are unique within a part, so any arrival order of
    the same parts gives an equal canonical Board."""
    _a_board(board, "canonical()")
    return Board(*(tuple(sorted(getattr(board, name), key=identity)) for name, identity in IDENTITIES))


def _check_position(frame: Frame, seat: Seat) -> None:
    position = seat.position
    cells = {(option, criterion) for option in frame.option_ids for criterion in frame.criterion_ids}
    if set(position.ranking) != set(frame.alternatives):
        raise InvalidBoard(f"Seat {seat.letter} must rank exactly the Frame's options and DEFER")
    if not {alternative for alternative, _ in position.p_best} <= set(frame.alternatives) or not set(position.decisive) <= cells:
        raise InvalidBoard(f"Seat {seat.letter}'s lean or decisive cells name what is not in the Frame")


def check_board(frame: Frame, board: Board) -> None:
    """Raise InvalidBoard when the Board does not fit the Frame: a seat's ranking is not exactly the Frame's options and
    DEFER, or a part names an option, criterion or party the Frame does not allow."""
    _a_frame_and_board(frame, board, "check_board()")
    options, criteria = set(frame.option_ids), set(frame.criterion_ids)
    for seat in board.seats:
        if seat.position is not None:
            _check_position(frame, seat)
    parties = options | {OWNER, NEUTRAL, UNBOUND}
    if any(cell.option not in options or cell.criterion not in criteria or cell.party not in parties for cell in board.cells):
        raise InvalidBoard("A cell names an option, criterion or party that is not in the Frame")
    if any(item.option not in options or item.criterion not in criteria for item in (*board.verifications, *board.attestations)):
        raise InvalidBoard("A verification or attestation names a cell that is not in the Frame")
    if any(item.option is not None and item.option not in options or item.criterion is not None and item.criterion not in criteria
           for item in board.unknowns):
        raise InvalidBoard("A known unknown names an option or criterion that is not in the Frame")


# --- Aggregation ------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Aggregate:
    """One cell of the aggregated matrix. ``met_by`` and ``failed_by`` are the seats whose counted readings say met (pass
    or not applicable) and fail; on a cell that neither the owner nor the calculator settled, a side an uninvolved
    verification rejected is left out."""

    option: str
    criterion: str
    value: str
    basis: str
    met_by: tuple[str, ...] = ()
    failed_by: tuple[str, ...] = ()

    @property
    def open(self) -> bool:
        """Contested or unknown: neither the owner, the calculator, a verification nor agreement settled it."""
        return self.value in ("contested", "unknown")


def _set_aside_reason(cell: Cell, lapsed: Mapping[str, Collection[str]], budget: str | None) -> str | None:
    """Why a voting seat's pass, fail or not-applicable reading does not count, or None when it counts. ``lapsed`` maps an
    option to the sources of its own expired quote lines, and ``budget`` is the Frame's budget criterion."""
    if cell.criterion == budget:
        return BUDGET_SET_ASIDE
    if not cell.supported:
        return "raised without evidence"
    if not cell.party_bound:
        return "rests on an unbound document" if cell.party == UNBOUND else "rests on another party's document"
    if not set(lapsed.get(cell.option, ())).isdisjoint(cell.handles):
        return EXPIRED_SET_ASIDE
    return None


def _readings(board: Board, lapsed: Mapping[str, Collection[str]], budget: str | None) -> dict[tuple[str, str], list[Cell]]:
    voting = {seat.letter for seat in board.voters}
    counted = defaultdict(list)
    for cell in board.cells:
        if cell.seat in voting and cell.verdict != "unknown" and _set_aside_reason(cell, lapsed, budget) is None:
            counted[(cell.option, cell.criterion)].append(cell)
    return counted


def set_aside(board: Board, lapsed: Mapping[str, Collection[str]] | None = None, *,
              budget: str | None = None) -> tuple[tuple[str, str, str, str], ...]:
    """The voting seats' pass, fail and not-applicable readings that do not count, as (seat, option, criterion, why).
    ``lapsed`` maps an option to the sources of its own expired quote lines, and ``budget`` is the Frame's budget
    criterion, if any."""
    lapsed = lapsed or {}
    voting = {seat.letter for seat in board.voters}
    found = ((cell.seat, cell.option, cell.criterion, _set_aside_reason(cell, lapsed, budget)) for cell in board.cells
             if cell.seat in voting and cell.verdict != "unknown")
    return tuple(sorted(item for item in found if item[3] is not None))


def _met_value(cells: Iterable[Cell]) -> str:
    """The value of a met side: not applicable when every reading on it says so, otherwise pass."""
    return "not_applicable" if all(cell.verdict == "not_applicable" for cell in cells) else "pass"


def _seats(cells: Iterable[Cell]) -> tuple[str, ...]:
    return tuple(sorted(cell.seat for cell in cells))


def _from_readings(key: tuple[str, str], met: list[Cell], failed: list[Cell]) -> Aggregate:
    if met and failed:
        return Aggregate(*key, "contested", "contested", _seats(met), _seats(failed))
    if len(met) >= 2:
        return Aggregate(*key, _met_value(met), "agreement", _seats(met))
    if len(failed) >= 2:
        return Aggregate(*key, "fail", "agreement", (), _seats(failed))
    return Aggregate(*key, "unknown", "single" if met or failed else "none", _seats(met), _seats(failed))


def _ruling(verification: Verification | None, met: list[Cell], failed: list[Cell]) -> str | None:
    """What an uninvolved verification does to a cell's counted readings: upholds the met or the failed side (only when
    that side has a counted reading), rejects one side, or nothing."""
    if verification is None or verification.outcome == "cannot_tell":
        return None
    side = "failed" if verification.reading == "fail" else "met"
    if verification.outcome == "rejected":
        return f"rejected {side}"
    return f"upheld {side}" if (failed if side == "failed" else met) else None


def _aggregate_cell(key: tuple[str, str], cells: list[Cell], attestation: OwnerAttestation | None, settled: str | None,
                    verification: Verification | None) -> Aggregate:
    met, failed = [cell for cell in cells if satisfied(cell.verdict)], [cell for cell in cells if cell.verdict == "fail"]
    if attestation is not None:
        return Aggregate(*key, attestation.verdict, "owner", _seats(met), _seats(failed))
    if settled is not None:
        return Aggregate(*key, settled, "calculation", _seats(met), _seats(failed))
    ruling = _ruling(verification, met, failed)
    if ruling == "upheld failed":
        return Aggregate(*key, "fail", "verification", _seats(met), _seats(failed))
    if ruling == "upheld met":
        return Aggregate(*key, _met_value(met), "verification", _seats(met), _seats(failed))
    if ruling == "rejected failed":
        failed = []
    elif ruling == "rejected met":
        met = []
    return _from_readings(key, met, failed)


def aggregate(board: Board, keys: Iterable[tuple[str, str]], *, settled: Mapping[tuple[str, str], str] | None = None,
              lapsed: Mapping[str, Collection[str]] | None = None, budget: str | None = None) -> dict[tuple[str, str], Aggregate]:
    """The aggregated value of each (option, criterion) in ``keys``. ``settled`` holds the cells the calculator proves
    passed or failed, ``lapsed`` maps an option to the sources of its own expired quote lines, and ``budget`` is the
    Frame's budget criterion, if any (see the module's docstring)."""
    readings = _readings(board, lapsed or {}, budget)
    attested = {(item.option, item.criterion): item for item in board.attestations}
    verified = {(item.option, item.criterion): item for item in board.verifications}
    settled = settled or {}
    return {key: _aggregate_cell(key, readings.get(key, []), attested.get(key), settled.get(key), verified.get(key)) for key in keys}


# --- Lean and hash ----------------------------------------------------------------------------------------------------


def lean_ranges(board: Board, alternatives: Iterable[str]) -> tuple[tuple[str, Decimal, Decimal], ...]:
    """Rule 7, display only: for each alternative a voting seat gave a lean for, the lowest and highest normalized lean
    across the voting seats that gave one (a seat that gave a lean but not for this alternative counts 0)."""
    leans = [dict(seat.position.p_best) for seat in board.voters if seat.position.p_best]
    named = {alternative for lean in leans for alternative in lean}
    return tuple((alternative, min(lean.get(alternative, Decimal(0)) for lean in leans), max(lean.get(alternative, Decimal(0)) for lean in leans))
                 for alternative in alternatives if alternative in named)


def _plain(value: object) -> object:
    if isinstance(value, (Decimal, date)):
        return str(value)
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    if isinstance(value, Position):
        return {"ranking": list(value.ranking), "p_best": _plain(value.p_best), "statement": value.statement, "decisive": _plain(value.decisive)}
    return value


def board_sha256(board: Board) -> str:
    """The SHA-256 of the canonical Board's JSON: every part sorted by its identity, keys sorted, no whitespace between
    tokens."""
    _a_board(board, "board_sha256()")
    ordered = canonical(board)
    document = {name: [{field: _plain(getattr(item, field)) for field in item.__dataclass_fields__} for item in getattr(ordered, name)]
                for name, _ in IDENTITIES}
    return hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
