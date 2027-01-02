"""The per-stage output contracts rr_opening_v1 and rr_minutes_v1 (deliberation/schemas.py; IMPROVEMENT_PLAN 4.4; rd-4's
acceptance point 1): byte-stable, hash-pinned schemas; a description on every field; analysis before verdict; no field
named or framed as reasoning, and no free-text dissent or critical_defects; static handle families under $defs; and a
schema budget against each vendor's documented limits.

The vendor limits, each read on 2026-12-19 from the vendor's own page:

- OpenAI, developers.openai.com/api/docs/guides/structured-outputs, "Supported schemas": an object at the root, not
  anyOf; every field required and additionalProperties false; "The root schema and each definition have separate limits
  of 5,000 object properties"; "up to 10 levels of nesting"; property names, definition names and enum and const string
  values together at most 120,000 Unicode code points; "All enum values, including null, count toward the limit of 1,000
  values per schema", and an enum of more than 250 values holds at most 15,000 code points of strings; allOf, not,
  dependentRequired, dependentSchemas, if, then and else are not supported.
- Anthropic, platform.claude.com/docs/en/build-with-claude/structured-outputs/schema-rules: no recursive schema, no oneOf
  or not, no anyOf beside type or properties ("annotations such as title and description are fine"), enum values that
  are strings, numbers, booleans or nulls, additionalProperties false; at most 24 optional parameters and 16 parameters
  with union types (anyOf or type arrays) across a request's strict schemas; properties keep the schema's order, with
  required properties first.
- Gemini, aistudio.google.com/docs/structured-output: the keywords it lists (type, title, description, properties,
  required, additionalProperties, enum, format, minimum, maximum, items, prefixItems, minItems, maxItems, anyOf, oneOf) and
  $ref and $defs in its examples; anyOf is ignored beside a sibling type; its state machine "enforces limits on total
  states, branching paths, and nesting depth" without numbers, so the audit's offline proxy for it stands in
  (register_support.unrolled_size), held below the smallest schema publicly reported refused. Whether Gemini accepts the
  150-value evidence enum is a live probe of rd-20.
"""

from __future__ import annotations

from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

from pydantic import ValidationError
import pytest

from backend.tests.hang_guard import HANG_GUARD_SECONDS
from round_robin.deliberation import schemas
from round_robin.deliberation.schemas import (CONTRACTS, FAMILIES, KEYWORDS, LAST, MINUTES, OPENING, SCHEMA_SHA256, VERDICTS, Alternative, Cell,
                                              ClerkQuestion, ContractError, Finding, Opening, Point, Question, Quote, Unknown, dump, schema, schema_bytes)
from round_robin.providers.structured import PROFILES, allowlisted_schema

from backend.tests.register.register_support import SMALLEST_REFUSED_PROXY, schema_nodes, unrolled_size

SNAPSHOTS = Path(__file__).with_name("snapshots")
#: The pins, written here a second time so that a change to the module's pin alone also fails.
PINNED = {OPENING: "7c219cf5ad53b5665bc8f6418e6c3c18d4aab7ef2eff5c6bb44fa7d9c325c0cc",
          MINUTES: "6871ea797475fe9ac04893428c05f52754f0b3f8ea53ca7fba482e72c23294db"}
#: Each object's properties in the order the contract writes them.
ORDER = {
    (OPENING, ""): ("findings", "cells", "unknowns", "case", "questions_for_owner", "alternatives", "ranking", "p_best"),
    (OPENING, "finding"): ("options", "quotes", "calculations", "text"),
    (OPENING, "quote"): ("evidence", "text"),
    (OPENING, "cell"): ("option", "criterion", "quotes", "calculations", "reason", "verdict", "decisive"),
    (OPENING, "unknown"): ("options", "criteria", "text", "decisive"),
    (OPENING, "question"): ("question", "blocking", "would_change"),
    (OPENING, "alternative"): ("label", "case"),
    (MINUTES, ""): ("reasons", "what_would_change", "next_steps", "questions_for_owner", "headline"),
    (MINUTES, "point"): ("cites", "text"),
    (MINUTES, "question"): ("question", "blocking", "would_change"),
    (MINUTES, "headline"): ("text", "status", "options"),
}
#: The fields that state a verdict, per object; and the root fields each contract writes last.
VERDICT_FIELDS = {"cell": ("verdict", "decisive"), "unknown": ("decisive",), "question": ("blocking", "would_change"), "headline": ("status", "options")}
WRITTEN_LAST = {OPENING: ("questions_for_owner", "alternatives", "ranking", "p_best"), MINUTES: ("questions_for_owner", "headline")}
#: IMPROVEMENT_PLAN 4.4's handle families: the five the contracts hold, and the claims (A1 to E30) and objections (X1 to
#: X60) of the exchange's stages, written here with the plan's numbers.
PLAN_FAMILIES = {"option": 9, "criterion": 12, "evidence": 150, "calculation": 40, "seat": 5, "claim": 5 * 30, "objection": 60}


