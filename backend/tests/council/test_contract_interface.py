"""The interface of the contract modules (deliberation/schemas.py, salvage.py, diagnostics.py and packets.py): each name
their __all__ names; each field of each type they name and each argument of each call, given each SIZED and TYPED value
and Hypothesis's HOSTILE values, is refused with ContractError (pydantic's ValidationError for a contract model) or
handled, and a part that is made works in its module's calls with no other error (the lead's hostile-input rule); and
salvage returns for generated text, generated JSON and valid answers changed in hostile ways (contract_support's KEYS,
TEXTS and HOSTILE_JSON), and its diagnostics and repair turn keep within their bounds, each diagnostic on one line.

The SIZED and TYPED tables are run as one test per call and per part, each reporting every failing row in one message
(the lead's test-economy rule), rather than one test per row."""

from __future__ import annotations

import copy
from dataclasses import fields, is_dataclass
from decimal import Decimal
import inspect

from hypothesis import HealthCheck, given, settings, strategies as st
from pydantic import BaseModel, ValidationError
import pytest

import round_robin.deliberation.diagnostics as diagnostics_module
from round_robin.deliberation.diagnostics import (MAX_PATH, MAX_REPAIR, MAX_VALUE, PATH, Diagnostic, estimated_tokens, excerpt, quoted, repair_text,
                                                  safe)
import round_robin.deliberation.packets as packets_module
from round_robin.deliberation.packets import NEUTRAL, Packet, SeatCard, decision_text, opening_packet, unfit, visible_target
import round_robin.deliberation.salvage as salvage_module
from round_robin.deliberation.salvage import Salvage, Scope, salvage
import round_robin.deliberation.schemas as schemas_module
from round_robin.deliberation.schemas import (CONTRACTS, MINUTES, MODELS, OPENING, Alternative, Cell, ClerkQuestion, ContractError, Finding, Headline,
                                              Minutes, Opening, Point, Question, Quote, Unknown, dump, schema, schema_bytes)
from round_robin.domain.capacity import SIMULATED, Unfit
from round_robin.domain.frame import storable

from backend.tests.council.contract_support import HOSTILE_JSON, KEYS, Pairs, as_json, as_pairs, golden_packets, parsed, violations
from backend.tests.council.council_support import HOSTILE, SIZED, TYPED, lookalikes

MODULES = (schemas_module, salvage_module, diagnostics_module, packets_module)
PARTS = (Scope, Salvage, Diagnostic, SeatCard, Packet)
CONTRACT_MODELS = (Quote, Finding, Cell, Unknown, Question, Alternative, Opening, Point, Headline, ClerkQuestion, Minutes)
_, FRAME, PACK, PACKET = golden_packets()[0]
SCOPE = PACKET.scope
MINUTES_SCOPE = Scope(SCOPE.options, SCOPE.criteria, SCOPE.evidence, SCOPE.calculations, ("A", "B", "C"), 900)
OPENING_ANSWER = {
    "findings": [{"options": ["O1"], "quotes": [{"evidence": "E1", "text": "upfront 1,000.00 USD - once"}], "calculations": ["C1", "C9"], "text": "A finding."}],
    "cells": [{"option": "O1", "criterion": "K1", "quotes": [{"evidence": "E1", "text": "upfront 1,000.00 USD - once"}], "calculations": ["C1"],
               "reason": "The total fits.", "verdict": "pass", "decisive": True}],
    "unknowns": [{"options": ["O2"], "criteria": ["K1"], "text": "Whether tax applies.", "decisive": True}], "case": "O1 fits the budget.",
    "questions_for_owner": [{"question": "Is the budget firm?", "blocking": False, "would_change": True}],
    "alternatives": [{"label": "Lease", "case": "It keeps the choice open."}], "ranking": ["O1", "O2"], "p_best": [Decimal("0.7"), Decimal("0.3")]}
MINUTES_ANSWER = {"reasons": [{"cites": ["O1", "C1", "A"], "text": "O1 fits the budget."}], "what_would_change": [{"cites": ["K1"], "text": "A firm deadline."}],
                  "next_steps": [{"cites": ["O1"], "text": "Ask for the date in writing."}],
                  "questions_for_owner": [{"question": "Is the budget firm?", "blocking": True, "would_change": True}],
                  "headline": {"text": "Consensus 3-0 for O1.", "status": "consensus", "options": ["O1"]}}
