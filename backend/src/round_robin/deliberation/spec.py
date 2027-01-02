"""Protocol specs (IMPROVEMENT_PLAN 3.5): each Council protocol as immutable data, identified by the SHA-256 of its document.

A ProtocolSpec is built from its document alone: the canonical JSON of a dict (``spec_document``: keys sorted, no spaces,
ASCII), at most 16,384 characters. ``spec_hash`` is the SHA-256 of the document's bytes. Its keys, each required and none
other allowed:

- ``spec_id``: at most 64 characters: words of lower-case ASCII letters and digits joined by hyphens, the first beginning
  with a letter, followed by ``-v`` and a version from 1 to 9999 with no leading zero, as in ``council-quick-v1``;
- ``protocol_version``: ``council-v1``; ``depth``: ``quick``; ``decision_rule``: deliberation/decide.py RULE_VERSION;
- ``seats``: one to five, lettered A, B and so on in order, each with a lens card that ``CARDS`` holds, named by its lens
  and version, with the card's SHA-256 (``card_sha256``);
- ``gates``: the ``quorum``, which is deliberation/vote.py QUORUM and at most the number of seats, and ``owner_pauses``,
  0 or 1;
- ``stages``: ``opening``, then optionally ``minutes``, each with its contract (deliberation/schemas.py) and the
  contract's pinned SHA-256, its ``calls`` (one for each seat at the opening, one at the minutes), its ``effort`` (low,
  medium or high), ``max_output_tokens`` (1 to 1,000,000), ``ceiling_seconds`` (1 to 3,600), and its ``repairs`` and
  ``failovers`` for each contribution (0 or 1);
- ``active_seconds``: 1 to 86,400, and at least each stage's ceiling.

Every number is a JSON whole number checked by one function, ``_whole``. ProtocolSpec, its parts (SpecSeat, Gates and
Stage), card_sha256, spec_document, registry_with, current_spec, pinned_spec and ProtocolSpec.stage raise SpecError for
an argument's value they refuse, and in place of any other Exception raised inside them; ProtocolSpec, its parts and
verify_spec raise TypeError when their arguments do not match their parameters; verify_spec returns False where
pinned_spec raises SpecError. A council run is to pin ``ProtocolSpec.pin`` (its protocol version, id and hash),
and ``pinned_spec`` gives the released spec a run's configuration pins. ``SPECS`` holds the released specs by id, and
``registry_with`` refuses an id it already holds, so a change to a spec is released as a new spec with a new id.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import wraps
import hashlib
import json
import re
from types import MappingProxyType

from round_robin.deliberation.decide import RULE_VERSION
from round_robin.deliberation.packets import NEUTRAL, SeatCard
from round_robin.deliberation.schemas import MINUTES, OPENING, SCHEMA_SHA256
from round_robin.deliberation.vote import QUORUM

__all__ = ["CARDS", "CURRENT_SPECS", "DEPTHS", "EFFORTS", "PIN_KEYS", "PROTOCOL_VERSIONS", "SPECS", "STAGES", "Gates", "ProtocolSpec", "SpecError",
           "SpecSeat", "Stage", "card_sha256", "current_spec", "pinned_spec", "registry_with", "spec_document", "verify_spec"]

PROTOCOL_VERSIONS = ("council-v1",)
#: The depths whose stages have contracts: Standard and Deep's exchange stages have none yet.
DEPTHS = ("quick",)
EFFORTS = ("low", "medium", "high")
#: Each stage, in the order a spec lists them, with the contract its contributions answer.
STAGES = MappingProxyType({"opening": OPENING, "minutes": MINUTES})
LETTERS = "ABCDE"
SPEC_ID = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*-v[1-9][0-9]{0,3}")
MAX_DOCUMENT, MAX_SPEC_ID = 16_384, 64
#: The largest output cap, time ceiling and active time a spec may state.
MAX_OUTPUT_TOKENS, MAX_CEILING_SECONDS, MAX_ACTIVE_SECONDS = 1_000_000, 3_600, 86_400
#: What a run's configuration pins of its spec.
PIN_KEYS = ("protocol_version", "spec_id", "spec_hash")
#: The lens cards a seat may hold, by lens and version.
CARDS = MappingProxyType({(NEUTRAL.lens, NEUTRAL.version): NEUTRAL})


class SpecError(ValueError):
    """A protocol spec, or a part of one, that breaks a rule of this module, or a call of it given an argument it refuses."""


def _refusing(call: Callable) -> Callable:
    @wraps(call)
    def refused(*arguments, **keywords):
        try:
            return call(*arguments, **keywords)
        except SpecError:
            raise
        except Exception as error:
            raise SpecError(f"{call.__name__} refused its arguments: {type(error).__name__}") from error
    return refused


def _whole(value: object, low: int, high: int, name: str) -> int:
    if type(value) is not int or not low <= value <= high:
        raise SpecError(f"{name} is a whole number from {low} to {high}")
    return value


def _one_of(value: object, words: tuple[str, ...], name: str) -> str:
    if type(value) is not str or value not in words:
        raise SpecError(f"{name} is one of: {', '.join(words)}")
    return value


def _keys(value: object, keys: tuple[str, ...], name: str) -> dict:
    if type(value) is not dict or set(value) != set(keys):
        raise SpecError(f"{name} has exactly the keys {', '.join(sorted(keys))}")
    return value


@_refusing
def card_sha256(card: SeatCard) -> str:
    """The SHA-256 of a lens card's lens, version, text and findings, as canonical JSON."""
    if type(card) is not SeatCard:
        raise SpecError("card_sha256() takes a SeatCard")
    body = {"findings": card.findings, "lens": card.lens, "text": card.text, "version": card.version}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()