def objects(contract: str) -> dict[str, dict]:
    """Each object of a contract's schema: the root as "", and each object under $defs by name."""
    document = schema(contract)
    return {"": document, **{name: node for name, node in document["$defs"].items() if node.get("type") == "object"}}


# --- Byte-stable and hash-pinned ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("contract", CONTRACTS)
def test_each_schema_is_its_snapshot_byte_for_byte_and_hashes_to_its_pin(contract):
    data = schema_bytes(contract)
    assert data == (SNAPSHOTS / f"{contract}.json").read_bytes()
    assert hashlib.sha256(data).hexdigest() == SCHEMA_SHA256[contract] == PINNED[contract]
    assert json.dumps(json.loads(data), ensure_ascii=False, separators=(",", ":")).encode("utf-8") == data
    assert schema(contract) == json.loads(data) and schema(contract) is not schema(contract)


def test_the_schemas_are_the_same_bytes_in_processes_with_other_hash_seeds():
    script = ("import hashlib, sys; sys.path[:0] = ['backend/src', '.']\n"
              "from round_robin.deliberation.schemas import CONTRACTS, generate, MODELS\nimport json\n"
              "print([hashlib.sha256(json.dumps(generate(MODELS[name]), ensure_ascii=False, separators=(',', ':')).encode()).hexdigest() for name in CONTRACTS])")
    root = Path(__file__).resolve().parents[3]
    outputs = {subprocess.run([sys.executable, "-c", script], cwd=root, env={**os.environ, "PYTHONHASHSEED": seed}, capture_output=True, text=True,
                              check=True, timeout=HANG_GUARD_SECONDS).stdout for seed in ("0", "1", "4242")}
    assert outputs == {f"{[PINNED[name] for name in CONTRACTS]}\n"}


def test_a_schema_that_no_longer_hashes_to_its_pin_is_refused(monkeypatch):
    monkeypatch.setitem(SCHEMA_SHA256, OPENING, "0" * 64)
    schemas._generated.cache_clear()
    try:
        with pytest.raises(ContractError, match="pinned SHA-256"):
            schema_bytes(OPENING)
        with pytest.raises(ContractError, match="pinned SHA-256"):
            schema(OPENING)
    finally:
        schemas._generated.cache_clear()


@pytest.mark.parametrize("name", ["rr_opening_v2", "", None, b"rr_opening_v1", 1])
def test_an_unknown_contract_is_refused(name):
    with pytest.raises(ContractError):
        schema_bytes(name)


# --- Descriptions, order and words ----------------------------------------------------------------------------------------


def one_line(text: object) -> bool:
    return type(text) is str and bool(text.strip()) and "\n" not in text and len(text) <= 300


@pytest.mark.parametrize("contract", CONTRACTS)
def test_every_field_object_and_family_has_a_one_line_description(contract):
    document = schema(contract)
    for name, node in objects(contract).items():
        assert one_line(node["description"]), (contract, name)
        for field, child in node["properties"].items():
            assert one_line(child["description"]), (contract, name, field)
            items = child.get("items")
            # An array's items are one $ref, an anyOf of $refs or a number, described by the array itself.
            assert items is None or set(items) == {"$ref"} or items == {"type": "number"} or list(items) == ["anyOf"] and all(
                set(branch) == {"$ref"} for branch in items["anyOf"]), (contract, name, field)
    for name in FAMILIES.keys() & document["$defs"].keys():
        assert one_line(document["$defs"][name]["description"])