KEPT = salvage(OPENING, SCOPE, as_json(OPENING_ANSWER))
KEPT_MINUTES = salvage(MINUTES, MINUTES_SCOPE, as_json(MINUTES_ANSWER))
#: A model of each kind, as salvage kept it.
MODEL_OF = {Opening: KEPT.contribution, Finding: KEPT.contribution.findings[0], Cell: KEPT.contribution.cells[0], Quote: KEPT.contribution.cells[0].quotes[0],
            Unknown: KEPT.contribution.unknowns[0], Question: KEPT.contribution.questions_for_owner[0], Alternative: KEPT.contribution.alternatives[0],
            Minutes: KEPT_MINUTES.contribution, Point: KEPT_MINUTES.contribution.reasons[0], Headline: KEPT_MINUTES.contribution.headline,
            ClerkQuestion: KEPT_MINUTES.contribution.questions_for_owner[0]}
#: The contract whose schema holds each model's $defs entry.
CONTRACT_OF = {Quote: OPENING, Finding: OPENING, Cell: OPENING, Unknown: OPENING, Question: OPENING, Alternative: OPENING, Opening: OPENING,
               Point: MINUTES, Headline: MINUTES, ClerkQuestion: MINUTES, Minutes: MINUTES}
#: Valid constructor arguments of each part, and of each contract model.
VARIANTS = {"Scope": (Scope, dict(vars(SCOPE))), "Salvage": (Salvage, dict(vars(KEPT))), "Salvage minutes": (Salvage, dict(vars(KEPT_MINUTES))),
            "Diagnostic": (Diagnostic, dict(vars(KEPT.actions[0]))), "SeatCard": (SeatCard, dict(vars(NEUTRAL))), "Packet": (Packet, dict(vars(PACKET))),
            **{model.__name__: (model, {name: getattr(MODEL_OF[model], name) for name in model.model_fields}) for model in CONTRACT_MODELS}}
#: Each function and public method the four interfaces name, with valid arguments.
CALLS = {
    "schema": (schema, lambda: {"name": OPENING}), "schema_bytes": (schema_bytes, lambda: {"name": MINUTES}), "dump": (dump, lambda: {"model": KEPT.contribution}),
    "excerpt": (excerpt, lambda: {"value": OPENING_ANSWER}), "estimated_tokens": (estimated_tokens, lambda: {"text": "Some text."}),
    "repair_text": (repair_text, lambda: {"diagnostics": KEPT.actions, "tokens": 40, "target": 900}), "safe": (safe, lambda: {"text": "a\x00b"}),
    "quoted": (quoted, lambda: {"text": "a\u2028b"}), "salvage": (salvage, lambda: {"contract": OPENING, "scope": SCOPE, "answer": as_json(OPENING_ANSWER)}),
    "decision_text": (decision_text, lambda: {"frame": FRAME}), "visible_target": (visible_target, lambda: {"frame": FRAME, "card": NEUTRAL}),
    "opening_packet": (opening_packet, lambda: {"frame": FRAME, "pack": PACK, "card": NEUTRAL}),
    "unfit": (unfit, lambda: {"pack": PACK, "view": PACKET.view(), "capacity": SIMULATED, "cap": 16_000, "effort": "low"}),
    "Diagnostic.line": (KEPT.actions[0].line, lambda: {}), "Salvage.repair": (KEPT.repair, lambda: {}), "Packet.view": (PACKET.view, lambda: {}),
}
#: The values each call may return besides raising ContractError.
RETURNS = {"excerpt": str, "estimated_tokens": int, "repair_text": str, "safe": str, "quoted": str, "salvage": Salvage, "schema": dict, "schema_bytes": bytes,
           "dump": str, "decision_text": str, "visible_target": int, "opening_packet": Packet, "unfit": (Unfit, type(None)), "Diagnostic.line": str,
           "Salvage.repair": str, "Packet.view": dict}
#: Each SIZED and TYPED value by its name.
VALUES = {**SIZED, **TYPED}


def one_line(text: str) -> bool:
    return len(text.splitlines()) <= 1


