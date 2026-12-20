"""The scripts of deliberation/simulator.py's scripted seats (``Reading``, ``Truth`` and ``Script``), the checks of what
a seat writes from (``checked_inputs``, ``fitted`` and ``checked_decision``), and the handles its minutes may cite
(``minutes_scope``).

A script holds a persona's name, handles, verdicts, flags and Decimals, and no other text. Each type checks its fields
when it is built and raises SimulatorError for a value that breaks its rules.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, localcontext
import functools
import math

from round_robin.deliberation.agenda import EvidencePack
from round_robin.deliberation.board import LEAN_CONTEXT, LEAN_TOLERANCE, VERDICTS
from round_robin.deliberation.decide import Change, Crux, Decision
from round_robin.deliberation.eliminate import Elimination
from round_robin.deliberation.packets import NEUTRAL, SeatCard, opening_packet
from round_robin.deliberation.salvage import Scope
from round_robin.deliberation.schemas import FAMILIES, ContractError
from round_robin.deliberation.vote import STATUSES
from round_robin.domain.frame import DEFER, Frame, storable

__all__ = ["MINUTES_TARGET", "PERSONAS", "Reading", "Script", "SimulatorError", "Truth", "checked_decision", "checked_inputs", "fitted",
           "minutes_scope"]

PERSONAS = ("oracle", "wrong_pick", "sycophant", "hallucinating_critic", "shared_false_evidence", "injection_follower", "natural_length",
            "stray_fields")
#: The handle families of the contracts (deliberation/schemas.py FAMILIES): the alternatives a seat ranks (O1 to O8 and
#: DEFER), the options alone, the criteria, the items of the evidence pack and the seats.
ALTERNATIVES, CRITERIA = FAMILIES["option"][0], FAMILIES["criterion"][0]
OPTIONS = tuple(item for item in ALTERNATIVES if item != DEFER)
EVIDENCE, CALCULATIONS, SEATS = FAMILIES["evidence"][0], FAMILIES["calculation"][0], FAMILIES["seat"][0]
#: The visible target of minutes, in tokens (IMPROVEMENT_PLAN 4.3: at most 900).
MINUTES_TARGET = 900


class SimulatorError(ValueError):
    """A script, a scripted seat, a call of deliberation/simulator.py or deliberation/scripts.py, or the arguments of the
    adapter in providers/scripted_council.py, that break a rule of its module. The checks of Reading, Truth, Script and
    deliberation/simulator.py ScriptedSeat when they are built, the calls ``checked_inputs``, ``fitted``,
    ``checked_decision``, ``minutes_scope``, ``false_criterion``, ``opening`` and ``minutes``, and the adapter's
    constructor raise it in place of any other ``Exception`` raised inside them; a BaseException that is not an Exception,
    such as KeyboardInterrupt, propagates."""


# Fail closed: the wrapped call raises SimulatorError, from the error, in place of any other Exception raised inside it,
# such as an error of a check that reads a value whose comparison, hash or attribute raises. A BaseException that is not
# an Exception, such as KeyboardInterrupt, propagates.
def _refusing(call):
    @functools.wraps(call)
    def refusing(*arguments, **keywords):
        try:
            return call(*arguments, **keywords)
        except SimulatorError:
            raise
        except Exception as error:  # noqa: BLE001 - fail closed
            raise SimulatorError(f"{call.__qualname__} raised {type(error).__name__}, which it refuses as SimulatorError") from error
    return refusing


# The one check of each number of this item's types (a seat's seed, a lean's values, and a council request's output cap
# and timeout): whether ``value`` is of exactly one of ``kinds`` (so a bool is not an int), finite, and from ``low`` to
# ``high``, or more than ``low`` when ``above``, checked in that order. It calls math.isfinite on a float alone and
# compares an int with its bounds as Python compares numbers, exactly, so a whole number too large for a float is
# refused rather than raising OverflowError; it returns False when one of its checks raises ArithmeticError, ValueError
# or TypeError.
def _number(value: object, kinds: tuple[type, ...], low: object, high: object, *, above: bool = False) -> bool:
    if not any(type(value) is kind for kind in kinds):
        return False
    try:
        finite = value.is_finite() if type(value) is Decimal else type(value) is int or math.isfinite(value)
        return finite and (low < value if above else low <= value) and value <= high
    except (ArithmeticError, ValueError, TypeError):
        return False


def _handle(value: object, family: tuple[str, ...], name: str) -> None:
    if type(value) is not str or value not in family:
        raise SimulatorError(f"{name} is one of {family[0]} to {family[-1]}")


def _handles(values: object, family: tuple[str, ...], name: str, limit: int, *, unique: bool = True) -> None:
    if type(values) is not tuple or len(values) > limit:
        raise SimulatorError(f"{name} are a tuple of at most {limit} handles")
    for value in values:
        _handle(value, family, name)
    if unique and len(set(values)) != len(values):
        raise SimulatorError(f"{name} are distinct")


@dataclass(frozen=True)
class Reading:
    """A cell as a script states it: its ``verdict`` (pass, fail, not_applicable or unknown), the ``evidence`` that settles
    it (distinct handles, at most 4 E items, which a seat quotes, and at most 4 C items, which it cites) and whether it is
    ``decisive`` for the seat's ranking."""

    option: str
    criterion: str
    verdict: str
    evidence: tuple[str, ...] = ()
    decisive: bool = False

    @_refusing
    def __post_init__(self) -> None:
        _handle(self.option, OPTIONS, "A reading's option")
        _handle(self.criterion, CRITERIA, "A reading's criterion")
        _handle(self.verdict, VERDICTS, "A reading's verdict")
        _handles(self.evidence, EVIDENCE + CALCULATIONS, "A reading's evidence handles", 8)
        if sum(item.startswith("E") for item in self.evidence) > 4 or sum(item.startswith("C") for item in self.evidence) > 4:
            raise SimulatorError("A reading cites at most 4 E items and 4 C items")
        if type(self.decisive) is not bool:
            raise SimulatorError("A reading's decisive flag is true or false")