def test_the_clerks_questions_are_described_for_the_clerk():
    """The clerk ranks nothing, so the minutes' questions carry ClerkQuestion's descriptions, which speak of the decision,
    and the opening's carry Question's, which speak of the seat's ranking; the opening's schema keeps its pin."""
    nodes = {MINUTES: schema(MINUTES)["$defs"]["question"], OPENING: schema(OPENING)["$defs"]["question"]}
    for contract, model in ((MINUTES, ClerkQuestion), (OPENING, Question)):
        assert nodes[contract]["description"] == model.DESCRIPTION
        assert {name: child["description"] for name, child in nodes[contract]["properties"].items()} == {
            name: info.description for name, info in model.model_fields.items()}
    assert "ranking" not in schema_bytes(MINUTES).decode("utf-8") and "your ranking" in json.dumps(nodes[OPENING])
    assert PINNED[OPENING] == "7c219cf5ad53b5665bc8f6418e6c3c18d4aab7ef2eff5c6bb44fa7d9c325c0cc"


def test_a_field_without_a_description_cannot_be_generated(monkeypatch):
    info = schemas.Cell.model_fields["reason"]
    monkeypatch.setattr(info, "description", None)
    with pytest.raises(ContractError, match="Cell.reason needs a one-line description"):
        schemas.generate(schemas.Opening)


@pytest.mark.parametrize("contract", CONTRACTS)
def test_analysis_precedes_verdict_in_every_object(contract):
    found = objects(contract)
    assert {name for (owner, name) in ORDER if owner == contract} == set(found)
    for name, node in found.items():
        properties = tuple(node["properties"])
        assert properties == ORDER[(contract, name)] and node["required"] == list(properties)
        verdicts = VERDICT_FIELDS.get(name, ())
        assert VERDICTS.get(name, ()) == verdicts
        assert properties[len(properties) - len(verdicts):] == verdicts
    assert LAST[contract] == WRITTEN_LAST[contract] == ORDER[(contract, "")][-len(WRITTEN_LAST[contract]):]


@pytest.mark.parametrize("contract", CONTRACTS)
def test_no_contract_names_or_frames_a_field_as_reasoning_and_none_has_dissent_or_critical_defects(contract):
    text = schema_bytes(contract).decode("utf-8").lower()
    for word in ("reasoning", "dissent", "critical_defects", "critical defects", "chain of thought", "think step"):
        assert word not in text, word


# --- Handles and keywords ----------------------------------------------------------------------------------------------------


def test_the_handle_families_are_the_plans():
    assert {name: values for name, (values, _) in FAMILIES.items()} == {
        "option": (*(f"O{index}" for index in range(1, 9)), "DEFER"), "criterion": tuple(f"K{index}" for index in range(1, 13)),
        "evidence": tuple(f"E{index}" for index in range(1, 151)), "calculation": tuple(f"C{index}" for index in range(1, 41)),
        "seat": ("A", "B", "C", "D", "E")}


@pytest.mark.parametrize("contract, families", [(OPENING, ("option", "criterion", "evidence", "calculation")),
                                                (MINUTES, ("option", "criterion", "evidence", "calculation", "seat"))])
def test_each_family_is_one_static_enum_under_defs(contract, families):
    document = schema(contract)
    enums = [node for node in schema_nodes(document) if "enum" in node]
    family_enums = {name: node for name, node in document["$defs"].items() if name in FAMILIES}
    assert tuple(family_enums) == families
    for name, node in family_enums.items():
        assert node == {"type": "string", "enum": list(FAMILIES[name][0]), "description": FAMILIES[name][1]}
    others = [node for node in enums if node not in family_enums.values()]
    assert all(not set(node["enum"]) & {value for name in FAMILIES for value in FAMILIES[name][0]} for node in others)


@pytest.mark.parametrize("contract", CONTRACTS)
def test_each_schema_holds_only_its_keywords_and_every_vendor_profile_keeps_it_byte_for_byte(contract):
    document = schema(contract)
    nodes = list(schema_nodes(document))
    assert set().union(*(set(node) for node in nodes)) <= KEYWORDS
    assert all(set(node) == {"$ref"} for node in nodes if "$ref" in node)
    assert not [node for node in nodes if "anyOf" in node and {"type", "properties"} & set(node)]
    for node in nodes:
        if node.get("type") == "object":
            assert node["additionalProperties"] is False and node["required"] == list(node["properties"])
    for profile in PROFILES:
        assert json.dumps(allowlisted_schema(document, profile), separators=(",", ":"), ensure_ascii=False).encode() == schema_bytes(contract), profile