def failure(check, label: str) -> str | None:
    """None when ``check()`` returns, else ``label`` and what it raised."""
    try:
        check()
    except Exception as error:  # noqa: BLE001 - every failure of a row is reported with the others
        return f"{label}: {type(error).__name__}: {str(error)[:200]}"
    return None


def test_each_name_in_an_interface_is_a_part_a_model_the_error_a_call_or_a_constant():
    calls = set()
    for module in MODULES:
        for name in module.__all__:
            value = getattr(module, name)
            if inspect.isclass(value):
                assert value in (*PARTS, *CONTRACT_MODELS, ContractError), name
                if value in PARTS:
                    calls |= {f"{name}.{method}" for method, member in vars(value).items() if inspect.isfunction(member) and not method.startswith("_")}
            elif callable(value):
                calls.add(name)
            else:
                assert type(value) in (str, int, tuple, dict, frozenset, SeatCard), name
    assert calls == set(CALLS)
    named = {getattr(module, name) for module in MODULES for name in module.__all__ if inspect.isclass(getattr(module, name))}
    assert named == {*PARTS, *CONTRACT_MODELS, ContractError} and {kind for kind, _ in VARIANTS.values()} == {*PARTS, *CONTRACT_MODELS}
    assert set(CONTRACT_OF) == set(CONTRACT_MODELS)
    for kind, valid in VARIANTS.values():
        assert set(valid) == (set(inspect.signature(kind).parameters) if kind in PARTS else set(kind.model_fields))


@pytest.mark.parametrize("call", CALLS)
def test_each_call_returns_for_its_valid_arguments(call):
    function, valid = CALLS[call]
    assert set(valid()) == set(inspect.signature(function).parameters)
    assert isinstance(function(**valid()), RETURNS[call])


ARGUMENTS = [(call, argument) for call, (_, valid) in CALLS.items() for argument in valid()]


def called(call: str, argument: str, value: object) -> None:
    """Call with ``value`` in ``argument``: it returns a value of its kind, or raises ContractError; excerpt always
    returns text of at most MAX_VALUE characters on one line with no NUL character or surrogate code point, and quoted
    and a repair turn are one line and at most MAX_REPAIR characters respectively."""
    function, valid = CALLS[call]
    try:
        returned = function(**{**valid(), argument: value})
    except ContractError:
        assert call != "excerpt"
        return
    assert isinstance(returned, RETURNS[call])
    if call == "excerpt":
        assert storable(returned) and len(returned) <= MAX_VALUE and one_line(returned)
    if call == "quoted":
        assert storable(returned) and one_line(returned)
    if call in ("repair_text", "Salvage.repair"):
        assert len(returned) <= MAX_REPAIR
    if call == "salvage" and returned.kept:
        assert violations(parsed(dump(returned.contribution)), schema(returned.contract)) == []


@pytest.mark.parametrize("call", CALLS)
def test_each_argument_of_a_call_given_each_sized_or_typed_value_is_refused_with_its_own_error_or_returns(call):
    found = [failure(lambda: called(call, argument, value), f"{argument}={name}") for _, argument in [item for item in ARGUMENTS if item[0] == call]
             for name, value in VALUES.items()]
    assert [item for item in found if item] == []


def plain(value: object) -> bool:
    """Whether a part holds only plain values: text, whole numbers, booleans, Decimals, None, tuples of them, and the parts
    and contract models of these modules (and a Position), each holding plain values."""
    if type(value) in (str, int, bool, Decimal, type(None)):
        return type(value) is not str or storable(value)
    if type(value) is tuple:
        return all(plain(item) for item in value)
    if isinstance(value, BaseModel):
        return all(plain(getattr(value, name)) for name in type(value).model_fields)
    return is_dataclass(value) and all(plain(getattr(value, item.name)) for item in fields(value))


