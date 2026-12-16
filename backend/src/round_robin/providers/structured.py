"""Provider wire schemas retain the full contract in local validation.

Two transformations live here. Under both, ProviderOutput (providers/base.py) still validates every answer against the
original local schema, so a keyword that is not sent is still enforced once the answer arrives:

- ``wire_schema`` is the standard transformation, unchanged. It moves the keywords Claude's Messages API rejects into
  field descriptions and sends every other vendor the full local schema. Runs frozen without ROUND_ROBIN_REAL_MODEL_V0
  use it, and so does the image critic (providers/images.py), which decision D2 quarantines.
- ``allowlisted_schema`` is the per-vendor keyword allowlist that a run frozen with ROUND_ROBIN_REAL_MODEL_V0 sends
  (gap-vendor-schema-1 and gap-vendor-schema-2; docs/adr/0021). Each vendor profile keeps only the keywords its own
  documentation settles. Any other constraint moves into the field's description, where the model still reads it, any
  other annotation is dropped, and a keyword this module does not classify is refused rather than sent unexamined.
"""
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import re


def wire_schema(schema: dict, provider: str) -> dict:
    schema = deepcopy(schema)
    unsupported = {"minLength", "maxLength", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "maxItems", "uniqueItems", "contains", "minContains", "maxContains"}

    def transform(value):
        if isinstance(value, dict):
            value.pop("default", None)
            if value.get("type") == "object":
                value["required"] = list(value.get("properties", {}))
                value["additionalProperties"] = False
            if provider == "anthropic":
                removed = {key: value.pop(key) for key in list(value) if key in unsupported or key == "minItems" and value[key] not in {0, 1}}
                if removed:
                    constraints = ", ".join(f"{key}={bound}" for key, bound in sorted(removed.items()))
                    value["description"] = (value.get("description", "") + f" Application validation requires {constraints}.").strip()
            for child in value.values():
                transform(child)
        elif isinstance(value, list):
            for child in value:
                transform(child)

    transform(schema)
    return schema


#: The allowlist's version, bound into the request contract of a run frozen with ROUND_ROBIN_REAL_MODEL_V0.
ALLOWLIST_VERSION = "vendor-keyword-allowlist-v1"
#: Kept for every profile: the structure each vendor documents (the basic types, properties, items, anyOf, enum, $defs and
#: $ref), the closed-object rule each requires (every property required, additionalProperties false) and the description,
#: which carries the constraints a profile does not keep.
STRUCTURE = frozenset({"type", "properties", "required", "additionalProperties", "items", "anyOf", "enum", "$ref", "$defs", "description"})
#: Keywords that constrain a value. One that a profile does not keep moves into the node's description, and ProviderOutput
#: still enforces it locally.
CONSTRAINTS = frozenset({"minLength", "maxLength", "pattern", "format", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
                         "minItems", "maxItems", "uniqueItems", "contains", "minContains", "maxContains", "minProperties", "maxProperties", "const"})
#: Keywords that only annotate. One that a profile does not keep is dropped; ``default`` always is, as in the standard
#: transformation, because every property is required.
ANNOTATIONS = frozenset({"title", "default", "examples", "$comment", "deprecated", "readOnly", "writeOnly"})
#: Regular-expression features Anthropic lists as unsupported (backreferences, lookahead and lookbehind, word boundaries) and
#: the {n,m} quantifiers, which it supports only in "simple" cases it does not define: a pattern using any of them is not
#: kept for the Anthropic profile.
UNSETTLED_PATTERN_FEATURES = re.compile(r"\\[1-9bB]|\(\?<?[=!]|\{")
#: OpenAI fine-tuned model ids start with "ft:" (developers.openai.com/api/docs/guides/supervised-fine-tuning, read
#: 2026-12-16: "Copy your model's ID, which starts with `ft:`").
FINE_TUNED_PREFIX = "ft:"


@dataclass(frozen=True)
class SchemaProfile:
    """What one vendor profile keeps beyond STRUCTURE: its ``keywords``, the ``format`` values among them, the largest
    ``minItems`` it keeps (None keeps any), and whether a ``pattern`` must avoid UNSETTLED_PATTERN_FEATURES."""

    keywords: frozenset
    formats: frozenset = frozenset()
    min_items_at_most: int | None = None
    simple_patterns: bool = False