# --- The schema budget --------------------------------------------------------------------------------------------------------


def unrolled(root: dict, node: dict, seen: tuple[str, ...] = ()) -> list[dict]:
    """Every node reachable from ``node``, each $ref followed at each use; raises on a cycle."""
    if "$ref" in node:
        name = node["$ref"].removeprefix("#/$defs/")
        assert name not in seen, f"recursive $ref {name}"
        return unrolled(root, root["$defs"][name], (*seen, name))
    children = [*node.get("properties", {}).values(), *node.get("anyOf", [])] + ([node["items"]] if isinstance(node.get("items"), dict) else [])
    return [node, *(found for child in children for found in unrolled(root, child, seen))]


def depth(root: dict, node: dict) -> int:
    """Object nesting levels, $refs followed."""
    if "$ref" in node:
        return depth(root, root["$defs"][node["$ref"].removeprefix("#/$defs/")])
    children = [*node.get("properties", {}).values(), *node.get("anyOf", [])] + ([node["items"]] if isinstance(node.get("items"), dict) else [])
    return max((depth(root, child) for child in children), default=0) + (node.get("type") == "object")


def budget(document: dict) -> dict:
    """The figures each vendor's documented limits bound (see the module's docstring)."""
    nodes = list(schema_nodes(document))
    enums = [value for node in nodes for value in node.get("enum", [])]
    names = [name for node in nodes for name in node.get("properties", {})] + list(document.get("$defs", {}))
    reached = unrolled(document, document)
    return {"enum_values": len(enums), "largest_enum": max((len(node["enum"]) for node in nodes if "enum" in node), default=0),
            "string_size": sum(len(item) for item in names + [value for value in enums if isinstance(value, str)]),
            "properties": sum(len(node.get("properties", {})) for node in nodes), "depth": depth(document, document),
            "unions": sum(1 for node in reached if "anyOf" in node), "optional": sum(len(set(node.get("properties", {})) - set(node.get("required", [])))
                                                                                 for node in nodes),
            "gemini_proxy": unrolled_size(document)}


#: Each contract's figures, pinned so that a schema change that moves them is seen.
FIGURES = {OPENING: {"enum_values": 215, "largest_enum": 150, "depth": 3, "unions": 4, "optional": 0, "gemini_proxy": 490},
           MINUTES: {"enum_values": 222, "largest_enum": 150, "depth": 2, "unions": 4, "optional": 0, "gemini_proxy": 687}}


@pytest.mark.parametrize("contract", CONTRACTS)
def test_every_schema_fits_each_vendors_documented_limits(contract):
    document = schema(contract)
    figures = budget(document)
    assert {key: figures[key] for key in FIGURES[contract]} == FIGURES[contract]
    # OpenAI.
    assert document["type"] == "object" and "anyOf" not in document
    assert figures["enum_values"] <= 1000 and figures["largest_enum"] <= 250 and figures["string_size"] <= 120_000
    assert figures["properties"] <= 5000 and figures["depth"] <= 10
    assert not {"allOf", "not", "oneOf", "if", "then", "else", "dependentRequired", "dependentSchemas"} & set().union(*map(set, schema_nodes(document)))
    # Anthropic: no recursion (unrolled() raises on a cycle), no optional parameter, at most 16 union-typed parameters
    # even when each use of a $defs entry counts, and enum values that are strings.
    assert figures["optional"] == 0 and figures["unions"] <= 16
    assert all(isinstance(value, str) for node in schema_nodes(document) for value in node.get("enum", []))
    # Gemini: the audit's offline proxy for its state machine, below the smallest schema publicly reported refused.
    assert figures["gemini_proxy"] < SMALLEST_REFUSED_PROXY