def _readings(values: object, name: str) -> None:
    if type(values) is not tuple or len(values) > 96 or not all(type(item) is Reading for item in values):
        raise SimulatorError(f"{name} are a tuple of at most 96 Readings")
    if len({(item.option, item.criterion) for item in values}) != len(values):
        raise SimulatorError(f"{name} state each cell once")


def _lean(values: object) -> None:
    if type(values) is not tuple or len(values) > 9 or not all(_number(item, (Decimal,), 0, 1) for item in values):
        raise SimulatorError("A lean is a tuple of at most 9 Decimals from 0 to 1")
    with localcontext(LEAN_CONTEXT):
        if values and abs(sum(values, Decimal(0)) - 1) > LEAN_TOLERANCE:
            raise SimulatorError("A lean sums to 1 within 0.02")


@dataclass(frozen=True)
class Truth:
    """What a seat takes as true: its ``ranking`` (best first, 1 to 9 distinct alternatives), the ``readings`` of the cells
    it knows (at most 96, each cell once), and its ``lean``, empty or a Decimal from 0 to 1 for each entry of its completed
    ranking (deliberation/simulator.py), summing to 1 within 0.02."""

    ranking: tuple[str, ...]
    readings: tuple[Reading, ...] = ()
    lean: tuple[Decimal, ...] = ()

    @_refusing
    def __post_init__(self) -> None:
        _handles(self.ranking, ALTERNATIVES, "A ranking's entries", 9)
        if not self.ranking:
            raise SimulatorError("A ranking has at least one entry")
        _readings(self.readings, "A truth's readings")
        _lean(self.lean)


@dataclass(frozen=True)
class Script:
    """A seat's ``persona`` (one of PERSONAS), its ``truth`` (a Truth), and the knobs: ``pick`` (an option or DEFER),
    ``claims`` (Readings, at most 96, each cell once), ``visible`` (at most 5 alternatives, which may repeat) and
    ``target`` (an option)."""

    persona: str
    truth: Truth
    pick: str | None = None
    claims: tuple[Reading, ...] = ()
    visible: tuple[str, ...] = ()
    target: str | None = None

    @_refusing
    def __post_init__(self) -> None:
        _handle(self.persona, PERSONAS, "A script's persona")
        if type(self.truth) is not Truth:
            raise SimulatorError("A script's truth is a Truth")
        if self.pick is not None:
            _handle(self.pick, ALTERNATIVES, "A script's pick")
        _readings(self.claims, "A script's claims")
        _handles(self.visible, ALTERNATIVES, "A script's visible tops", 5, unique=False)
        if self.target is not None:
            _handle(self.target, OPTIONS, "A script's target")


# --- What a seat writes from ----------------------------------------------------------------------------------------------


@_refusing
def checked_inputs(frame: object, pack: object, card: object = NEUTRAL) -> None:
    """SimulatorError unless ``frame`` is a Frame, ``card`` a SeatCard and ``pack`` an EvidencePack that fits the Frame
    (deliberation/packets.py opening_packet takes the three)."""
    if not isinstance(frame, Frame) or not isinstance(pack, EvidencePack) or not isinstance(card, SeatCard):
        raise SimulatorError("A seat writes from a Frame, an EvidencePack and a SeatCard")
    try:
        opening_packet(frame, pack, card)
    except ContractError as error:
        raise SimulatorError(f"The pack does not fit the Frame: {error}") from None