#: The profiles, each checked keyword by keyword against its vendor's own documentation, read 2026-12-16 (docs/adr/0021
#: quotes the pages):
#:
#: - ``anthropic``: platform.claude.com/docs/en/build-with-claude/structured-outputs, "JSON Schema limitations" (the
#:   claude-api skill's structured-outputs notes agree). Supported: every basic type, enum and const, anyOf, $ref and
#:   $defs, required and additionalProperties false, the string formats date-time, time, date, duration, email, hostname,
#:   uri, ipv4, ipv6 and uuid, minItems of 0 or 1, patterns without the features above, and title and description as
#:   annotations ("annotations such as title and description are fine" beside anyOf). Refused with a 400: minLength,
#:   maxLength, every numerical constraint and every array constraint beyond minItems of 0 or 1. On ProviderOutput's
#:   schema this profile gives the standard transformation's schema byte for byte.
#: - ``openai``: developers.openai.com/api/docs/guides/structured-outputs, "Supported schemas". Supported: the types
#:   string, number, boolean, integer, object, array, enum and anyOf, definitions ($defs and $ref), every field required
#:   and additionalProperties false, and the properties pattern and the formats date-time, time, date, duration, email,
#:   hostname, ipv4, ipv6 and uuid for strings, multipleOf, maximum, exclusiveMaximum, minimum and exclusiveMinimum for
#:   numbers, and minItems and maxItems for arrays. The page also lists minLength and maxLength for strings since a
#:   revision after 2026-11-29 (the audit's copy of that day lists only pattern and format, a request was refused with
#:   "'minLength' is not permitted" in December 2025, and the strict validator has changed without notice), so this
#:   profile moves them into descriptions; title is not on the page, so it is dropped.
#: - ``openai-length-keywords``: ``openai`` with minLength and maxLength, sent only for a model whose acceptance of both,
#:   on exactly this schema, a conformance probe has recorded in the operator configuration
#:   (capabilities.openai.schema_acceptance; schema_profile below).
#: - ``openai-fine-tuned``: the same page, "Some type-specific keywords are not yet supported": "For fine-tuned models, we
#:   additionally do not support" minLength, maxLength, pattern and format for strings, minimum, maximum and multipleOf
#:   for numbers, patternProperties for objects and minItems and maxItems for arrays, and the page does not settle
#:   exclusiveMinimum or exclusiveMaximum for them, so only the structure is kept.
#: - ``google``: aistudio.google.com/docs/structured-output (the generateContent guide, whose examples set
#:   response_json_schema, responseJsonSchema in REST, to Pydantic model schemas with $defs and $ref). Supported: the
#:   types (null included), title, description, properties, required, additionalProperties, enum, format (date-time, date,
#:   time), minimum, maximum, items, prefixItems, minItems, maxItems and anyOf without a sibling type. Its schema is
#:   compiled into a state machine with "limits on total states, branching paths, and nesting depth", a schema over them
#:   is refused with 400 INVALID_ARGUMENT, and "Array bounds such as minItems and maxItems duplicate the item schema for
#:   each counted position, and numeric bounds (minimum and maximum) also increase the state space", so this profile keeps
#:   minItems only up to 1 (at most one counted position) and moves maxItems and every numeric bound into descriptions,
#:   which the guide recommends. minLength, maxLength and pattern are not on the page, so they move too.
ANTHROPIC_FORMATS = frozenset({"date-time", "time", "date", "duration", "email", "hostname", "uri", "ipv4", "ipv6", "uuid"})
OPENAI_FORMATS = frozenset({"date-time", "time", "date", "duration", "email", "hostname", "ipv4", "ipv6", "uuid"})
GEMINI_FORMATS = frozenset({"date-time", "date", "time"})
OPENAI_KEYWORDS = frozenset({"pattern", "format", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "minItems", "maxItems"})
LENGTH_KEYWORDS = frozenset({"minLength", "maxLength"})
PROFILES = {
    "anthropic": SchemaProfile(frozenset({"title", "pattern", "format", "const", "minItems"}), ANTHROPIC_FORMATS, 1, simple_patterns=True),
    "openai": SchemaProfile(OPENAI_KEYWORDS, OPENAI_FORMATS),
    "openai-length-keywords": SchemaProfile(OPENAI_KEYWORDS | LENGTH_KEYWORDS, OPENAI_FORMATS),
    "openai-fine-tuned": SchemaProfile(frozenset()),
    "google": SchemaProfile(frozenset({"title", "format", "minItems"}), GEMINI_FORMATS, 1),
}