@dataclass(frozen=True)
class SpecSeat:
    """A seat of a spec: its letter and its lens card."""

    seat: str
    lens: str
    lens_version: str
    card_sha256: str

    @_refusing
    def __post_init__(self) -> None:
        _one_of(self.seat, tuple(LETTERS), "A seat")
        if type(self.lens) is not str or type(self.lens_version) is not str or (self.lens, self.lens_version) not in CARDS:
            raise SpecError(f"Seat {self.seat}'s lens card is not one of CARDS")
        if self.card_sha256 != card_sha256(CARDS[(self.lens, self.lens_version)]):
            raise SpecError(f"Seat {self.seat}'s card_sha256 is not its card's")


@dataclass(frozen=True)
class Gates:
    quorum: int
    owner_pauses: int

    @_refusing
    def __post_init__(self) -> None:
        if _whole(self.quorum, 1, len(LETTERS), "The quorum") != QUORUM:
            raise SpecError(f"The quorum is board-decision-v2's, {QUORUM}")
        _whole(self.owner_pauses, 0, 1, "owner_pauses")


@dataclass(frozen=True)
class Stage:
    """A stage of a spec: its contract, its calls, its effort and output cap, its time ceiling, and the repairs and
    failovers each of its contributions may take."""

    stage: str
    contract: str
    contract_sha256: str
    calls: int
    effort: str
    max_output_tokens: int
    ceiling_seconds: int
    repairs: int
    failovers: int

    @_refusing
    def __post_init__(self) -> None:
        _one_of(self.stage, tuple(STAGES), "A stage")
        if self.contract != STAGES[self.stage] or self.contract_sha256 != SCHEMA_SHA256[self.contract]:
            raise SpecError(f"The {self.stage} stage answers {STAGES[self.stage]}, pinned by its SHA-256")
        _whole(self.calls, 1, len(LETTERS), f"The {self.stage} stage's calls")
        _one_of(self.effort, EFFORTS, f"The {self.stage} stage's effort")
        _whole(self.max_output_tokens, 1, MAX_OUTPUT_TOKENS, f"The {self.stage} stage's max_output_tokens")
        _whole(self.ceiling_seconds, 1, MAX_CEILING_SECONDS, f"The {self.stage} stage's ceiling_seconds")
        _whole(self.repairs, 0, 1, f"The {self.stage} stage's repairs")
        _whole(self.failovers, 0, 1, f"The {self.stage} stage's failovers")


def _refuse_constant(name: str):
    raise SpecError(f"A spec holds no {name}")


def _refuse_float(text: str):
    raise SpecError("A spec's numbers are whole numbers")


def _pairs(pairs: list[tuple[str, object]]) -> dict:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise SpecError("A spec's document repeats a key")
    return found


def _parsed(document: object) -> dict:
    if type(document) is not str or not document.isascii() or not 0 < len(document) <= MAX_DOCUMENT:
        raise SpecError(f"A spec is an ASCII JSON document of at most {MAX_DOCUMENT:,} characters")
    body = json.loads(document, object_pairs_hook=_pairs, parse_constant=_refuse_constant, parse_float=_refuse_float)
    if type(body) is not dict or spec_document(body) != document:
        raise SpecError("A spec is the canonical JSON of an object: keys sorted, no spaces")
    return body


def _parts(body: dict) -> tuple[tuple[SpecSeat, ...], Gates, tuple[Stage, ...]]:
    if type(body["seats"]) is not list or not 1 <= len(body["seats"]) <= len(LETTERS):
        raise SpecError(f"A spec has 1 to {len(LETTERS)} seats")
    if type(body["stages"]) is not list or not 1 <= len(body["stages"]) <= len(STAGES):
        raise SpecError(f"A spec has 1 to {len(STAGES)} stages")
    seats = tuple(SpecSeat(**_keys(item, tuple(SpecSeat.__dataclass_fields__), "A seat")) for item in body["seats"])
    stages = tuple(Stage(**_keys(item, tuple(Stage.__dataclass_fields__), "A stage")) for item in body["stages"])
    return seats, Gates(**_keys(body["gates"], tuple(Gates.__dataclass_fields__), "The gates")), stages