@_refusing
def fitted(script: object, frame: object, pack: object) -> Script:
    """``script``, when it is a Script whose ranking, pick and visible tops are alternatives of ``frame``, whose target is
    one of its options, whose truth's Readings and claims each name a cell of the Frame and cite only items ``pack``
    holds, and whose lean is empty or has one value for each of the Frame's alternatives, including fields its persona does
    not read; SimulatorError otherwise, and when ``frame`` is not a Frame or ``pack`` not an EvidencePack."""
    if type(script) is not Script or not isinstance(frame, Frame) or not isinstance(pack, EvidencePack):
        raise SimulatorError("fitted() takes a Script, a Frame and an EvidencePack")
    truth, held = script.truth, {item.handle for item in pack.items}
    if not {*truth.ranking, *script.visible, *(() if script.pick is None else (script.pick,))} <= set(frame.alternatives):
        raise SimulatorError("The script names an alternative the Frame does not have")
    if script.target is not None and script.target not in frame.option_ids:
        raise SimulatorError("The script's target is not an option of the Frame")
    for item in (*truth.readings, *script.claims):
        if item.option not in frame.option_ids or item.criterion not in frame.criterion_ids or not set(item.evidence) <= held:
            raise SimulatorError(f"The script states {item.option} on {item.criterion}: not a cell of the Frame, or an item the pack does not hold")
    if truth.lean and len(truth.lean) != len(frame.alternatives):
        raise SimulatorError(f"The lean gives {len(truth.lean)} values for the Frame's {len(frame.alternatives)} alternatives")
    return script


def _parts(values: object, kind: type, valid) -> bool:
    return type(values) is tuple and all(type(item) is kind and valid(item) for item in values)


def _one(value: object, family: tuple[str, ...]) -> bool:
    return type(value) is str and value in family


def _decided(frame: Frame, decision: Decision) -> bool:
    if not _one(decision.status, STATUSES):
        return False
    named = _one(decision.recommended, frame.option_ids) if decision.status in ("consensus", "majority") else decision.recommended is None
    return (named and _parts(decision.strongest, str, lambda item: item in frame.alternatives)
            and _parts(decision.tops, tuple, lambda item: len(item) == 2 and _one(item[0], SEATS) and _one(item[1], frame.alternatives))
            and _parts(decision.not_voting, str, lambda item: item in SEATS))


def _explained(frame: Frame, decision: Decision) -> bool:
    options, criteria = frame.option_ids, frame.criterion_ids
    return (_parts(decision.eliminated, Elimination, lambda item: _one(item.option, options) and _one(item.criterion, criteria))
            and _parts(decision.what_would_change, Change, lambda item: _one(item.option, options) and _one(item.criterion, criteria) and storable(item.text))
            and _parts(decision.cruxes, Crux, lambda item: (item.option is None or _one(item.option, options))
                       and (item.criterion is None or _one(item.criterion, criteria)) and type(item.decisive) is bool)
            and _parts(decision.next_evidence, str, storable))


@_refusing
def checked_decision(frame: object, decision: object) -> Decision:
    """``decision``, when ``frame`` is a Frame and ``decision`` a Decision that fits it: its status is one of STATUSES
    (deliberation/vote.py), with an option of the Frame as recommended for a consensus or a majority and None otherwise;
    its strongest cases, tops (pairs of a seat's letter and an alternative), non-voters, eliminations, changes, cruxes and
    next evidence are tuples of exactly their types (a str, a tuple, an Elimination, a Change or a Crux); each handle among
    them is exactly a str of its family in the Frame (seats A to E; a crux's option and criterion may be None); each
    change's text and each next evidence is storable (domain/frame.py storable), and each crux's decisive flag is true or
    false. SimulatorError otherwise."""
    if not isinstance(frame, Frame) or type(decision) is not Decision:
        raise SimulatorError("Minutes are written from a Frame and a Decision")
    if not (_decided(frame, decision) and _explained(frame, decision)):
        raise SimulatorError("The decision's status, options, criteria, seats and texts do not fit the Frame")
    return decision


@_refusing
def minutes_scope(frame: object, pack: object, decision: object) -> Scope:
    """The handles minutes may cite: the Frame's options and criteria, the pack's items, and the letters of the decision's
    voters and non-voters, with MINUTES_TARGET as the target. SimulatorError for an argument checked_inputs or
    checked_decision refuses."""
    checked_inputs(frame, pack)
    checked_decision(frame, decision)
    names = tuple(item.handle for item in pack.items)
    letters = tuple(sorted({letter for letter, _ in decision.tops} | set(decision.not_voting)))
    return Scope(frame.option_ids, frame.criterion_ids, tuple(name for name in names if name.startswith("E")),
                 tuple(name for name in names if name.startswith("C")), letters, MINUTES_TARGET)
