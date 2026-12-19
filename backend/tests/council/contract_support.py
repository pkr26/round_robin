"""Builders, an independent schema checker and Hypothesis strategies for the contract tests (test_stage_contracts.py,
test_salvage.py, test_packets.py and test_contract_interface.py). Not a test module: the tests import it, and it imports
no test module (IMPROVEMENT_PLAN 3.7, rule 4)."""

from __future__ import annotations

from decimal import Decimal
import json
import random

from hypothesis import strategies as st

from evals.golden.cases import cases
from round_robin.deliberation.agenda import Document, build_pack
from round_robin.deliberation.diagnostics import LINE_BREAKS
from round_robin.deliberation.packets import NEUTRAL, opening_packet
from round_robin.deliberation.salvage import Scope
from round_robin.deliberation.schemas import FAMILIES
from round_robin.domain.frame import Frame, frame_from_brief
from round_robin.schemas.briefs import DraftBrief

from backend.tests.council.council_support import VALUATION

GOLDEN = cases(VALUATION)
OPTIONS, CRITERIA, EVIDENCE, CALCULATIONS, SEATS = (FAMILIES[name][0] for name in ("option", "criterion", "evidence", "calculation", "seat"))


def golden_frame(case) -> tuple[Frame, object]:
    """A golden case's Frame and pack, its passages as uploads bound to their options."""
    frame = frame_from_brief(DraftBrief.model_validate(case.brief))
    ids = {item["id"]: f"O{index}" for index, item in enumerate(case.brief["options"], 1)}
    documents = tuple(Document("upload", f"{case.id} supplier passage", text, ids[key]) for key, text in sorted(case.passages.items()))
    return frame, build_pack(frame, documents, valuation_date=VALUATION)


def golden_packets() -> list:
    """Each golden case's (case, Frame, pack, packet) with the neutral card."""
    found = []
    for case in GOLDEN:
        frame, pack = golden_frame(case)
        found.append((case, frame, pack, opening_packet(frame, pack, NEUTRAL)))
    return found


# --- An independent checker of the schema subset the contracts use ------------------------------------------------------


def _resolve(root: dict, node: dict) -> dict:
    while "$ref" in node:
        node = root["$defs"][node["$ref"].removeprefix("#/$defs/")]
    return node


def violations(value: object, node: dict, root: dict | None = None, path: str = "$") -> list[str]:
    """Where ``value`` (JSON as json.loads gives it, numbers as Decimals) breaks ``node``, a schema that uses only type,
    properties, required, additionalProperties false, items, enum, anyOf and $ref."""
    root = root or node
    node = _resolve(root, node)
    if "anyOf" in node:
        return [] if any(not violations(value, branch, root, path) for branch in node["anyOf"]) else [f"{path}: no branch of anyOf fits"]
    kind = node.get("type")
    checks = {"object": lambda: isinstance(value, dict), "array": lambda: isinstance(value, list), "string": lambda: isinstance(value, str),
              "boolean": lambda: isinstance(value, bool), "number": lambda: isinstance(value, Decimal)}
    if kind is not None and not checks[kind]():
        return [f"{path}: not a {kind}"]
    if "enum" in node and value not in node["enum"]:
        return [f"{path}: {value!r} is not in the enum"]
    found = []
    if kind == "object":
        if set(value) != set(node["required"]) or set(node["required"]) != set(node["properties"]):
            found.append(f"{path}: keys {sorted(value)} are not the required {node['required']}")
        for key, child in node["properties"].items():
            if key in value:
                found += violations(value[key], child, root, f"{path}.{key}")
    if kind == "array":
        for index, item in enumerate(value):
            found += violations(item, node["items"], root, f"{path}[{index}]")
    return found


