"""Salvage of a seat's or clerk's answer, deterministic and recorded (IMPROVEMENT_PLAN 4.4, "Salvage first").

``salvage(contract, scope, answer)`` reads ``answer``, a model's text, as the JSON of one contract of
deliberation/schemas.py, keeps what it can as a contract model, and records the cases the rules below name with one of
diagnostics.py's RULES in parentheses as Diagnostics of that rule, in the order it meets them. RULE_TABLE in
backend/tests/council/test_salvage.py pins, for each kind of field, what a missing value, a value of another JSON type
and a value the field does not take record and keep.

- Not kept: an answer of more than MAX_ANSWER characters (``too_long``), one that is not valid JSON (``not_json``), one
  that Python's JSON reader cannot read for its nesting (``too_deep``), one that is not a JSON object (``not_object``),
  and minutes without a valid headline (``no_headline``). An opening that is none of the first four is kept.
- JSON numbers are read as Decimals (NaN for one whose exponent is past what a Decimal holds). A repeated key keeps its
  first value (``duplicate_key``) and a field the contract does not have is dropped (``stray_field``): an object's first
  NOTED_KEYS of each are noted by name, a key past KEY_CHARACTERS characters cut in the path, and the rest counted.
- A handle or a choice (a verdict or a status) that differs from a value of its field only in the case of its ASCII
  letters or in whitespace around it is read as that value (``normalized``).
- A kept cell, finding or point is marked unsupported (``Salvage.unsupported``) when salvage drops one of its quotes,
  calculations or cited handles, among the entries it reads, for a reason other than a repeat (``duplicate``) or the
  list's limit (``over_limit``), or finds such a list of another JSON type; a missing list marks nothing. A finding's
  options, an unknown's options and criteria and a headline's options mark nothing.
- A repeated cell (the same option and criterion), quote (the same evidence and text), ranking entry or handle in a list
  keeps its first copy (``duplicate``); findings, unknowns, questions, alternatives and points are not checked for
  repeats. Once a list holds its limit, each further entry that salvage would keep is dropped (``over_limit``); the
  entries after the first EXAMINED times the limit are not read.
- Text past its field's limit is cut to fit with TRIM_MARKER after it (a quote takes no marker): at the last space after
  its first character where it fits, or else after the last character that fits; trailing whitespace is then removed and
  the marker added (``trimmed``). NUL characters and surrogate code points are written as U+FFFD (``unstorable``). An
  essential text (the text of a quote, finding, unknown or point, a question's question, an alternative's label) that is
  empty or only whitespace after these drops its item (``blank``).
- An opening's ranking keeps the first copy of each alternative of the scope (an option or DEFER) it names. An option the
  scope does not hold is dropped (``unknown_handle``); a value that is not text, a handle of another family or other
  text shaped like a handle (one or two ASCII letters, then one to three digits, whitespace around it aside) is dropped
  (``not_a_handle``). Other text becomes an alternative, its label being the text without whitespace around it, written
  as an alternative's label is, while it is nonblank, fewer than 2 are kept and none has that label (``out_of_set``;
  ``duplicate`` when one has it). The alternatives the ranking leaves out follow its last entry, DEFER first, then the
  options in the scope's order (``ranking_completed``); a ranking with none of the scope's alternatives gives no
  position (``no_position``).
- The lean of an opening with a position is kept when it is a list of one value for each entry of the ranking as
  written, the values of the entries kept are numbers from 0 to 1, and these, with 0 for each entry salvage adds, sum to
  1 within 0.02; the Position renormalizes it (``lean_renormalized`` when the sum is not exactly 1). Any other lean of an
  opening with a position is left out (``lean_flagged``), and the ranking still counts.
- Each option and criterion of an opening's scope that no kept cell covers is recorded as not assessed
  (``not_assessed``), in the scope's order.

Salvage does not verify quotes (deliberation/quotes.py verify). The kept contribution is a contract model, so it is a
valid answer of its contract, and its position fits the scope's options and DEFER.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, localcontext
from functools import lru_cache
import json
import re

from round_robin.deliberation.board import LEAN_CONTEXT, InvalidBoard, Position
from round_robin.deliberation.diagnostics import BYTES_PER_TOKEN, ESCAPES, MAX_SIZE, Diagnostic, estimated_tokens, excerpt, quoted, repair_text, safe
from round_robin.deliberation.schemas import (CONTRACTS, FAMILIES, MINUTES, MODELS, OPENING, TRIM_MARKER, Alternative, ContractError, Minutes, Opening,
                                              Slot, Spec, slots)
from round_robin.domain.frame import DEFER, storable

__all__ = ["EXAMINED", "KEY_CHARACTERS", "MAX_ANSWER", "Salvage", "Scope", "salvage"]

#: The most characters salvage reads.
MAX_ANSWER = 2_000_000
#: How many times a list's limit salvage reads of it.
EXAMINED = 4
#: How many stray or repeated keys of one object are noted one by one.
NOTED_KEYS = 16
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
#: The most characters of a key that a diagnostic's path writes.
KEY_CHARACTERS = 40
#: Text shaped like a handle: one or two ASCII letters, then one to three digits.
HANDLE_SHAPED = re.compile(r"[A-Za-z]{1,2}[0-9]{1,3}")
VALUES = {name: frozenset(values) for name, (values, _) in FAMILIES.items()}
#: Every handle of every family. A handle or a choice is matched in either case of its ASCII letters because Anthropic
#: documents that a returned enum value may differ from the schema's only in capitalization (platform.claude.com,
#: Troubleshooting structured outputs, "An enum value has different capitalization", read 2026-12-19); every value is
#: ASCII, and no two values of a field differ only in case. Matching it with whitespace around it is this module's own
#: choice.
HANDLES = frozenset().union(*VALUES.values())
ALL_HANDLES = tuple(sorted(HANDLES))


@lru_cache(maxsize=None)
def _family_values(families: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(handle for family in families for handle in FAMILIES[family][0])


@lru_cache(maxsize=None)
def _folded(values: tuple[str, ...]) -> tuple[frozenset[str], dict[str, str]]:
    """The values, and each by its lower-case form."""
    return frozenset(values), {value.lower(): value for value in values}


RANKING = Spec("ranking", 9, ("option",), defer=True)
#: An alternative's label, the slot an out-of-set ranking entry is written into.
LABEL = next(slot for slot in slots(Alternative) if slot.name == "label")
ABSENT, DROP = object(), object()


@dataclass(frozen=True)
class Scope:
    """The handles an answer may cite: the Frame's ``options`` in its order (O1 to O8), its ``criteria``, the pack's
    ``evidence`` and ``calculations`` handles, the meeting's ``seats``, and the answer's visible ``target`` in tokens.
    ContractError unless each is a tuple of distinct handles of its family (options without DEFER) and the target a whole
    number from 0 to MAX_SIZE."""

    options: tuple[str, ...]
    criteria: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    calculations: tuple[str, ...] = ()
    seats: tuple[str, ...] = ()
    target: int = 0

    def __post_init__(self) -> None:
        for name, family in (("options", "option"), ("criteria", "criterion"), ("evidence", "evidence"), ("calculations", "calculation"), ("seats", "seat")):
            values = getattr(self, name)
            if type(values) is not tuple or not all(type(item) is str and item in VALUES[family] and item != DEFER for item in values) \
                    or len(set(values)) != len(values):
                raise ContractError(f"A scope's {name} are a tuple of distinct {family} handles" + (" other than DEFER" if family == "option" else ""))
        if type(self.target) is not int or not 0 <= self.target <= MAX_SIZE:
            raise ContractError(f"A scope's target is a whole number of tokens from 0 to {MAX_SIZE:,}")

    @property
    def alternatives(self) -> tuple[str, ...]:
        """What a seat ranks: the options in order, then DEFER."""
        return (*self.options, DEFER)


def _allowed(scope: Scope, spec: Spec) -> tuple[str, ...]:
    """The handles of the scope a field of ``spec`` takes, in the order of its families."""
    found = {"option": scope.alternatives if spec.defer else scope.options, "criterion": scope.criteria, "evidence": scope.evidence,
             "calculation": scope.calculations, "seat": scope.seats}
    return tuple(handle for family in spec.families for handle in found[family])


@dataclass(frozen=True)
class Salvage:
    """What salvage kept of an answer (see the module's docstring): ``contribution`` (None when the answer is not kept),
    the ``actions``, the paths in the contribution of the items marked unsupported, an opening's cells ``not_assessed``
    and its ``position``, the answer's estimated ``tokens`` (diagnostics.py estimated_tokens; for an answer of more than
    MAX_ANSWER characters, its characters divided by BYTES_PER_TOKEN and rounded up, which is at most that estimate; at
    most MAX_SIZE) and its scope's visible ``target``. ContractError when a field does not have that type."""

    contract: str
    contribution: Opening | Minutes | None
    actions: tuple[Diagnostic, ...]
    unsupported: tuple[str, ...] = ()
    not_assessed: tuple[tuple[str, str], ...] = ()
    position: Position | None = None
    tokens: int = 0
    target: int = 0

    def __post_init__(self) -> None:
        if type(self.contract) is not str or self.contract not in CONTRACTS:
            raise ContractError(f"A salvage's contract is one of {', '.join(CONTRACTS)}")
        model = MODELS[self.contract]
        checks = (("contribution", self.contribution is None or isinstance(self.contribution, model), f"None or a {model.__name__}"),
                  ("actions", type(self.actions) is tuple and all(isinstance(item, Diagnostic) for item in self.actions), "a tuple of Diagnostic"),
                  ("unsupported paths", type(self.unsupported) is tuple and all(storable(item) for item in self.unsupported), "a tuple of text"),
                  ("cells not assessed", _pairs_of_text(self.not_assessed), "a tuple of (option, criterion) pairs"),
                  ("position", self.position is None or isinstance(self.position, Position), "None or a Position"),
                  ("sizes", all(type(value) is int and 0 <= value <= MAX_SIZE for value in (self.tokens, self.target)), f"whole numbers from 0 to {MAX_SIZE:,}"))
        for name, valid, what in checks:
            if not valid:
                raise ContractError(f"A salvage's {name}: {what}")

    @property
    def kept(self) -> bool:
        return self.contribution is not None

    @property
    def usable(self) -> bool:
        """Whether the contribution can serve its stage: an opening with a position, or minutes that are kept."""
        return self.position is not None if self.contract == OPENING else self.kept

    def repair(self) -> str:
        """The repair turn for this answer (deliberation/diagnostics.py repair_text)."""
        return repair_text(self.actions, self.tokens, self.target)