def _check(spec: ProtocolSpec) -> None:
    if tuple(seat.seat for seat in spec.seats) != tuple(LETTERS[:len(spec.seats)]):
        raise SpecError("A spec's seats are lettered A, B and so on, in order")
    if spec.gates.quorum > len(spec.seats):
        raise SpecError("A spec has at least as many seats as its quorum")
    names = tuple(stage.stage for stage in spec.stages)
    if names != tuple(name for name in STAGES if name in names) or names[0] != "opening":
        raise SpecError(f"A spec's stages are, in order, {' and '.join(STAGES)}, the opening first, each once")
    for stage in spec.stages:
        if stage.calls != (len(spec.seats) if stage.stage == "opening" else 1):
            raise SpecError(f"The {stage.stage} stage makes one call for {'each seat' if stage.stage == 'opening' else 'the clerk'}")
    if spec.active_seconds < max(stage.ceiling_seconds for stage in spec.stages):
        raise SpecError("A spec's active_seconds hold each of its stages' ceilings")


@dataclass(frozen=True)
class ProtocolSpec:
    """A protocol spec: its document, exactly as given, and the values read from it (see the module's docstring). Two specs
    are equal when their documents are."""

    document: str
    spec_id: str = field(init=False, compare=False)
    protocol_version: str = field(init=False, compare=False)
    depth: str = field(init=False, compare=False)
    decision_rule: str = field(init=False, compare=False)
    seats: tuple[SpecSeat, ...] = field(init=False, compare=False)
    gates: Gates = field(init=False, compare=False)
    stages: tuple[Stage, ...] = field(init=False, compare=False)
    active_seconds: int = field(init=False, compare=False)
    spec_hash: str = field(init=False, compare=False)

    @_refusing
    def __post_init__(self) -> None:
        body = _keys(_parsed(self.document), ("spec_id", "protocol_version", "depth", "decision_rule", "seats", "gates", "stages", "active_seconds"),
                     "A spec")
        if type(body["spec_id"]) is not str or len(body["spec_id"]) > MAX_SPEC_ID or not SPEC_ID.fullmatch(body["spec_id"]):
            raise SpecError("A spec's id is lower-case words joined by hyphens with a version, such as council-quick-v1")
        _one_of(body["protocol_version"], PROTOCOL_VERSIONS, "A spec's protocol_version")
        _one_of(body["depth"], DEPTHS, "A spec's depth")
        _one_of(body["decision_rule"], (RULE_VERSION,), "A spec's decision_rule")
        seats, gates, stages = _parts(body)
        values = {**{name: body[name] for name in ("spec_id", "protocol_version", "depth", "decision_rule")}, "seats": seats, "gates": gates,
                  "stages": stages, "active_seconds": _whole(body["active_seconds"], 1, MAX_ACTIVE_SECONDS, "active_seconds"),
                  "spec_hash": hashlib.sha256(self.document.encode("ascii")).hexdigest()}
        for name, value in values.items():
            object.__setattr__(self, name, value)
        _check(self)

    @property
    def pin(self) -> dict[str, str]:
        """What a council run is to pin: its protocol version, its id and its hash."""
        return {"protocol_version": self.protocol_version, "spec_id": self.spec_id, "spec_hash": self.spec_hash}

    @_refusing
    def stage(self, name: str) -> Stage:
        """The stage of that name; SpecError when the spec has none."""
        found = next((stage for stage in self.stages if type(name) is str and stage.stage == name), None)
        if found is None:
            raise SpecError("The spec has no stage of that name")
        return found


@_refusing
def spec_document(body: Mapping) -> str:
    """The canonical JSON of a dict (keys sorted, no spaces, ASCII), the form a spec's document takes."""
    if type(body) is not dict:
        raise SpecError("spec_document() takes a dict")
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _checked_registry(registry: object) -> dict[str, ProtocolSpec]:
    if not isinstance(registry, Mapping):
        raise SpecError("A registry is a mapping of spec ids to specs")
    entries = dict(registry.items())
    if any(type(spec) is not ProtocolSpec or type(key) is not str or key != spec.spec_id for key, spec in entries.items()):
        raise SpecError("A registry maps each spec's id to the spec")
    return entries


