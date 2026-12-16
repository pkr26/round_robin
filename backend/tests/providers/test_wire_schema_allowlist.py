"""Each vendor is sent only the JSON Schema keywords its documentation settles (gap-vendor-schema-1 and -2; docs/adr/0021).

The acceptance of x-gap-vendor-schema-1 beyond its two registered checks
(backend/tests/register/test_register_providers.py::test_gemini_receives_a_schema_it_can_compile and
::test_openai_receives_only_the_length_keywords_it_accepts):

- the per-vendor keyword allowlist of providers/structured.py, held against VENDOR_DOCUMENTED, an oracle written here from
  the vendors' own pages (read 2026-12-16), on ProviderOutput's schema and, as Hypothesis properties, on any schema;
- the schema budget of each vendor's wire schema: the size and complexity limits each vendor documents, and for Gemini the
  audit's unrolled-size proxy (probes/audit/gaps2/vendor-schema/expansion.py);
- the choice of OpenAI's profile from the run's frozen operator configuration, and the configuration's record of a
  conformance probe (capabilities.openai.schema_acceptance);
- a vendor's refusal of the schema itself, provider_schema_rejected with the vendor's message, and its moderator fallback;
- the flag: a run frozen without ROUND_ROBIN_REAL_MODEL_V0 sends, classifies and recovers exactly as before.

Everything runs offline, over httpx.MockTransport with synthetic keys. rd-11 harvests the allowlist into
gateway/structured.py and runs these cases against it.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
import json
import time
from types import SimpleNamespace

import httpx
from hypothesis import given, settings, strategies as st
from pydantic import ValidationError
import pytest
from sqlalchemy import select

from backend.tests.register.register_support import (ANTHROPIC_TOO_COMPLEX, GEMINI_TOO_MANY_STATES, OPENAI_MIN_LENGTH_REFUSED, SMALLEST_REFUSED_PROXY,
                                                     MeetingResult, make_factory, schema_meeting, schema_nodes, sent_schema, unrolled_size)
from round_robin.database.models import Attempt, utcnow
from round_robin.fixtures import sample_brief
from round_robin.orchestration import policies
from round_robin.providers import structured
from round_robin.providers.base import ProviderFailure, ProviderOutput, ProviderRequest
from round_robin.providers.error_classifier import MAX_ERROR_BYTES, MAX_VENDOR_MESSAGE_CHARS, classify, schema_rejection
from round_robin.providers.http import HTTPProvider, _output_schema, _wire_output_schema, flagged_wire_schemas, request_contract
from round_robin.providers.structured import (ANNOTATIONS, CONSTRAINTS, PROFILES, STRUCTURE, allowlisted_schema, schema_digest, schema_profile,
                                              wire_schema)
from round_robin.schemas.provider_configuration import ProviderConfiguration

FLAG = "ROUND_ROBIN_REAL_MODEL_V0"
PROVIDERS = ("openai", "anthropic", "google")

#: The oracle: what each vendor's own documentation settles, read 2026-12-16, independently of providers/structured.py.
#: ``keywords`` are kept beyond the common structure; ``formats`` the format values kept; ``min_items`` the largest minItems
#: kept (None: any); ``simple_patterns`` whether a pattern must avoid features the vendor does not settle.
VENDOR_DOCUMENTED = {
    # platform.claude.com/docs/en/build-with-claude/structured-outputs, "JSON Schema limitations": "enum and const",
    # "String formats: date-time, time, date, duration, email, hostname, uri, ipv4, ipv6, uuid", "Array minItems (only
    # values 0 and 1 supported)", the "Pattern support (regex)" accordion, and "annotations such as title and description
    # are fine"; "Numerical constraints", "String constraints (minLength, maxLength)" and "Array constraints beyond minItems
    # of 0 or 1" are not supported ("you'll receive a 400 error").
    "anthropic": {"keywords": {"title", "pattern", "format", "const", "minItems"},
                  "formats": {"date-time", "time", "date", "duration", "email", "hostname", "uri", "ipv4", "ipv6", "uuid"},
                  "min_items": 1, "simple_patterns": True},
    # developers.openai.com/api/docs/guides/structured-outputs, "Supported schemas": pattern and format (date-time, time,
    # date, duration, email, hostname, ipv4, ipv6, uuid) for strings, multipleOf, maximum, exclusiveMaximum, minimum and
    # exclusiveMinimum for numbers, minItems and maxItems for arrays. minLength and maxLength are listed too, since a
    # revision after the audit's copy of 2026-11-29; they wait on a recorded probe (openai-length-keywords).
    "openai": {"keywords": {"pattern", "format", "multipleOf", "maximum", "exclusiveMaximum", "minimum", "exclusiveMinimum", "minItems", "maxItems"},
               "formats": {"date-time", "time", "date", "duration", "email", "hostname", "ipv4", "ipv6", "uuid"}, "min_items": None, "simple_patterns": False},
    "openai-length-keywords": {"keywords": {"pattern", "format", "multipleOf", "maximum", "exclusiveMaximum", "minimum", "exclusiveMinimum", "minItems",
                                            "maxItems", "minLength", "maxLength"},
                               "formats": {"date-time", "time", "date", "duration", "email", "hostname", "ipv4", "ipv6", "uuid"}, "min_items": None,
                               "simple_patterns": False},
    # The same page: "For fine-tuned models, we additionally do not support" minLength, maxLength, pattern, format, minimum,
    # maximum, multipleOf, patternProperties, minItems and maxItems; it does not settle the exclusive bounds for them.
    "openai-fine-tuned": {"keywords": set(), "formats": set(), "min_items": None, "simple_patterns": False},
    # aistudio.google.com/docs/structured-output (generateContent): title, description, properties, required,
    # additionalProperties, enum, format ("such as date-time, date, time"), minimum, maximum, items, prefixItems, minItems,
    # maxItems and anyOf; "Array bounds such as minItems and maxItems duplicate the item schema for each counted position,
    # and numeric bounds (minimum and maximum) also increase the state space", so only minItems up to 1 is kept.
    "google": {"keywords": {"title", "format", "minItems"}, "formats": {"date-time", "date", "time"}, "min_items": 1, "simple_patterns": False},
}
#: The regular-expression features Anthropic does not settle: backreferences, lookarounds, word boundaries and {n,m}.
UNSETTLED_REGEXES = (r"^(a)\1$", r"^(?=a)a$", r"^(?!a)b$", r"^(?<=a)b$", r"^(?<!a)b$", r"^\bword\b$", r"^\Bx$", r"^a{2,90}$")
SIMPLE_REGEXES = (r"^[a-z][a-z0-9_:-]+$", r"^new_claim_[1-9][0-9]*$", r"^\d+(\.\d+)?$", r"^(ab|cd)+$", r"^\w\s?$")


def oracle_keeps(profile: str, key: str, value) -> bool:
    """Whether VENDOR_DOCUMENTED keeps a keyword, with its value, for a profile."""
    rules = VENDOR_DOCUMENTED[profile]
    if key in STRUCTURE:
        return True
    if key not in rules["keywords"]:
        return False
    if key == "format":
        return value in rules["formats"]
    if key == "minItems":
        return rules["min_items"] is None or type(value) is int and 0 <= value <= rules["min_items"]
    if key == "pattern" and rules["simple_patterns"]:
        unsettled = [f"\\{digit}" for digit in "123456789"] + ["(?=", "(?!", "(?<=", "(?<!", "\\b", "\\B", "{"]
        return not any(feature in value for feature in unsettled)
    return True


def paired_nodes(local: dict, wire: dict):
    """Each node of a local schema with the node the allowlist made of it, by position."""
    pending = [(local, wire)]
    while pending:
        before, after = pending.pop()
        yield before, after
        for key in ("properties", "$defs"):
            assert set(before.get(key, {})) == set(after.get(key, {}))
            pending += [(before[key][name], after[key][name]) for name in before.get(key, {})]
        assert len(before.get("anyOf", [])) == len(after.get("anyOf", []))
        pending += list(zip(before.get("anyOf", []), after.get("anyOf", [])))
        if isinstance(before.get("items"), dict):
            pending.append((before["items"], after["items"]))


def assert_follows_the_oracle(local: dict, wire: dict, profile: str) -> None:
    """The allowlist's contract for one profile, node by node: the structure is kept; every keyword sent is one the oracle
    keeps; every constraint is either sent with its value or stated in its node's description, never lost; ``default`` and
    every annotation the oracle does not keep are gone; and every object requires all its properties and allows no others."""
    for before, after in paired_nodes(local, wire):
        assert all(key in STRUCTURE or oracle_keeps(profile, key, value) for key, value in after.items()), (profile, after)
        assert {key: before[key] for key in ("type", "enum", "$ref") if key in before} == {key: after[key] for key in ("type", "enum", "$ref") if key in after}
        moved = {key: value for key, value in before.items() if key in CONSTRAINTS and not oracle_keeps(profile, key, value)}
        for key, value in before.items():
            if key in CONSTRAINTS and key not in moved:
                assert after[key] == value, (profile, key)
            if key in ANNOTATIONS:
                assert (key in after) is (key != "default" and oracle_keeps(profile, key, value)), (profile, key)
        description = before.get("description", "")
        if moved:
            description = (description + " Application validation requires " + ", ".join(f"{key}={value}" for key, value in sorted(moved.items())) + ".").strip()
        assert after.get("description", "") == description, (profile, before, after)
        if before.get("type") == "object":
            assert after["required"] == list(before.get("properties", {})) and after["additionalProperties"] is False


# --- the allowlist on the shipped schema ------------------------------------------------------------------------------

def test_each_profile_keeps_exactly_the_keywords_its_vendor_documents():
    # A tripwire: a keyword joins or leaves a profile only with its source quoted in VENDOR_DOCUMENTED and docs/adr/0021.
    assert set(PROFILES) == set(VENDOR_DOCUMENTED) == {"anthropic", "openai", "openai-length-keywords", "openai-fine-tuned", "google"}
    for name, rules in PROFILES.items():
        documented = VENDOR_DOCUMENTED[name]
        assert (set(rules.keywords), set(rules.formats), rules.min_items_at_most, rules.simple_patterns) == (
            documented["keywords"], documented["formats"], documented["min_items"], documented["simple_patterns"]), name
    assert STRUCTURE == {"type", "properties", "required", "additionalProperties", "items", "anyOf", "enum", "$ref", "$defs", "description"}
    assert not STRUCTURE & CONSTRAINTS and not STRUCTURE & ANNOTATIONS and not CONSTRAINTS & ANNOTATIONS


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_the_shipped_schema_follows_each_vendors_documentation(profile):
    local = _output_schema()
    wire = flagged_wire_schemas()[profile]
    assert wire == allowlisted_schema(local, profile)
    assert_follows_the_oracle(local, wire, profile)
    # Every bound of the local schema is still enforced locally, whether or not it is sent.
    assert ProviderOutput.model_json_schema()["properties"]["summary"]["maxLength"] == 4000


def test_the_anthropic_schema_is_unchanged_byte_for_byte():
    # Acceptance (5): Claude's flagged schema is exactly the standard one, in the same key order as sent on the wire.
    assert json.dumps(flagged_wire_schemas()["anthropic"]) == json.dumps(wire_schema(_output_schema(), "anthropic")) == json.dumps(_wire_output_schema("anthropic"))


def test_each_vendor_profile_sends_what_its_finding_requires():
    local, wire = _output_schema(), flagged_wire_schemas()

    def found(schema, *names):
        return sorted({key for node in schema_nodes(schema) for key in names if key in node})

    def values(schema, *names):
        return sorted((key, node[key]) for node in schema_nodes(schema) for key in names if key in node)

    # Gemini: no counted position beyond the first, no length, no pattern; the proxy far below the smallest refusal.
    assert not found(wire["google"], "maxItems", "minLength", "maxLength", "pattern")
    assert values(wire["google"], "minItems") == [("minItems", 1)]
    assert unrolled_size(wire["google"]) * 4 <= SMALLEST_REFUSED_PROXY < unrolled_size(_wire_output_schema("google"))
    # OpenAI: no length without a probe; with one, the local lengths exactly; its other documented constraints as local.
    assert not found(wire["openai"], "minLength", "maxLength", "title")
    assert values(wire["openai-length-keywords"], "minLength", "maxLength") == values(local, "minLength", "maxLength") != []
    for profile in ("openai", "openai-length-keywords"):
        assert values(wire[profile], "pattern", "maxItems", "minItems") == values(local, "pattern", "maxItems", "minItems")
    # A fine-tuned OpenAI model: nothing beyond the structure.
    assert set().union(*(node.keys() for node in schema_nodes(wire["openai-fine-tuned"]))) <= STRUCTURE


# --- the schema budget of each vendor (its documented limits) -----------------------------------------------------------

def resolve(root: dict, node: dict) -> dict:
    while "$ref" in node:
        target = root
        for part in node["$ref"].lstrip("#/").split("/"):
            target = target[part]
        node = target
    return node


def object_depth(root: dict, node: dict | None = None) -> int:
    node = resolve(root, root if node is None else node)
    children = [*node.get("properties", {}).values(), *node.get("anyOf", [])] + ([node["items"]] if isinstance(node.get("items"), dict) else [])
    deepest = max((object_depth(root, child) for child in children), default=0)
    return deepest + (1 if node.get("type") == "object" else 0)


def test_every_wire_schema_fits_its_vendors_documented_limits():
    for profile, schema in flagged_wire_schemas().items():
        nodes = list(schema_nodes(schema))
        objects = [node for node in nodes if node.get("type") == "object"]
        # Every vendor: closed objects with every property required, and a $ref without siblings.
        assert all(node["additionalProperties"] is False and node["required"] == list(node.get("properties", {})) for node in objects), profile
        assert all(set(node) == {"$ref"} for node in nodes if "$ref" in node), profile
        # Anthropic and Gemini: anyOf never beside type or properties (Anthropic refuses it; Gemini ignores such an anyOf).
        assert not [node for node in nodes if "anyOf" in node and {"type", "properties"} & node.keys()], profile
        if profile == "anthropic":
            # "Optional parameters 24" and "Parameters with union types 16" (Anthropic, "Schema complexity limits").
            unions = sum(1 for node in objects for child in node.get("properties", {}).values() if "anyOf" in child or isinstance(child.get("type"), list))
            assert sum(len(set(node.get("properties", {})) - set(node["required"])) for node in objects) == 0 and unions <= 16
            assert all(oracle_keeps("anthropic", "pattern", node["pattern"]) for node in nodes if "pattern" in node)
            assert all(node.get("minItems", 0) in (0, 1) for node in nodes)
        elif profile.startswith("openai"):
            # OpenAI: an object at the root, at most 5,000 properties, 10 levels of nesting, 1,000 enum values and 120,000
            # characters of property names, definition names, enum and const values.
            assert schema["type"] == "object" and "anyOf" not in schema
            names = [name for node in nodes for name in node.get("properties", {})] + list(schema.get("$defs", {}))
            enums = [value for node in nodes for value in node.get("enum", [])]
            assert len(names) <= 5000 and object_depth(schema) <= 10 and len(enums) <= 1000
            assert sum(len(str(item)) for item in names + enums) <= 120_000
        else:
            assert profile == "google" and unrolled_size(schema) * 4 <= SMALLEST_REFUSED_PROXY
            assert not [node for node in nodes if "maxItems" in node or node.get("minItems", 0) > 1]


# --- properties of the allowlist on any schema ----------------------------------------------------------------------------

STRING_CONSTRAINTS = st.fixed_dictionaries({}, optional={
    "minLength": st.integers(0, 50), "maxLength": st.integers(1, 5000), "pattern": st.sampled_from(SIMPLE_REGEXES + UNSETTLED_REGEXES),
    "format": st.sampled_from(("date-time", "date", "time", "duration", "email", "hostname", "uri", "ipv4", "ipv6", "uuid", "regex", "byte")),
    "const": st.sampled_from(("fixed", "other"))})
NUMBER_CONSTRAINTS = st.fixed_dictionaries({}, optional={
    "minimum": st.integers(-5, 5), "maximum": st.integers(6, 100), "exclusiveMinimum": st.integers(-5, 5), "exclusiveMaximum": st.integers(6, 100),
    "multipleOf": st.integers(1, 5)})
ANNOTATION_VALUES = st.fixed_dictionaries({}, optional={"title": st.sampled_from(("Field", "Another title")), "default": st.none(),
                                                        "description": st.sampled_from(("A field.", "Use the brief's identifiers.")), "examples": st.just(["x"])})


def merged(*parts):
    return st.tuples(*parts).map(lambda items: {key: value for item in items for key, value in item.items()})


LEAVES = st.one_of(
    merged(st.just({"type": "string"}), STRING_CONSTRAINTS, ANNOTATION_VALUES),
    merged(st.sampled_from(({"type": "integer"}, {"type": "number"})), NUMBER_CONSTRAINTS, ANNOTATION_VALUES),
    merged(st.just({"type": "string"}), st.fixed_dictionaries({"enum": st.lists(st.sampled_from(("pass", "fail", "unknown")), min_size=1, max_size=3, unique=True)}),
           ANNOTATION_VALUES),
    st.just({"type": "boolean"}), st.just({"type": "null"}))


def nested(children):
    arrays = merged(st.fixed_dictionaries({"type": st.just("array"), "items": children}),
                    st.fixed_dictionaries({}, optional={"minItems": st.integers(0, 5), "maxItems": st.integers(1, 100), "uniqueItems": st.booleans()}),
                    ANNOTATION_VALUES)
    objects = merged(st.fixed_dictionaries({"type": st.just("object"), "properties": st.dictionaries(st.sampled_from(("alpha", "beta", "gamma", "delta")),
                                                                                                    children, min_size=1, max_size=3)}),
                     st.fixed_dictionaries({}, optional={"minProperties": st.integers(0, 2), "maxProperties": st.integers(3, 9)}), ANNOTATION_VALUES)
    unions = st.lists(children, min_size=2, max_size=3).map(lambda branches: {"anyOf": branches})
    return st.one_of(arrays, objects, unions)


SCHEMAS = st.recursive(LEAVES, nested, max_leaves=12).map(lambda node: {"type": "object", "properties": {"root": node}, "$defs": {"Shared": deepcopy(node)}})


@settings(max_examples=300, deadline=None)
@given(schema=SCHEMAS, profile=st.sampled_from(sorted(PROFILES)))
def test_the_allowlist_never_sends_an_unsettled_keyword_or_loses_a_constraint(schema, profile):
    original = deepcopy(schema)
    wire = allowlisted_schema(schema, profile)
    assert schema == original  # the local schema is never changed
    assert_follows_the_oracle(schema, wire, profile)
    assert allowlisted_schema(wire, profile) == wire  # applying it again changes nothing


@settings(max_examples=200, deadline=None)
@given(schema=SCHEMAS)
def test_the_anthropic_profile_is_the_standard_transformation_wherever_both_are_settled(schema):
    # On a schema without the features only one of them handles (a format or pattern Anthropic does not settle, const), the
    # Anthropic profile and the standard transformation agree, so the profile changes nothing that was already right.
    text = json.dumps(schema)
    plain = not any(token in text for token in ('"format"', '"const"', '"examples"', '"minProperties"', '"maxProperties"')) and not any(
        not oracle_keeps("anthropic", "pattern", node["pattern"]) for node in schema_nodes(schema) if "pattern" in node)
    if plain:
        assert allowlisted_schema(schema, "anthropic") == wire_schema(schema, "anthropic")


@pytest.mark.parametrize("profile", sorted(PROFILES))
@pytest.mark.parametrize("keyword", ["allOf", "oneOf", "not", "if", "prefixItems", "patternProperties", "definitions", "$id", "unevaluatedProperties"])
def test_a_keyword_the_allowlist_does_not_classify_is_refused_not_sent(profile, keyword):
    schema = {"type": "object", "properties": {"value": {"type": "string", keyword: [{"type": "string"}]}}}
    with pytest.raises(ValueError, match="not classified"):
        allowlisted_schema(schema, profile)


def test_a_constraint_that_would_be_described_beside_a_ref_is_refused():
    schema = {"type": "object", "properties": {"value": {"$ref": "#/$defs/Value", "maxLength": 5}}, "$defs": {"Value": {"type": "string"}}}
    with pytest.raises(ValueError, match=r"\$ref"):
        allowlisted_schema(schema, "google")
    with pytest.raises(ValueError, match="object"):
        allowlisted_schema({"type": "object", "properties": {"value": True}}, "openai")


# --- OpenAI's profile: the operator configuration's recorded probe ---------------------------------------------------------

LENGTH_DIGEST = schema_digest(flagged_wire_schemas()["openai-length-keywords"])
PINNED = "gpt-synthetic-pinned"


def probe_record(**changes) -> dict:
    return {"model": PINNED, "keywords": ["minLength", "maxLength"], "schema_sha256": LENGTH_DIGEST, "verified_at": "2026-12-16T00:00:00+00:00",
            "evidence_version": "synthetic-acceptance-probe", **changes}


@pytest.mark.parametrize(("provider", "model", "record", "expected"), [
    ("anthropic", "claude-pinned", None, "anthropic"),
    ("google", "gemini-pinned", probe_record(model="gemini-pinned"), "google"),
    ("openai", PINNED, None, "openai"),
    ("openai", PINNED, probe_record(), "openai-length-keywords"),
    ("openai", PINNED, probe_record(keywords=["maxLength", "minLength"]), "openai-length-keywords"),
    ("openai", PINNED, probe_record(model="another-model"), "openai"),
    ("openai", PINNED, probe_record(schema_sha256="0" * 64), "openai"),
    ("openai", PINNED, probe_record(keywords=["minLength"]), "openai"),
    ("openai", PINNED, probe_record(keywords=["minLength", "maxLength", "minLength"]), "openai"),
    ("openai", PINNED, probe_record(keywords="minLength,maxLength"), "openai"),
    ("openai", PINNED, probe_record(keywords=[1, 2]), "openai"),
    ("openai", PINNED, ["not", "a", "record"], "openai"),
    ("openai", "ft:gpt-4.1-nano-2025-04-14:synthetic-org::abc123", None, "openai-fine-tuned"),
    ("openai", "ft:gpt-4.1-nano-2025-04-14:synthetic-org::abc123", probe_record(model="ft:gpt-4.1-nano-2025-04-14:synthetic-org::abc123"), "openai-fine-tuned"),
])
def test_openais_profile_follows_its_recorded_probe(provider, model, record, expected):
    assert schema_profile(provider, model, record, length_schema_sha256=LENGTH_DIGEST) == expected
    configuration = {"models": {provider: model}, "capabilities": {provider: {"structured_text": True} | ({} if record is None else {"schema_acceptance": record})}}
    assert HTTPProvider(provider, configuration, api_key="synthetic-key").schema_profile() == expected


@settings(max_examples=300, deadline=None)
@given(record=st.fixed_dictionaries({}, optional={
    "model": st.sampled_from((PINNED, "another-model", "", None)),
    "keywords": st.one_of(st.lists(st.sampled_from(("minLength", "maxLength", "pattern", "")), max_size=3), st.text(max_size=5), st.none()),
    "schema_sha256": st.sampled_from((LENGTH_DIGEST, "0" * 64, None, 7))}))
def test_the_length_keywords_are_sent_only_on_an_exact_record(record):
    exact = (record.get("model") == PINNED and record.get("schema_sha256") == LENGTH_DIGEST and isinstance(record.get("keywords"), list)
             and sorted(record["keywords"]) == ["maxLength", "minLength"])
    assert schema_profile("openai", PINNED, record, length_schema_sha256=LENGTH_DIGEST) == ("openai-length-keywords" if exact else "openai")
    assert schema_profile("openai", PINNED, record, length_schema_sha256=None) == "openai"


def test_an_unsupported_provider_has_no_profile():
    with pytest.raises(ValueError):
        schema_profile("mistral", "any-model")


def operator_file(**capability) -> dict:
    from backend.tests.test_provider_configuration import synthetic_configuration
    configuration = synthetic_configuration()
    configuration["capabilities"]["openai"].update(capability)
    return configuration


def test_the_configuration_records_a_probe_only_for_the_pinned_openai_model():
    from round_robin.database.services import canonical_hash
    source = operator_file()
    plain = ProviderConfiguration.model_validate(source)
    # A file that records no probe keeps the canonical dump, and so the hash, it had before the field existed.
    assert all(set(capability) == {"structured_text", "context_window_tokens", "verified_at", "evidence_version"}
               for capability in plain.model_dump(mode="json")["capabilities"].values())
    assert canonical_hash(plain.model_dump(mode="json")) == canonical_hash(ProviderConfiguration.model_validate(json.loads(json.dumps(source))).model_dump(mode="json"))
    pinned = source["models"]["openai"]
    recorded = ProviderConfiguration.model_validate(operator_file(schema_acceptance=probe_record(model=pinned)))
    assert recorded.model_dump(mode="json")["capabilities"]["openai"]["schema_acceptance"]["schema_sha256"] == LENGTH_DIGEST
    refused = {"another model": operator_file(schema_acceptance=probe_record(model="another-model")),
               "one keyword": operator_file(schema_acceptance=probe_record(model=pinned, keywords=["minLength"])),
               "a keyword twice": operator_file(schema_acceptance=probe_record(model=pinned, keywords=["minLength", "minLength"])),
               "another keyword": operator_file(schema_acceptance=probe_record(model=pinned, keywords=["minLength", "pattern"])),
               "no digest": operator_file(schema_acceptance=probe_record(model=pinned, schema_sha256="not-a-digest"))}
    on_google = operator_file()
    on_google["capabilities"]["google"]["schema_acceptance"] = probe_record(model=on_google["models"]["google"])
    fine_tuned = operator_file(schema_acceptance=probe_record(model="ft:gpt-4.1-nano-2025-04-14:synthetic-org::abc123"))
    fine_tuned["models"]["openai"] = "ft:gpt-4.1-nano-2025-04-14:synthetic-org::abc123"
    refused.update({"google": on_google, "a fine-tuned model": fine_tuned})
    for name, configuration in refused.items():
        with pytest.raises(ValidationError):
            ProviderConfiguration.model_validate(configuration)
        assert name


# --- the adapters: what a flagged and a standard request send -----------------------------------------------------------

ANSWER = ProviderOutput(summary="Supplied facts remain conditional.", recommendation_option_id="option_a", reference_ids=["evidence_owned"], questions=[],
                        assumptions=[], constraints=[], audit_passed=None, critical_defects=[], dissent=[]).model_dump_json()
RESPONSES = {
    "openai": {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": ANSWER}]}], "usage": {"input_tokens": 10, "output_tokens": 10}},
    "anthropic": {"stop_reason": "end_turn", "content": [{"type": "text", "text": ANSWER}], "usage": {"input_tokens": 10, "output_tokens": 10}},
    "google": {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": ANSWER}]}}], "usageMetadata": {"promptTokenCount": 10, "totalTokenCount": 20}},
}


def configuration_for(provider: str, model: str = "current-flagship", **capability) -> dict:
    return {"mode": "live", "funded": True, "models": {provider: model}, "anthropic_api_version": "2023-06-01",
            "capabilities": {provider: {"structured_text": True, "context_window_tokens": 400000, **capability}},
            "pricing": {provider: {"version": "synthetic-prices", "input_usd_per_million": "2", "output_usd_per_million": "10",
                                   "billable_output_bound_tokens": 8192, "reasoning_exposure_bounded": True}}}


def request(real_model_v0: bool) -> ProviderRequest:
    return ProviderRequest("run_schema", "step_schema", "proposal", "proposal", sample_brief().model_dump(mode="json"), [], [], frozenset({"evidence_owned"}),
                           2048, 20, real_model_v0=real_model_v0)


def sent_by(provider: str, real_model_v0: bool, model: str = "current-flagship", **capability) -> dict:
    sent = []
    adapter = HTTPProvider(provider, configuration_for(provider, model, **capability), api_key="synthetic-key",
                           transport=httpx.MockTransport(lambda call: sent.append(json.loads(call.content)) or httpx.Response(200, json=RESPONSES[provider])))
    adapter.generate(request(real_model_v0))
    return sent_schema(provider, sent[0])


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_flagged_request_sends_its_vendor_profile_and_a_standard_one_the_standard_schema(provider):
    assert sent_by(provider, False) == _wire_output_schema(provider) == wire_schema(_output_schema(), provider)
    assert sent_by(provider, True) == flagged_wire_schemas()[provider]
    if provider == "openai":
        assert sent_by(provider, True, schema_acceptance=probe_record(model="current-flagship")) == flagged_wire_schemas()["openai-length-keywords"]
        assert sent_by(provider, True, "ft:gpt-4.1-nano-2025-04-14:synthetic-org::abc123") == flagged_wire_schemas()["openai-fine-tuned"]


def test_only_the_flagged_contract_binds_the_allowlist():
    standard, flagged = request_contract(False), request_contract(True)
    assert standard["wire_output_schemas"] == {provider: _wire_output_schema(provider) for provider in PROVIDERS}
    assert flagged["wire_output_schemas"] == flagged_wire_schemas() and "wire_schemas" not in json.dumps(standard)
    assert flagged["real_model_v0"]["wire_schemas"] == {"version": structured.ALLOWLIST_VERSION, "openai_fine_tuned_prefix": "ft:",
                                                        "openai_length_keywords": "probe_recorded_for_the_pinned_model_and_schema",
                                                        "schema_rejection": "provider_schema_rejected"}


# --- a vendor's refusal of the schema ---------------------------------------------------------------------------------------

def body_of(document) -> bytes:
    return json.dumps(document).encode()


SCHEMA_REFUSALS = {
    "openai": (OPENAI_MIN_LENGTH_REFUSED, OPENAI_MIN_LENGTH_REFUSED["error"]["message"]),
    "anthropic": (ANTHROPIC_TOO_COMPLEX, "Schema is too complex for compilation."),
    "google": (GEMINI_TOO_MANY_STATES, GEMINI_TOO_MANY_STATES["error"]["message"]),
}
OTHER_400S = {
    "openai": [{"error": {"message": "Invalid value for 'max_output_tokens'.", "type": "invalid_request_error", "param": "max_output_tokens", "code": "invalid_value"}},
               {"error": {"message": "Invalid schema for response_format.", "type": "invalid_request_error", "code": None}},
               {"error": {"message": "x", "code": {"invalid_json_schema": True}}}],
    "anthropic": [{"type": "error", "error": {"type": "invalid_request_error", "message": "prompt is too long: 900000 tokens > 200000 maximum"}},
                  {"type": "error", "error": {"type": "api_error", "message": "Schema is too complex for compilation."}}],
    "google": [{"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "Synthetic Gemini API error."}},
               {"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "Invalid JSON payload received. Unknown name \"responseJsonSchema\"."}},
               # A limit that is not the schema's: the request's own contents.
               {"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "Request contents exceed the maximum allowed nesting depth."}},
               {"error": {"code": 400, "status": "FAILED_PRECONDITION", "message": "The schema has too many states for serving."}}],
}


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_schema_refusal_is_told_apart_by_the_vendors_own_terms(provider):
    document, message = SCHEMA_REFUSALS[provider]
    assert schema_rejection(provider, 400, body_of(document)) == message
    for status in (401, 404, 409, 422, 429, 500):
        assert schema_rejection(provider, status, body_of(document)) is None
    for other in OTHER_400S[provider]:
        assert schema_rejection(provider, 400, body_of(other)) is None
    assert schema_rejection(provider, 400, None) is None and schema_rejection(provider, 400, b"not json") is None
    # Another vendor's refusal is not this vendor's.
    for elsewhere, (foreign, _) in SCHEMA_REFUSALS.items():
        if elsewhere != provider:
            assert schema_rejection(provider, 400, body_of(foreign)) is None, elsewhere
    assert schema_rejection(None, 400, body_of(document)) is None
    assert schema_rejection("google", 400, body_of({"error": {"status": "INVALID_ARGUMENT", "message": "A schema in GenerationConfig in the request "
                                                              "exceeds the maximum allowed nesting depth."}})) is not None


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("flagged", [True, False])
def test_a_flagged_run_records_the_refusal_and_a_standard_run_keeps_its_class(provider, flagged):
    document, message = SCHEMA_REFUSALS[provider]
    adapter = HTTPProvider(provider, configuration_for(provider), api_key="synthetic-key", transport=httpx.MockTransport(lambda call: httpx.Response(400, json=document)))
    with pytest.raises(ProviderFailure) as raised:
        adapter.generate(request(flagged))
    failure = raised.value
    assert failure.retryable is False and failure.retry_after is None
    assert (failure.code, failure.vendor_message) == (("provider_schema_rejected", message) if flagged else ("provider_rejected_request", None))
    # The billing of the response is decided as before: only Google's own error body is not billed (docs/adr/0011).
    assert failure.not_billed is (provider == "google")
    assert classify(provider, 400, {}, body_of(document), now=0).code == "provider_rejected_request"


def test_the_vendors_message_is_kept_as_one_short_printable_line():
    # Control characters, a line separator and an unpaired surrogate become spaces, runs of spaces collapse, and only the
    # first MAX_VENDOR_MESSAGE_CHARS characters are kept.
    noisy = "Schema is too complex for compilation.\x00\t \ud800\n  " + "x" * 5000
    kept = schema_rejection("anthropic", 400, json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": noisy}}).encode())
    assert kept.startswith("Schema is too complex for compilation. xxx") and len(kept) == MAX_VENDOR_MESSAGE_CHARS and kept.isprintable()
    assert schema_rejection("openai", 400, body_of({"error": {"code": "invalid_json_schema"}})) == ""


@pytest.mark.parametrize("provider", PROVIDERS)
def test_reading_a_refusal_stays_prompt_at_the_largest_body_read(provider):
    # The body is classified after it arrived, where the call's deadline no longer applies (docs/adr/0019): the work stays
    # bounded by MAX_ERROR_BYTES whatever the message holds.
    filler = "schema too many states " * (MAX_ERROR_BYTES // 23)
    document = {"error": {"code": "invalid_json_schema", "type": "invalid_request_error", "status": "INVALID_ARGUMENT", "message": filler}}
    body = body_of(document)[:MAX_ERROR_BYTES - 3] + b'"}}'
    started = time.process_time()
    for _ in range(20):
        schema_rejection(provider, 400, body)
    assert time.process_time() - started < 1.0


# --- recovery: a refused schema moves a moderator, never a proposal ------------------------------------------------------

@pytest.mark.parametrize("stage", ["intake", "synthesis", "audit"])
def test_a_refused_schema_moves_a_moderator_to_its_fallback(monkeypatch, stage):
    monkeypatch.setattr(policies, "remaining_active", lambda run: 1000)
    run = SimpleNamespace(configuration={"limits": {"max_calls_per_step": 2}, "fallbacks": {name: ["google", "openai", "anthropic"] for name in ("intake", "synthesis", "audit")}})
    step = SimpleNamespace(calls=1, infrastructure_claims=1, stage=stage, provider="google")
    recovery = policies.plan_recovery(run, step, ProviderFailure("provider_schema_rejected", vendor_message="too many states"), synthesizer="openai")
    assert (recovery.retry, recovery.delay_seconds, recovery.fallback_provider) == (True, 0, "anthropic" if stage == "audit" else "openai")


def test_a_refused_proposal_is_not_sent_again():
    run = SimpleNamespace(configuration={"limits": {"max_calls_per_step": 2}, "fallbacks": {}})
    step = SimpleNamespace(calls=1, infrastructure_claims=1, stage="proposal", provider="google")
    assert policies.plan_recovery(run, step, ProviderFailure("provider_schema_rejected")).retry is False


# --- whole meetings: the flag decides, and a standard run is unchanged ---------------------------------------------------

def meeting(tmp_path, monkeypatch, flagged: bool, refuse) -> MeetingResult:
    """A live meeting through the real adapters, frozen with or without the flag, in which Google audits first."""
    factory = make_factory(tmp_path / ("flagged" if flagged else "standard"))
    return schema_meeting(factory, monkeypatch, "flagged" if flagged else "standard", refuse, flagged=flagged,
                          fallbacks={"intake": ["openai", "anthropic", "google"], "synthesis": ["openai", "anthropic", "google"],
                                     "audit": ["google", "anthropic", "openai"]})


@pytest.mark.parametrize("flagged", [True, False])
def test_a_gemini_refusal_moves_the_audit_only_in_a_flagged_run(tmp_path, monkeypatch, flagged):
    result = meeting(tmp_path, monkeypatch, flagged, lambda provider, body: httpx.Response(400, json=GEMINI_TOO_MANY_STATES) if provider == "google" else None)
    run = result.run
    with result.factory() as session:
        responses = [row.response_json for row in session.scalars(select(Attempt).where(Attempt.run_id == result.run_id, Attempt.provider == "google"))]
    audits = [(step.provider, step.status, step.error_code) for step in result.steps if step.stage == "audit"]
    if flagged:
        assert {response["error_code"] for response in responses} == {"provider_schema_rejected"}
        assert {response["vendor_message"] for response in responses} == {GEMINI_TOO_MANY_STATES["error"]["message"]}
        assert audits == [("anthropic", "succeeded", None)] and run.stop_reason != "independent_audit_incomplete_or_negative"
    else:
        # A standard run is the product as it was: the same refusal is a final provider_rejected_request, and the audit is lost.
        assert {response["error_code"] for response in responses} == {"provider_rejected_request"}
        assert not any("vendor_message" in response for response in responses)
        assert audits == [("google", "failed", "provider_rejected_request")] and run.stop_reason == "independent_audit_incomplete_or_negative"


def test_a_standard_run_still_sends_the_standard_schemas(tmp_path, monkeypatch):
    seen = {}

    def record(provider, body):
        seen.setdefault(provider, sent_schema(provider, body))
        return None

    result = meeting(tmp_path, monkeypatch, False, record)
    assert result.run.status in {"completed", "completed_with_limitations"}
    assert seen == {provider: _wire_output_schema(provider) for provider in PROVIDERS}


def test_the_configured_providers_carry_a_probe_through_preflight(tmp_path):
    from dataclasses import replace

    from round_robin.api.preflight import run_configuration
    from round_robin.configuration import Settings
    configuration = operator_file()
    configuration["capabilities"]["openai"]["schema_acceptance"] = probe_record(model=configuration["models"]["openai"])
    configuration["expires_at"] = (utcnow() + timedelta(hours=1)).isoformat()
    path = tmp_path / "synthetic-provider-config.json"
    path.write_text(json.dumps(configuration))
    frozen = run_configuration(replace(Settings(), provider_config_file=path, paid_access_enabled=True, real_model_v0=True), "live")
    adapter = HTTPProvider("openai", frozen, api_key="synthetic-key")
    assert adapter.schema_profile() == "openai-length-keywords"