def _pairs_of_text(values: object) -> bool:
    return type(values) is tuple and all(type(item) is tuple and len(item) == 2 and all(storable(part) for part in item) for item in values)


class _Object(dict):
    """A JSON object as salvage reads it: each key's first value, and the keys it repeats."""

    repeated: tuple[str, ...] = ()


def _pairs(pairs: list[tuple[str, object]]) -> _Object:
    found, repeated = _Object(), []
    for key, value in pairs:
        if key in found:
            repeated.append(key)
        else:
            found[key] = value
    found.repeated = tuple(repeated)
    return found


class _Run:
    """One salvage's scope and actions."""

    def __init__(self, scope: Scope) -> None:
        self.scope, self.actions = scope, []

    def note(self, rule: str, path: str, value: object = ABSENT, allowed: tuple[str, ...] = (), detail: str = "") -> None:
        self.actions.append(Diagnostic(rule, path, "" if value is ABSENT else excerpt(value), allowed, detail))


def _key_path(path: str, key: str) -> str:
    """``path`` then ``key``: ``.key`` for an identifier of at most KEY_CHARACTERS characters; any other key as a JSON
    string in brackets (diagnostics.py quoted), cut, when it is longer, to its first KEY_CHARACTERS characters and "\u2026".
    With KEY_CHARACTERS at 40, a path salvage writes holds at most 270 characters: the longest path to an object,
    "$.findings[47].quotes[15]", 2 brackets and 2 quotes, 6 characters for each of the key's 40 (json.dumps's longest
    escape of one character, "\\u001f", and quoted's of a line break, "\\u2028", are 6) and "\u2026"."""
    if len(key) <= KEY_CHARACTERS and IDENTIFIER.fullmatch(key):
        return f"{path}.{key}"
    shown = key[:KEY_CHARACTERS] + ("\u2026" if len(key) > KEY_CHARACTERS else "")
    return f"{path}[{quoted(shown)}]"