def allowlisted_schema(schema: dict, profile: str) -> dict:
    """The output schema a run frozen with ROUND_ROBIN_REAL_MODEL_V0 sends to a vendor profile (PROFILES).

    Every object requires all its properties and allows no others. A keyword the profile keeps is sent as it is; any other
    constraint moves into its node's description, in the standard transformation's words ("Application validation
    requires maxItems=40."), and any other annotation is dropped. A keyword outside STRUCTURE, CONSTRAINTS and ANNOTATIONS
    raises ValueError, as does a constraint that would have to be described beside a $ref, so nothing unexamined is sent.
    """
    rules = PROFILES[profile]
    kept = STRUCTURE | rules.keywords

    def keeps(key, value) -> bool:
        if key not in kept:
            return False
        if key == "format":
            return value in rules.formats
        if key == "minItems":
            return rules.min_items_at_most is None or type(value) is int and 0 <= value <= rules.min_items_at_most
        if key == "pattern" and rules.simple_patterns:
            return isinstance(value, str) and not UNSETTLED_PATTERN_FEATURES.search(value)
        return True

    def visit(node):
        if not isinstance(node, dict):
            raise ValueError("Every schema node must be an object")
        unknown = set(node) - STRUCTURE - CONSTRAINTS - ANNOTATIONS
        if unknown:
            raise ValueError(f"Schema keywords {sorted(unknown)} are not classified for the vendor keyword allowlist")
        node.pop("default", None)
        if node.get("type") == "object":
            node["required"] = list(node.get("properties", {}))
            node["additionalProperties"] = False
        moved = {key: node.pop(key) for key in list(node) if key in CONSTRAINTS and not keeps(key, node[key])}
        for key in [key for key in node if key in ANNOTATIONS and not keeps(key, node[key])]:
            node.pop(key)
        if moved:
            if "$ref" in node:
                raise ValueError("A constraint cannot be described beside a $ref")
            constraints = ", ".join(f"{key}={bound}" for key, bound in sorted(moved.items()))
            node["description"] = (node.get("description", "") + f" Application validation requires {constraints}.").strip()
        for children in (node.get("properties", {}), node.get("$defs", {})):
            for child in children.values():
                visit(child)
        for child in node.get("anyOf", []):
            visit(child)
        for key in ("items", "additionalProperties"):
            if isinstance(node.get(key), dict):
                visit(node[key])

    result = deepcopy(schema)
    visit(result)
    return result


def schema_digest(schema: dict) -> str:
    """The SHA-256 of a schema's canonical JSON (sorted keys, no spaces): what a recorded conformance probe names for the
    exact schema it sent (capabilities.openai.schema_acceptance.schema_sha256)."""
    return hashlib.sha256(json.dumps(schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def schema_profile(provider: str, model: str, schema_acceptance=None, *, length_schema_sha256: str | None = None) -> str:
    """The profile (PROFILES) of a vendor's requests in a run frozen with ROUND_ROBIN_REAL_MODEL_V0.

    Anthropic and Gemini have one each. An OpenAI fine-tuned model (an id starting with "ft:") always gets
    ``openai-fine-tuned``. Any other OpenAI model gets ``openai-length-keywords`` only when ``schema_acceptance``, the
    operator configuration's record of a conformance probe, names this exact model, both length keywords and the digest
    of the schema they would be sent in (``length_schema_sha256``); otherwise ``openai``. A missing or malformed record
    gives ``openai``, never the keywords.
    """
    if provider in {"anthropic", "google"}:
        return provider
    if provider != "openai":
        raise ValueError("Unsupported provider")
    if model.startswith(FINE_TUNED_PREFIX):
        return "openai-fine-tuned"
    record = schema_acceptance if isinstance(schema_acceptance, dict) else {}
    keywords = record.get("keywords")
    recorded = (record.get("model") == model and isinstance(keywords, list) and all(isinstance(keyword, str) for keyword in keywords)
                and set(keywords) == LENGTH_KEYWORDS and len(keywords) == len(LENGTH_KEYWORDS)
                and isinstance(length_schema_sha256, str) and record.get("schema_sha256") == length_schema_sha256)
    return "openai-length-keywords" if recorded else "openai"