def exercised(variant: str, field: str, value: object) -> None:
    """Make the part or model of ``variant`` with ``value`` in ``field``. When it is made it holds only plain values and
    works: a Scope salvages an answer, a Salvage writes its repair turn, a Diagnostic its line, a SeatCard gives a target
    and a packet, a Packet its view and hash, and a contract model dumps to JSON its schema accepts. ContractError, or
    ValidationError for a contract model, may stop any step; nothing else may."""
    kind, valid = VARIANTS[variant]
    try:
        part = kind(**{**valid, field: value})
        assert plain(part), (variant, field)
        if kind is Scope:
            assert salvage(OPENING, part, as_json(OPENING_ANSWER)).kept and salvage(MINUTES, part, as_json(MINUTES_ANSWER)).actions is not None
        elif kind is Salvage:
            assert part.repair().startswith("These points") and part.kept in (True, False) and part.usable in (True, False)
        elif kind is Diagnostic:
            assert storable(part.line()) and one_line(part.line())
        elif kind is SeatCard:
            assert visible_target(FRAME, part) >= 600 and opening_packet(FRAME, PACK, part).packet_sha256
        elif kind is Packet:
            assert len(part.packet_sha256) == 64 and set(part.view()) == {"stage", "contract", "instructions", "context", "task"}
        else:
            document = schema(CONTRACT_OF[kind])
            node = document if kind in MODELS.values() else document["$defs"][kind.DEF]
            assert violations(parsed(dump(part)), node, document) == []
    except (ContractError, ValidationError) as error:
        assert isinstance(error, ContractError) or kind in CONTRACT_MODELS


@pytest.mark.parametrize("variant", VARIANTS)
def test_each_field_of_a_part_given_each_sized_or_typed_value_is_refused_or_handled(variant):
    found = [failure(lambda: exercised(variant, field, value), f"{field}={name}") for field in VARIANTS[variant][1] for name, value in VALUES.items()]
    assert [item for item in found if item] == []


def test_a_str_subclass_or_enumeration_in_a_text_field_of_a_part_is_refused():
    accepted = []
    for variant, (kind, valid) in VARIANTS.items():
        for field in (name for name, value in valid.items() if type(value) is str and kind in PARTS):
            for value in lookalikes(valid[field]):
                try:
                    kind(**{**valid, field: value})
                except ContractError:
                    continue
                accepted.append(f"{variant}.{field}={type(value).__name__}")
    assert accepted == [] and len([1 for kind, valid in VARIANTS.values() if kind in PARTS for value in valid.values() if type(value) is str]) >= 10


TARGETS = [*(("call", call, argument) for call, argument in ARGUMENTS), *(("part", variant, field) for variant, (_, valid) in VARIANTS.items() for field in valid)]


@settings(max_examples=4000, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow])
@given(st.sampled_from(TARGETS), HOSTILE)
def test_a_hostile_value_in_any_argument_of_a_new_type_or_function_is_refused_with_its_own_error_or_handled(target, value):
    kind, name, argument = target
    if kind == "part":
        exercised(name, argument, value)
    else:
        called(name, argument, value)


# --- Salvage reads any text -------------------------------------------------------------------------------------------------

NAMES = st.sampled_from(sorted({*OPENING_ANSWER, *MINUTES_ANSWER, "option", "criterion", "quotes", "calculations", "reason", "verdict", "decisive", "text",
                                "evidence", "options", "criteria", "cites", "status", "label", "case", "question", "blocking", "would_change"}))
SCALARS = st.one_of(st.none(), st.booleans(), st.integers(-10**30, 10**30), st.decimals(allow_nan=False, allow_infinity=False),
                    st.text(st.characters(exclude_categories=()), max_size=12), st.sampled_from(("O1", "K1", "E1", "C1", "A", "DEFER", "pass", "consensus")))
JSON_VALUES = st.recursive(SCALARS, lambda children: st.one_of(st.lists(children, max_size=5), st.dictionaries(st.one_of(NAMES, KEYS), children, max_size=6)),
                           max_leaves=40)


def bounded(result: Salvage) -> list[str]:
    """Where a salvage's actions or repair turn break their bounds: a path longer than MAX_PATH or not matching PATH, a
    value longer than MAX_VALUE, a line that is not one storable line, or a repair turn longer than MAX_REPAIR."""
    found = [f"{item.rule} at {item.path[:60]}" for item in result.actions if len(item.path) > MAX_PATH or PATH.fullmatch(item.path) is None
             or len(item.value) > MAX_VALUE or not storable(item.line()) or len(item.line().splitlines()) != 1]
    repair = result.repair()
    return found + ([f"repair turn of {len(repair):,} characters"] if len(repair) > MAX_REPAIR or not storable(repair) else [])