def test_the_plans_seven_handle_families_total_about_430_values_and_fit_openais_limit():
    """IMPROVEMENT_PLAN 4.4 counts about 430 enum values for its seven families; the contracts hold five of them, and a
    schema that held all seven, each referenced once, would still fit OpenAI's 1,000 values per schema."""
    assert {name: len(values) for name, (values, _) in FAMILIES.items()} == {name: PLAN_FAMILIES[name] for name in FAMILIES}
    total = sum(PLAN_FAMILIES.values())
    assert total == 426 and abs(total - 430) <= 5 and total + len(schemas.BOARD_VERDICTS) + len(schemas.STATUSES) <= 1000
    largest = {"type": "object", "properties": {name: {"type": "array", "items": {"type": "string", "enum": [f"{name}{index}" for index in range(size)]}}
                                                for name, size in PLAN_FAMILIES.items()}}
    assert budget({**largest, "required": list(largest["properties"]), "additionalProperties": False})["enum_values"] == 426



# --- The models ---------------------------------------------------------------------------------------------------------------

CELL = {"option": "O1", "criterion": "K1", "quotes": (), "calculations": (), "reason": "", "verdict": "pass", "decisive": False}
OPENING_FIELDS = {"findings": (), "cells": (), "unknowns": (), "case": "", "questions_for_owner": (), "alternatives": (), "ranking": ("O1", "DEFER"),
                  "p_best": ()}


@pytest.mark.parametrize("model, values", [
    (Cell, {**CELL, "calculations": ("C1", "C1")}), (Cell, {**CELL, "option": "O9"}), (Cell, {**CELL, "reason": "x" * 2001}),
    (Cell, {**CELL, "reason": "a\x00b"}), (Cell, {**CELL, "verdict": "maybe"}), (Cell, {**CELL, "quotes": [{"evidence": "E1", "text": "a"}]}),
    (Cell, {**CELL, "stray": 1}), (Quote, {"evidence": "E151", "text": "a"}), (Cell, {key: value for key, value in CELL.items() if key != "reason"}),
    (Cell, {**CELL, "reason": "a\ud800b"}), (Cell, {**CELL, "quotes": (Quote(evidence="E1", text="a"),) * 5}), (Cell, {**CELL, "decisive": 1}),
    (Opening, {**OPENING_FIELDS, "cells": (Cell(**CELL), Cell(**CELL))}), (Opening, {**OPENING_FIELDS, "ranking": ("O1", "O1")}),
    (Opening, {**OPENING_FIELDS, "p_best": (Decimal("1"),)}), (Opening, {**OPENING_FIELDS, "p_best": (Decimal("1.5"), Decimal("-0.5"))}),
    (Opening, {**OPENING_FIELDS, "p_best": (Decimal("0.5"), Decimal("0.4"))}), (Opening, {**OPENING_FIELDS, "p_best": (0.5, 0.5)}),
    (Unknown, {"options": (), "criteria": (), "text": " ", "decisive": False}), (Quote, {"evidence": "E1", "text": ""}),
    (Finding, {"options": (), "quotes": (), "calculations": (), "text": "\n"}), (Question, {"question": "\u3000", "blocking": True, "would_change": True}),
    (Alternative, {"label": "", "case": "x"}), (Point, {"cites": (), "text": "\t"}), (ClerkQuestion, {"question": "", "blocking": True, "would_change": True}),
])
def test_a_model_refuses_a_value_outside_its_contract(model, values):
    with pytest.raises(ValidationError):
        model(**values)


def test_a_model_takes_blank_text_where_the_text_is_not_essential():
    assert Cell(**{**CELL, "reason": " "}).reason == " " and Alternative(label="Lease", case="").case == ""


def test_a_model_takes_a_lean_within_002_of_1_and_dump_writes_its_numbers_as_json_numbers():
    opening = Opening(**{**OPENING_FIELDS, "p_best": (Decimal("0.5"), Decimal("0.49"))})
    assert dump(opening).endswith('"ranking":["O1","DEFER"],"p_best":[0.5,0.49]}')


@pytest.mark.parametrize("values", [{**CELL, "reason": object()}, {**CELL, "verdict": "maybe"}, {**CELL, "calculations": ["C1"]}])
def test_dump_validates_a_model_built_without_validation_again(values):
    with pytest.raises(ContractError, match="breaks its contract"):
        dump(Cell.model_construct(**values))
    with pytest.raises(ContractError, match="takes a contract model"):
        dump(values)