def _keys(names: tuple[str, ...], raw: _Object, path: str, run: _Run) -> None:
    """Notes the keys an object repeats and the keys the contract does not have, each of the first NOTED_KEYS by name."""
    strays = [key for key in raw if key not in names]
    for rule, keys, detail in (("duplicate_key", raw.repeated, "its first value is kept"), ("stray_field", strays, "it is dropped")):
        for key in keys[:NOTED_KEYS]:
            run.note(rule, _key_path(path, key), raw[key] if rule == "stray_field" else ABSENT, names if rule == "stray_field" else (), detail)
        if len(keys) > NOTED_KEYS:
            run.note(rule, path, detail=f"{len(keys) - NOTED_KEYS:,} more such keys are not listed")


def _trim(text: str, limit: int, marker: str) -> str:
    room = limit - len(marker)
    cut = text.rfind(" ", 0, room + 1)
    return (text[:cut] if cut > 0 else text[:room]).rstrip() + marker


def _absent(rule_value: object) -> str:
    return "missing" if rule_value is ABSENT else "wrong_type"


def _text(slot: Slot, value: object, path: str, run: _Run) -> object:
    spec = slot.spec
    if type(value) is not str:
        run.note(_absent(value), path, value, detail="the item is dropped" if spec.essential else "it is kept as empty text")
        return DROP if spec.essential else ""
    if not storable(value):
        run.note("unstorable", path, value, detail="each is written as U+FFFD")
        value = safe(value)
    if len(value) > spec.limit:
        run.note("trimmed", path, value, detail=f"it is cut to at most {spec.limit:,} characters" + ("" if spec.verbatim else ", ending in [trimmed]"))
        value = _trim(value, spec.limit, "" if spec.verbatim else TRIM_MARKER)
    if spec.essential and not value.strip():
        run.note("blank", path, value, detail="the item is dropped")
        return DROP
    return value