def as_json(value: object) -> str:
    """JSON text of a value whose numbers may be Decimals, which are written as JSON numbers; ``RawNumber`` writes its
    text as it is, and ``Pairs`` writes an object from its key-value pairs in order, a repeated key included."""
    if isinstance(value, Pairs):
        return "{" + ",".join(f"{json.dumps(key)}:{as_json(item)}" for key, item in value) + "}"
    if isinstance(value, dict):
        return "{" + ",".join(f"{json.dumps(key)}:{as_json(item)}" for key, item in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(as_json(item) for item in value) + "]"
    if isinstance(value, (Decimal, RawNumber)):
        return str(value)
    return json.dumps(value)


class RawNumber(str):
    """A JSON number written exactly as its text, such as 1E+999999999 or NaN."""


class Pairs(list):
    """A JSON object as a list of its (key, value) pairs, which ``as_json`` writes in order, a repeated key included."""


def as_pairs(value: object) -> object:
    """``value`` with each dict, at any depth, as Pairs."""
    if isinstance(value, dict):
        return Pairs((key, as_pairs(item)) for key, item in value.items())
    return [as_pairs(item) for item in value] if isinstance(value, list) else value


def read_back(key: str) -> str:
    """A key as a JSON reader gives it back from ``as_json``: two surrogates that form a pair are read as one character."""
    return json.loads(json.dumps(key))


def parsed(text: str) -> object:
    return json.loads(text, parse_float=Decimal, parse_int=Decimal, parse_constant=Decimal)


# --- Strategies ----------------------------------------------------------------------------------------------------------


@st.composite
def scopes(draw, *, seats: bool = False) -> Scope:
    """A scope as a packet gives one: some of O1 to O8 in some order, some criteria, E1 to En, C1 to Cm, and a target."""
    options = tuple(draw(st.lists(st.sampled_from(OPTIONS[:-1]), min_size=1, max_size=8, unique=True)))
    criteria = tuple(draw(st.lists(st.sampled_from(CRITERIA), max_size=12, unique=True)))
    evidence = EVIDENCE[:draw(st.integers(0, 150))]
    calculations = CALCULATIONS[:draw(st.integers(0, 8))]
    letters = tuple(draw(st.lists(st.sampled_from(SEATS), max_size=5, unique=True))) if seats else ()
    return Scope(options, criteria, evidence, calculations, letters, draw(st.integers(0, 20_000)))


#: Text of up to 20 characters of any code point, surrogates and NUL included, Hypothesis's text of up to 60 characters,
#: or "a " or "b " repeated 1 to 1,300 times, now and then past every field's limit.
TEXT = st.one_of(st.text(st.characters(exclude_categories=()), max_size=20), st.text(max_size=60),
                 st.builds(lambda size, letter: (letter + " ") * size, st.integers(1, 1300), st.sampled_from("ab")))
#: Each character str.isspace() counts as whitespace, which str.strip() removes.
WHITESPACE = "\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
#: TEXT, and text that is only whitespace, that holds a line break, or of 1,999, 2,000 or 2,001 characters.
TEXTS = st.one_of(TEXT, st.text(st.sampled_from(WHITESPACE), max_size=6),
                  st.builds(lambda before, line_break, after: before + line_break + after, st.text(max_size=5), st.sampled_from(LINE_BREAKS),
                            st.text(max_size=5)),
                  st.builds(lambda size, unit: (unit * size)[:size], st.sampled_from((1_999, 2_000, 2_001)), st.sampled_from(("a", "a b", "\U0001f600", " "))))
#: The units of a long key, and lengths at and around each bound a key meets on its way into a diagnostic's path, 40
#: (salvage.KEY_CHARACTERS), 60 (round 1's cut), 200 (diagnostics.MAX_VALUE) and 400 (diagnostics.MAX_PATH), and of
#: 1,000 and 2,000.
KEY_UNITS = ("x", "_", "\x01", "\x00", "\ud800", "\U0001f600", "\u00e9", '"', "\\", "\x85", "\u2028", "\u2029", "a b")
KEY_LENGTHS = (0, 1, 39, 40, 41, 60, 61, 199, 200, 201, 399, 400, 401, 1_000, 2_000)
#: A key: text of up to 60 characters of any code point, or a unit of KEY_UNITS repeated to a length of KEY_LENGTHS.
KEYS = st.one_of(st.text(st.characters(exclude_categories=()), max_size=60),
                 st.builds(lambda unit, size: (unit * size)[:size], st.sampled_from(KEY_UNITS), st.sampled_from(KEY_LENGTHS)))
#: JSON numbers: NaN, the infinities, exponents past what a float or a Decimal holds, negative zero, a few plain ones, and
#: whole numbers and fractions of up to 5,000 digits.
NUMBERS = st.one_of(st.sampled_from([RawNumber(text) for text in ("NaN", "Infinity", "-Infinity", "1e999", "-1e999", "1E+9223372036854775808",
                                                                   "1e-999999999", "-0", "0", "0.5", "1", "2", "-1")]),
                    st.builds(lambda digits: RawNumber("1" * digits), st.integers(1, 5_000)),
                    st.builds(lambda digits: RawNumber("0." + "3" * digits), st.integers(1, 5_000)))
#: Text a handle or a choice field may be sent: handles in and out of their families, in other cases and padded.
HANDLE_LIKE = ("O1", "O2", "O9", "K1", "K13", "E1", "E151", "C1", "C41", "A", "F", "DEFER", "defer", " o1 ", "e2", "pass", "PASS", " Pass ", "consensus", "x12")


def nested_list(depth: int) -> list:
    """A list nested ``depth`` levels deep."""
    value: list = []
    for _ in range(depth):
        value = [value]
    return value


#: Hostile JSON values: NUMBERS, TEXTS, null, booleans and HANDLE_LIKE text, lists and objects of them (objects as Pairs
#: with KEYS, so a key may repeat), and lists nested up to 50 deep.
HOSTILE_JSON = st.one_of(
    st.recursive(st.one_of(NUMBERS, TEXTS, st.none(), st.booleans(), st.sampled_from(HANDLE_LIKE)),
                 lambda children: st.one_of(st.lists(children, max_size=5), st.lists(st.tuples(KEYS, children), max_size=4).map(Pairs)), max_leaves=10),
    st.integers(1, 50).map(nested_list))
#: A lean value: a number from 0 to 1 mostly, now and then outside it.
NUMBER = st.one_of(st.decimals(0, 1, places=4), st.decimals(0, 1, places=2), st.sampled_from([Decimal("1.5"), Decimal("-0.1"), RawNumber("NaN"),
                                                                                             RawNumber("1E+999999999"), RawNumber("1e-999999999")]))


def _handles(family: tuple, size: int) -> st.SearchStrategy:
    return st.lists(st.sampled_from(family), max_size=size)


QUOTE = st.fixed_dictionaries({"evidence": st.sampled_from(EVIDENCE), "text": TEXT})
FINDING = st.fixed_dictionaries({"options": _handles(OPTIONS, 3), "quotes": st.lists(QUOTE, max_size=5), "calculations": _handles(CALCULATIONS, 5),
                                 "text": TEXT})
UNKNOWN = st.fixed_dictionaries({"options": _handles(OPTIONS, 2), "criteria": _handles(CRITERIA, 2), "text": TEXT, "decisive": st.booleans()})
QUESTION = st.fixed_dictionaries({"question": TEXT, "blocking": st.booleans(), "would_change": st.booleans()})
ALTERNATIVE = st.fixed_dictionaries({"label": TEXT, "case": TEXT})


@st.composite
def cells_for(draw, scope: Scope) -> list[dict]:
    """Cells, mostly of the scope's options and criteria, now and then of others or repeated."""
    options, criteria = scope.options or OPTIONS, scope.criteria or CRITERIA
    found = []
    for _ in range(draw(st.integers(0, 12))):
        option = draw(st.sampled_from(options) if draw(st.integers(0, 5)) else st.sampled_from(OPTIONS))
        criterion = draw(st.sampled_from(criteria) if draw(st.integers(0, 5)) else st.sampled_from(CRITERIA))
        quotes = draw(st.lists(st.fixed_dictionaries({"evidence": st.sampled_from(scope.evidence or EVIDENCE) if draw(st.booleans())
                                                      else st.sampled_from(EVIDENCE), "text": TEXT}), max_size=5))
        found.append({"option": option, "criterion": criterion, "quotes": quotes, "calculations": draw(_handles(CALCULATIONS, 5)), "reason": draw(TEXT),
                      "verdict": draw(st.sampled_from(("pass", "fail", "not_applicable", "unknown"))), "decisive": draw(st.booleans())})
    return found + draw(st.lists(st.sampled_from(found), max_size=2)) if found else found


@st.composite
def openings(draw, scope: Scope) -> dict:
    """An opening whose handles are well formed: each is a value of its family, and may be one the scope does not hold.
    The other values have their contract's types: texts are TEXT, and the lean is of any length."""
    alternatives = (*scope.alternatives, *OPTIONS)
    ranking = draw(st.lists(st.sampled_from(alternatives), max_size=12))
    lean = draw(st.one_of(st.lists(NUMBER, min_size=len(ranking), max_size=len(ranking)), st.lists(NUMBER, max_size=12)))
    if ranking and draw(st.booleans()):
        weights = draw(st.lists(st.integers(0, 50), min_size=len(ranking), max_size=len(ranking)))
        total = sum(weights) or 1
        lean = [Decimal(weight) / total for weight in weights]
    return {"findings": draw(st.lists(FINDING, max_size=14)), "cells": draw(cells_for(scope)), "unknowns": draw(st.lists(UNKNOWN, max_size=6)),
            "case": draw(TEXT), "questions_for_owner": draw(st.lists(QUESTION, max_size=4)), "alternatives": draw(st.lists(ALTERNATIVE, max_size=4)),
            "ranking": ranking, "p_best": lean}


POINT = st.fixed_dictionaries({"cites": st.lists(st.sampled_from((*OPTIONS, *CRITERIA, *EVIDENCE, *CALCULATIONS, *SEATS)), max_size=10), "text": TEXT})


@st.composite
def minutes(draw) -> dict:
    """Minutes whose handles are well formed (see ``openings``)."""
    headline = {"text": draw(TEXT), "status": draw(st.sampled_from(("consensus", "majority", "split", "needs_evidence", "no_feasible_option",
                                                                     "insufficient_openings"))), "options": draw(_handles(OPTIONS, 3))}
    return {"reasons": draw(st.lists(POINT, max_size=4)), "what_would_change": draw(st.lists(POINT, max_size=4)), "next_steps": draw(st.lists(POINT, max_size=4)),
            "questions_for_owner": draw(st.lists(QUESTION, max_size=3)), "headline": headline}


# --- Natural-length openings ---------------------------------------------------------------------------------------------

#: Sentences of the kind an adviser writes, and the natural persona's lengths in characters, mean and standard deviation
#: (backend/tests/tier0/personas.py NATURAL: 700-character summaries, 150-character reasons).
SENTENCES = ("The written quote confirms the purchase price, but the installation date still needs the supplier's commitment.",
             "Monthly charges accumulate over the horizon, so the lower upfront offer is not automatically the cheaper one.",
             "The quote lines list each standard cost, which makes the total checkable against the calculation.",
             "Staff time during the changeover matters because one person covers the counter at a time.",
             "The owner's stated requirement decides this cell, and the supplier's own terms address it directly.",
             "Support terms differ between the offers; the written service level should be confirmed before signing.")
LENGTHS = {"case": (700, 150), "reason": (150, 40), "finding": (220, 50), "quote": (90, 25), "unknown": (110, 25)}


def prose(rng: random.Random, kind: str, scale: float) -> str:
    """Text of the kind's natural length times ``scale``: the sentences in turn from one drawn at random. It draws twice
    from ``rng`` whatever the length, so that two scales of one seed give openings of the same shape."""
    mean, deviation = LENGTHS[kind]
    length, start = max(12, int(rng.gauss(mean, deviation) * scale)), rng.randrange(len(SENTENCES))
    words, total = [], 0
    while total < length:
        words.append(SENTENCES[(start + len(words)) % len(SENTENCES)])
        total += len(words[-1]) + 1
    return " ".join(words)[:length].rstrip()


def natural_opening(rng: random.Random, scope: Scope, scale: float) -> dict:
    """An opening a natural adviser could write for ``scope``: every cell, up to six findings, a case, a full ranking with
    an exact lean, and texts at ``scale`` times the natural persona's lengths."""
    def quotes() -> list:
        return [{"evidence": rng.choice(scope.evidence), "text": prose(rng, "quote", scale)} for _ in range(rng.randint(1, 2))] if scope.evidence else []

    def cited() -> list:
        return rng.sample(scope.calculations, min(len(scope.calculations), rng.randint(0, 2)))

    ranking = list(scope.alternatives)
    rng.shuffle(ranking)
    weights = [rng.randint(1, 40) for _ in ranking]
    return {"findings": [{"options": rng.sample(scope.options, 1), "quotes": quotes(), "calculations": cited(), "text": prose(rng, "finding", scale)}
                         for _ in range(rng.randint(2, 6))],
            "cells": [{"option": option, "criterion": criterion, "quotes": quotes(), "calculations": cited(), "reason": prose(rng, "reason", scale),
                       "verdict": rng.choice(("pass", "fail", "unknown")), "decisive": rng.random() < 0.2}
                      for option in scope.options for criterion in scope.criteria],
            "unknowns": [{"options": [], "criteria": [], "text": prose(rng, "unknown", scale), "decisive": False} for _ in range(rng.randint(0, 2))],
            "case": prose(rng, "case", scale),
            "questions_for_owner": [{"question": "Can each supplier confirm the installation date in writing?", "blocking": False, "would_change": True}],
            "alternatives": [], "ranking": ranking, "p_best": [Decimal(weight) / sum(weights) for weight in weights]}



def scaled_opening(seed: int, scope: Scope, ratio: float, tokens) -> dict:
    """A natural_opening whose estimated tokens (``tokens(value)``) come within 5 percent of ``ratio`` times the scope's
    target, the scale found in at most eight steps."""
    scale = 1.0
    for _ in range(8):
        value = natural_opening(random.Random(seed), scope, scale)
        reached = tokens(value) / scope.target
        if abs(reached - ratio) <= 0.05 * ratio:
            break
        scale *= ratio / reached
    return value
