"""The Council's decision record (IMPROVEMENT_PLAN 2.12 and 3.3 ``decisions``; docs/adr/0030): one immutable document with
its own hash.

A DecisionRecord is its canonical JSON text: an object with exactly the keys of ``KEYS``, its keys sorted, no spaces
between its tokens and its text unescaped. ``record_sha256`` is the SHA-256 of that text's UTF-8 bytes, so it covers:

- ``record_schema`` (``RECORD_SCHEMA``), and ``spec``, ``valuation_date`` and ``valuation_timezone``: the pin of the
  protocol spec the meeting ran under, and the day and timezone its decision was valued on;
- ``decision``: every field of deliberation/decide.py's Decision, as JSON;
- ``board_sha256`` and ``computed_from_step_ids``: the Board and the steps it was computed from;
- ``sections``, which decision/build.py builds, and ``degraded``, the names of those it could not build.

Whoever holds those nine values can write the text again (``DecisionRecord.of``) and so recompute the hash.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import json

from round_robin.domain.frame import storable

__all__ = ["KEYS", "RECORD_SCHEMA", "DecisionRecord", "InvalidRecord"]

RECORD_SCHEMA = "decision-record-v1"
#: The keys of a record, each with the type its value has in JSON.
KEYS = {"board_sha256": str, "computed_from_step_ids": list, "decision": dict, "degraded": list, "record_schema": str, "sections": dict, "spec": dict,
        "valuation_date": str, "valuation_timezone": str}


class InvalidRecord(ValueError):
    """Text that is not a decision record, or values that give none."""


def _canonical(body: object) -> str:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


@dataclass(frozen=True)
class DecisionRecord:
    """A decision record, built from its ``document`` alone. InvalidRecord unless that is exactly a str, with no NUL character
    or surrogate code point, holding the canonical JSON of an object with exactly the keys of KEYS, each value of its key's
    type, and RECORD_SCHEMA as its schema."""

    document: str

    def __post_init__(self) -> None:
        if not storable(self.document):
            raise InvalidRecord("A decision record is text with no NUL character or surrogate code point")
        try:
            body = json.loads(self.document)
            canonical = type(body) is dict and _canonical(body) == self.document
        except (ValueError, TypeError, RecursionError):
            raise InvalidRecord("A decision record is JSON") from None
        if not canonical:
            raise InvalidRecord("A decision record is the canonical JSON of an object: keys sorted, no spaces")
        if set(body) != set(KEYS) or not all(type(body[key]) is kind for key, kind in KEYS.items()) or body["record_schema"] != RECORD_SCHEMA:
            raise InvalidRecord(f"A decision record of schema {RECORD_SCHEMA} holds exactly {', '.join(KEYS)}")

    @classmethod
    def of(cls, body: Mapping[str, object]) -> DecisionRecord:
        """The record that holds the values of ``body`` for KEYS; its other keys are left out. InvalidRecord when they give no
        record."""
        try:
            document = _canonical({key: body[key] for key in KEYS})
        except (KeyError, ValueError, TypeError, RecursionError):
            raise InvalidRecord("A decision record needs a JSON value for each of its keys") from None
        return cls(document)

    @property
    def record_sha256(self) -> str:
        return hashlib.sha256(self.document.encode("utf-8")).hexdigest()

    def body(self) -> dict:
        """The record's values by key, read from its text at each call, so that a caller's change reaches no other."""
        return json.loads(self.document)