def _flag(slot: Slot, value: object, path: str, run: _Run) -> object:
    if type(value) is bool:
        return value
    run.note(_absent(value), path, value, detail="the item is dropped" if slot.spec.essential else "it is kept as false")
    return DROP if slot.spec.essential else False


def _canonical(value: str, values: tuple[str, ...]) -> str | None:
    """The one of ``values`` that ``value`` is, or differs from only in the case of its ASCII letters or in whitespace
    around it; None when there is none."""
    exact, folded = _folded(values)
    text = value.strip()
    return text if text in exact else folded.get(text.lower()) if text.isascii() else None


def _normalized(value: object, values: tuple[str, ...], path: str, run: _Run) -> object:
    """``value``, or, noted, the one of ``values`` it differs from only in the case of its ASCII letters or in whitespace
    around it."""
    if type(value) is str and value not in _folded(values)[0]:
        found = _canonical(value, values)
        if found is not None:
            run.note("normalized", path, value, detail=f"it is read as {found}")
            return found
    return value


def _choice(slot: Slot, value: object, path: str, run: _Run) -> object:
    value = _normalized(value, slot.choices, path, run)
    if type(value) is str and value in slot.choices:
        return value
    run.note("not_allowed" if type(value) is str else _absent(value), path, value, slot.choices, "the item is dropped")
    return DROP


def _handle(spec: Spec, value: object, path: str, run: _Run, detail: str) -> str | None:
    """The handle, or None, noted with ``detail``, when it is missing, not a handle of the field's families, DEFER where
    only options are allowed, or a handle the scope does not hold."""
    allowed = _allowed(run.scope, spec)
    value = _normalized(value, _family_values(spec.families), path, run)
    if value is ABSENT:
        run.note("missing", path, allowed=allowed, detail=detail)
    elif type(value) is not str or not any(value in VALUES[family] for family in spec.families):
        run.note("not_a_handle", path, value, allowed, detail)
    elif value == DEFER and not spec.defer:
        run.note("not_allowed", path, value, allowed, f"DEFER is not an option; {detail}")
    elif value not in allowed:
        run.note("unknown_handle", path, value, allowed, detail)
    else:
        return value
    return None


def _one(slot: Slot, value: object, path: str, run: _Run) -> object:
    handle = _handle(slot.spec, value, path, run, "the item is dropped")
    return DROP if handle is None else handle


def _listed(slot: Slot, value: object, path: str, run: _Run) -> list | None:
    """The entries of a list salvage reads, or None, noted, when the value is not a list."""
    if isinstance(value, list):
        window = slot.spec.limit * EXAMINED
        if len(value) > window:
            run.note("over_limit", path, detail=f"{len(value) - window:,} entries after the first {window:,} are not read")
        return value[:window]
    unsupported = slot.spec.cites and value is not ABSENT
    run.note(_absent(value), path, value, detail="it is kept as empty" + ("; the item is unsupported" if unsupported else ""))
    return None