@_refusing
def registry_with(registry: Mapping[str, ProtocolSpec], *specs: ProtocolSpec) -> Mapping[str, ProtocolSpec]:
    """``registry`` with ``specs`` added, as a new immutable mapping; SpecError for an id it already holds or that ``specs``
    repeats, so it never replaces a spec."""
    entries = _checked_registry(registry)
    for spec in specs:
        if type(spec) is not ProtocolSpec:
            raise SpecError("registry_with() adds ProtocolSpecs")
        if spec.spec_id in entries:
            raise SpecError(f"Spec {spec.spec_id} is already released; release a change as a new version")
        entries[spec.spec_id] = spec
    return MappingProxyType(entries)


#: council-quick-v1's document: three seats with the neutral card (deliberation/packets.py NEUTRAL) and one opening stage,
#: with Quick's effort and output cap for an opening (IMPROVEMENT_PLAN 4.3: low, 16,000), its ceiling (4.5: the least of
#: 240 s and 20 s + 16,000 / 50 s), Quick's active time (2.9: 5 minutes) and board-decision-v2's quorum (2.8, rule 2); it
#: has no minutes stage, and no repair, failover or owner pause.
_COUNCIL_QUICK_V1 = {
    "spec_id": "council-quick-v1", "protocol_version": "council-v1", "depth": "quick", "decision_rule": "board-decision-v2",
    "seats": [{"seat": letter, "lens": "neutral", "lens_version": "neutral-v1",
               "card_sha256": "c8c71e054c08764c6f5c37a4f4ddbd40b58efc96f5724c7a3848f95091411450"} for letter in "ABC"],
    "gates": {"quorum": 2, "owner_pauses": 0},
    "stages": [{"stage": "opening", "contract": "rr_opening_v1", "contract_sha256": "7c219cf5ad53b5665bc8f6418e6c3c18d4aab7ef2eff5c6bb44fa7d9c325c0cc",
                "calls": 3, "effort": "low", "max_output_tokens": 16_000, "ceiling_seconds": 240, "repairs": 0, "failovers": 0}],
    "active_seconds": 300,
}
#: council-quick-v2's document (docs/adr/0030): council-quick-v1's with a minutes stage, one call of the clerk with one
#: repair and no failover, at the clerk's effort and output cap (IMPROVEMENT_PLAN 4.3: low, 8,000) and ceiling (4.5: 180 s).
_COUNCIL_QUICK_V2 = {
    **_COUNCIL_QUICK_V1, "spec_id": "council-quick-v2",
    "stages": [*_COUNCIL_QUICK_V1["stages"],
               {"stage": "minutes", "contract": "rr_minutes_v1", "contract_sha256": "6871ea797475fe9ac04893428c05f52754f0b3f8ea53ca7fba482e72c23294db",
                "calls": 1, "effort": "low", "max_output_tokens": 8_000, "ceiling_seconds": 180, "repairs": 1, "failovers": 0}],
}
#: The released specs, by id. Never edit or remove one: a council run is to execute the spec it pinned.
SPECS = registry_with({}, ProtocolSpec(spec_document(_COUNCIL_QUICK_V1)), ProtocolSpec(spec_document(_COUNCIL_QUICK_V2)))
#: The spec a new council run of each depth is to pin.
CURRENT_SPECS = MappingProxyType({"quick": "council-quick-v2"})


@_refusing
def current_spec(depth: str) -> ProtocolSpec:
    """The released spec a council run of ``depth`` started now is to pin; SpecError for a depth with none."""
    if type(depth) is not str or depth not in CURRENT_SPECS:
        raise SpecError("No spec is current for that depth")
    return _checked_registry(SPECS)[CURRENT_SPECS[depth]]


@_refusing
def pinned_spec(configuration: Mapping, registry: Mapping[str, ProtocolSpec] | None = None) -> ProtocolSpec:
    """The released spec a run's configuration pins: the spec of ``registry`` (by default ``SPECS``) whose pin equals the
    configuration's protocol_version, spec_id and spec_hash. SpecError when the configuration pins none of them, or pins
    an id with another hash or protocol version, so an unknown or altered pin fails closed."""
    entries = _checked_registry(SPECS if registry is None else registry)
    if not isinstance(configuration, Mapping):
        raise SpecError("A configuration is a mapping")
    pin = {key: configuration.get(key) for key in PIN_KEYS}
    if not all(type(value) is str for value in pin.values()):
        raise SpecError("A council run's configuration pins its protocol_version, spec_id and spec_hash as text")
    spec = entries.get(pin["spec_id"])
    if spec is None or spec.pin != pin:
        raise SpecError("The configuration pins no released spec")
    return spec


def verify_spec(configuration: Mapping, registry: Mapping[str, ProtocolSpec] | None = None) -> bool:
    """Whether the configuration pins a released spec exactly (``pinned_spec``)."""
    try:
        pinned_spec(configuration, registry)
    except SpecError:
        return False
    return True