@settings(max_examples=3000, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large])
@given(st.sampled_from((OPENING, MINUTES)), st.one_of(JSON_VALUES.map(as_json), st.text(st.characters(exclude_categories=()), max_size=40),
                                                     st.builds(lambda text, at, junk: text[:at] + junk + text[at:], st.just(as_json(OPENING_ANSWER)),
                                                               st.integers(0, 800), st.sampled_from(("}", "]", '"', ",", "NaN", "\\ud800", "{", "1e999")))))
def test_salvage_reads_generated_text_and_json_without_an_error_and_what_it_keeps_is_valid(contract, text):
    result = salvage(contract, SCOPE if contract == OPENING else MINUTES_SCOPE, text)
    assert bounded(result) == []
    if result.kept:
        assert violations(parsed(dump(result.contribution)), schema(contract)) == []


def objects_in(value: object) -> list[Pairs]:
    """Each object of ``value``, at any depth, in the order the answer writes them."""
    if isinstance(value, Pairs):
        return [value, *(found for _, item in value for found in objects_in(item))]
    return [found for item in value for found in objects_in(item)] if isinstance(value, list) else []


@st.composite
def hostile_answers(draw) -> tuple[str, str]:
    """A valid answer of either contract, with 1 to 5 hostile changes, each at one of its objects: a stray key (KEYS) with a
    HOSTILE_JSON value at any place, a key repeated with a HOSTILE_JSON value, a field's value replaced by a HOSTILE_JSON
    value, or a list extended with copies of its entries to 5, 17, 37, 49 or 400 entries, past one window or another."""
    contract = draw(st.sampled_from(CONTRACTS))
    value = as_pairs(copy.deepcopy(OPENING_ANSWER if contract == OPENING else MINUTES_ANSWER))
    for _ in range(draw(st.integers(1, 5))):
        target = draw(st.sampled_from(objects_in(value)))
        change = draw(st.sampled_from(("stray", "repeat", "replace", "extend")))
        lists = [index for index, (_, item) in enumerate(target) if isinstance(item, list) and item]
        if change == "stray" or not target:
            target.insert(draw(st.integers(0, len(target))), (draw(KEYS), draw(HOSTILE_JSON)))
        elif change == "repeat":
            target.append((draw(st.sampled_from([key for key, _ in target])), draw(HOSTILE_JSON)))
        elif change == "replace" or not lists:
            index = draw(st.integers(0, len(target) - 1))
            target[index] = (target[index][0], draw(HOSTILE_JSON))
        else:
            key, entries = target[draw(st.sampled_from(lists))]
            size = draw(st.sampled_from((5, 17, 37, 49, 400)))
            entries.extend(copy.deepcopy(entries[index % len(entries)]) for index in range(len(entries), size))
    return contract, as_json(value)


#: The rules salvaging a kept contribution again may record: none of them changes or drops anything.
UNCHANGED = {"not_assessed", "lean_renormalized", "lean_flagged", "no_position"}


@settings(max_examples=1200, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large])
@given(hostile_answers())
def test_salvage_returns_for_any_answer_and_records_each_change_within_its_bounds(answer):
    """The class of answer-controlled data (keys, values and lengths at the bounds above, of every character class, at
    every object of both contracts): salvage returns; an opening is kept unless it is longer than salvage reads; every
    action is one storable line within its bounds and the repair turn within MAX_REPAIR; and a kept contribution is
    valid, and salvaging it again changes and drops nothing."""
    contract, text = answer
    scope = SCOPE if contract == OPENING else MINUTES_SCOPE
    result = salvage(contract, scope, text)
    assert bounded(result) == []
    rules = [item.rule for item in result.actions]
    assert result.kept or contract == MINUTES or rules == ["too_long"], rules[:3]
    if result.kept:
        assert violations(parsed(dump(result.contribution)), schema(contract)) == []
        again = salvage(contract, scope, dump(result.contribution))
        assert again.contribution == result.contribution and again.position == result.position and again.unsupported == ()
        assert {item.rule for item in again.actions} <= UNCHANGED