def _handles(slot: Slot, value: object, path: str, run: _Run) -> tuple[tuple[str, ...], bool]:
    """The kept handles of a list, and whether a citation of the item was dropped."""
    entries = _listed(slot, value, path, run)
    if entries is None:
        return (), slot.spec.cites and value is not ABSENT
    kept, dropped = [], False
    detail = "it is dropped" + ("; the item is unsupported" if slot.spec.cites else "")
    for index, entry in enumerate(entries):
        handle = _handle(slot.spec, entry, f"{path}[{index}]", run, detail)
        if handle is None:
            dropped = True
        elif handle in kept:
            run.note("duplicate", f"{path}[{index}]", entry, detail="the first is kept")
        elif len(kept) == slot.spec.limit:
            run.note("over_limit", f"{path}[{index}]", entry, detail=f"the first {slot.spec.limit} are kept")
        else:
            kept.append(handle)
    return tuple(kept), slot.spec.cites and dropped


def _items(slot: Slot, value: object, path: str, run: _Run) -> tuple[tuple, tuple[bool, ...], bool]:
    """The kept items of a list, whether each had a citation dropped, and whether an item of a citing list was dropped."""
    entries = _listed(slot, value, path, run)
    if entries is None:
        return (), (), slot.spec.cites and value is not ABSENT
    kept, flags, keys, dropped = [], [], set(), False
    for index, entry in enumerate(entries):
        found = _object(slot.model, entry, f"{path}[{index}]", run)
        if found is None:
            dropped = True
            continue
        fields, flagged = found
        key = tuple(fields[name] for name in slot.model.KEY) if slot.model.KEY else None
        if key is not None and key in keys:
            run.note("duplicate", f"{path}[{index}]", detail="the first is kept")
        elif len(kept) == slot.spec.limit:
            run.note("over_limit", f"{path}[{index}]", detail=f"the first {slot.spec.limit} are kept")
        else:
            keys.add(key)
            kept.append(slot.model(**fields))
            flags.append(flagged)
    return tuple(kept), tuple(flags), slot.spec.cites and dropped


def _field(slot: Slot, value: object, path: str, run: _Run) -> tuple[object, bool, tuple[bool, ...]]:
    """A field's kept value, whether a citation of its item was dropped, and an items list's flags; DROP as the value
    when the item is dropped."""
    kind = slot.spec.kind
    if kind == "items":
        items, flags, dropped = _items(slot, value, path, run)
        return items, dropped, flags
    if kind == "handles":
        handles, dropped = _handles(slot, value, path, run)
        return handles, dropped, ()
    if kind == "nested":
        found = _object(slot.model, value, path, run)
        return (DROP if found is None else slot.model(**found[0])), False, ()
    checks = {"text": _text, "flag": _flag, "choice": _choice, "handle": _one}
    return checks[kind](slot, value, path, run), False, ()


def _object(model: type, raw: object, path: str, run: _Run) -> tuple[dict, bool] | None:
    """An item's kept fields and whether a citation of it was dropped; None, noted, when the item is dropped. It stops at
    the first field that drops the item."""
    if not isinstance(raw, _Object):
        run.note(_absent(raw), path, raw, detail="the item is dropped")
        return None
    names = tuple(slot.name for slot in slots(model))
    _keys(names, raw, path, run)
    fields, flagged = {}, False
    for slot in slots(model):
        value, dropped, _ = _field(slot, raw.get(slot.name, ABSENT), f"{path}.{slot.name}", run)
        if value is DROP:
            return None
        fields[slot.name], flagged = value, flagged or dropped
    return fields, flagged


def _root(model: type, raw: _Object, run: _Run) -> tuple[dict, list[str], bool]:
    """The root's kept fields but an opening's ranking and lean, the paths of its items marked unsupported, and whether an
    essential field dropped it."""
    _keys(tuple(slot.name for slot in slots(model)), raw, "$", run)
    fields, unsupported, dropped = {}, [], False
    for slot in slots(model):
        if slot.spec.kind in ("ranking", "lean"):
            continue
        value, _, flags = _field(slot, raw.get(slot.name, ABSENT), f"$.{slot.name}", run)
        dropped = dropped or value is DROP
        fields[slot.name] = value
        unsupported.extend(f"$.{slot.name}[{index}]" for index, flag in enumerate(flags) if flag)
    return fields, unsupported, dropped


# --- An opening's position ----------------------------------------------------------------------------------------------


def _out_of_set(entry: str, path: str, run: _Run, alternatives: list) -> None:
    """A ranking entry that is text but neither a handle nor shaped like one: an alternative while it is nonblank, fewer
    than 2 are kept and none has its label, the entry without whitespace around it written as a label is (``_text``),
    which leaves nonblank text nonblank; otherwise dropped."""
    if not entry.strip():
        run.note("out_of_set", path, entry, detail="it is dropped: it is blank")
    elif len(alternatives) >= 2:
        run.note("out_of_set", path, entry, detail="it is dropped: 2 alternatives are kept")
    else:
        label = _text(LABEL, entry.strip(), path, run)
        if any(item.label == label for item in alternatives):
            run.note("duplicate", path, entry, detail="an alternative with this label is kept")
        else:
            alternatives.append(Alternative(label=label, case=""))
            run.note("out_of_set", path, entry, detail="it is kept as an alternative")


def _ranked(value: object, run: _Run, alternatives: list) -> tuple[list[tuple[str, int]], int]:
    """The ranking's kept entries, each with its index in the answer, and the number of entries the answer gives."""
    entries = _listed(Slot("ranking", RANKING, None, ()), value, "$.ranking", run)
    if entries is None:
        return [], 0
    kept = []
    for index, entry in enumerate(entries):
        path = f"$.ranking[{index}]"
        if type(entry) is str and _canonical(entry, ALL_HANDLES) is None and not HANDLE_SHAPED.fullmatch(entry.strip()):
            _out_of_set(entry, path, run, alternatives)
            continue
        handle = _handle(RANKING, entry, path, run, "it is dropped")
        if handle is not None and handle in (item for item, _ in kept):
            run.note("duplicate", path, entry, detail="the first is kept")
        elif handle is not None:
            kept.append((handle, index))
    return kept, len(value)


def _lean(value: object, kept: list[tuple[str, int]], given: int, run: _Run) -> list[Decimal] | None:
    """The seat's numbers for its kept entries, or None, noted, when its lean is left out: missing, not a list, empty, of
    another length than the ranking as written, or holding for a kept entry something other than a number from 0 to 1."""
    why = ("it is missing" if value is ABSENT else "it is not a list" if not isinstance(value, list) else "no lean is given" if not value
           else f"it gives {len(value):,} numbers for {given:,} ranking entries" if len(value) != given else None)
    numbers = [value[index] for _, index in kept] if why is None else []
    if why is None and not all(isinstance(item, Decimal) and item.is_finite() and 0 <= item <= 1 for item in numbers):
        why = "the number of a kept entry is not from 0 to 1"
    if why is not None:
        run.note("lean_flagged", "$.p_best", value, detail=why)
        return None
    return numbers


def _seat(ranking: tuple[str, ...], numbers: list[Decimal] | None, fields: dict, run: _Run) -> tuple[tuple[Decimal, ...], Position]:
    """The kept lean (the seat's numbers, then 0 for each entry salvage added) and the Position; the lean is left out,
    noted, when the Position refuses it (a sum more than 0.02 from 1)."""
    decisive = tuple((cell.option, cell.criterion) for cell in fields["cells"] if cell.decisive)
    if numbers is not None:
        lean = (*numbers, *(Decimal(0) for _ in range(len(ranking) - len(numbers))))
        try:
            position = Position(ranking, tuple(zip(ranking, lean)), fields["case"], decisive)
        except InvalidBoard:
            run.note("lean_flagged", "$.p_best", detail="its numbers do not sum to 1 within 0.02")
        else:
            with localcontext(LEAN_CONTEXT):
                total = sum(lean, Decimal(0))
            if total != 1:
                run.note("lean_renormalized", "$.p_best", detail=f"its numbers sum to {excerpt(total)}; the Position divides each by the sum")
            return lean, position
    return (), Position(ranking, (), fields["case"], decisive)


def _position(raw: _Object, fields: dict, run: _Run) -> tuple[tuple[str, ...], tuple[Decimal, ...], Position | None]:
    """The opening's ranking and lean as kept, and its Position, None when it ranks none of the scope's alternatives."""
    alternatives = list(fields["alternatives"])
    kept, given = _ranked(raw.get("ranking", ABSENT), run, alternatives)
    fields["alternatives"] = tuple(alternatives)
    if not kept:
        run.note("no_position", "$.ranking", allowed=run.scope.alternatives, detail="the seat has no position")
        return (), (), None
    ranked = [handle for handle, _ in kept]
    missing = [item for item in run.scope.alternatives[-1:] + run.scope.options if item not in ranked]
    if missing:
        run.note("ranking_completed", "$.ranking", detail="they follow its last entry, in this order: " + ", ".join(missing))
    ranking = (*ranked, *missing)
    lean, position = _seat(ranking, _lean(raw.get("p_best", ABSENT), kept, given, run), fields, run)
    return ranking, lean, position


def _opening(raw: _Object, run: _Run, tokens: int) -> Salvage:
    fields, unsupported, _ = _root(Opening, raw, run)
    fields["ranking"], fields["p_best"], position = _position(raw, fields, run)
    assessed = {(cell.option, cell.criterion) for cell in fields["cells"]}
    uncovered = tuple((option, criterion) for option in run.scope.options for criterion in run.scope.criteria if (option, criterion) not in assessed)
    for option, criterion in uncovered:
        run.note("not_assessed", "$.cells", detail=f"{option} on {criterion} is recorded as not assessed")
    return Salvage(OPENING, Opening(**fields), tuple(run.actions), tuple(unsupported), uncovered, position, tokens, run.scope.target)


def _minutes(raw: _Object, run: _Run, tokens: int) -> Salvage:
    fields, unsupported, dropped = _root(Minutes, raw, run)
    if dropped:
        run.note("no_headline", "$.headline", detail="the minutes are not kept")
        return Salvage(MINUTES, None, tuple(run.actions), tokens=tokens, target=run.scope.target)
    return Salvage(MINUTES, Minutes(**fields), tuple(run.actions), tuple(unsupported), tokens=tokens, target=run.scope.target)


def _number(text: str) -> Decimal:
    """A JSON number, NaN or an infinity as a Decimal; NaN when its exponent is past what a Decimal holds."""
    try:
        return Decimal(text)
    except ArithmeticError:
        return Decimal("NaN")


def _read(answer: str, run: _Run) -> _Object | None:
    """The answer's JSON object, or None, noted, when the answer is too long, nests deeper than Python's JSON reader reads,
    is not JSON or is not an object."""
    if len(answer) > MAX_ANSWER:
        run.note("too_long", "$", detail=f"it holds {len(answer):,} characters; salvage reads at most {MAX_ANSWER:,}")
        return None
    try:
        value = json.loads(answer, parse_float=_number, parse_int=_number, parse_constant=_number, object_pairs_hook=_pairs)
    except RecursionError:
        run.note("too_deep", "$", detail="it nests deeper than the JSON reader allows")
        return None
    except ValueError as error:
        run.note("not_json", "$", answer, detail=safe(str(error)).translate(ESCAPES)[:200])
        return None
    if not isinstance(value, _Object):
        run.note("not_object", "$", value)
        return None
    return value


def salvage(contract: str, scope: Scope, answer: str) -> Salvage:
    """Salvage ``answer`` as the JSON of ``contract`` within ``scope`` (see the module's docstring). ContractError when
    ``contract`` is not one of CONTRACTS, ``scope`` is not a Scope or ``answer`` is not exactly a str."""
    if type(contract) is not str or contract not in CONTRACTS:
        raise ContractError(f"salvage() takes one of the contracts {', '.join(CONTRACTS)}")
    if not isinstance(scope, Scope) or type(answer) is not str:
        raise ContractError("salvage() takes a Scope and the answer's text")
    run = _Run(scope)
    tokens = min(MAX_SIZE, estimated_tokens(answer) if len(answer) <= MAX_ANSWER else -(-len(answer) // BYTES_PER_TOKEN))
    raw = _read(answer, run)
    if raw is None:
        return Salvage(contract, None, tuple(run.actions), tokens=tokens, target=scope.target)
    return _opening(raw, run, tokens) if contract == OPENING else _minutes(raw, run, tokens)
