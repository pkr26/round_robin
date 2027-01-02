"""Diagnostics of a seat's or clerk's answer (IMPROVEMENT_PLAN 4.4, "Conversational repair"): what salvage did to the
answer, or what the clerk's contract (deliberation/minutes.py) refused in it, where and why, and the text of a repair turn.

A Diagnostic names the rule it records (``RULES``), a JSON path in the answer (``$`` is the whole answer,
``$.cells[2].option`` a field of the third cell; deliberation/salvage.py writes a key of more than its KEY_CHARACTERS
characters cut), the offending value where it has one (``excerpt``), the values allowed there where it has them (the
handles a packet holds, a contract's field names or a field's choices) and what salvage did. Its texts hold no line
break, so each diagnostic is one line of the repair turn. ``repair_text`` writes a repair turn of at most MAX_REPAIR
characters: a first line, the diagnostics' lines in order as far as they fit, a line that counts those left out when any
are, and a last line with the answer's estimated size against its visible target. ``estimated_tokens`` is an estimate
of a text's tokens, its UTF-8 bytes divided by ``BYTES_PER_TOKEN`` and rounded up, not a vendor's count.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from itertools import islice
import json
import re

from round_robin.deliberation.schemas import ContractError
from round_robin.domain.frame import storable

__all__ = ["BYTES_PER_TOKEN", "MAX_REPAIR", "MAX_SIZE", "MAX_VALUE", "RULES", "Diagnostic", "estimated_tokens", "excerpt", "quoted", "repair_text", "safe"]

MAX_VALUE, MAX_PATH, MAX_DETAIL, MAX_ALLOWED = 200, 400, 200, 400
#: The largest size, in tokens, that repair_text writes.
MAX_SIZE = 10**9
#: The most characters a repair turn holds.
MAX_REPAIR = 16_000
#: The estimate's prior: UTF-8 bytes per token (IMPROVEMENT_PLAN 4.2 measures each model's own ratio).
BYTES_PER_TOKEN = 4
#: Each rule a diagnostic records, with the sentence repair_text writes for it.
RULES = {
    "not_json": "the answer is not valid JSON",
    "too_deep": "the answer nests deeper than salvage reads",
    "not_object": "the answer is not a JSON object",
    "too_long": "the answer is longer than salvage reads",
    "duplicate_key": "the object repeats this key",
    "stray_field": "the contract has no such field",
    "missing": "the field is missing",
    "wrong_type": "the value has the wrong type",
    "not_allowed": "the value is not one this field allows",
    "normalized": "the value differs from one this field takes only in letter case or in whitespace around it",
    "not_a_handle": "the value is not a handle of the kind this field takes",
    "unknown_handle": "the packet holds no such handle",
    "duplicate": "the entry repeats an earlier one",
    "over_limit": "the contract keeps no more entries here",
    "trimmed": "the text is longer than the field keeps",
    "blank": "the text is blank",
    "unstorable": "the text holds a NUL character or a surrogate code point",
    "out_of_set": "the ranking entry is not a handle",
    "not_assessed": "the answer gives no cell for an option and criterion",
    "ranking_completed": "the ranking leaves out some alternatives",
    "lean_renormalized": "the lean does not sum to exactly 1",
    "lean_flagged": "the lean is left out",
    "no_position": "the ranking holds none of the decision's options or DEFER",
    "no_headline": "the minutes have no valid headline",
    "wrong_status": "the status is not the one the decision computed",
    "wrong_options": "the options are not those the decision names",
    "not_a_copy": "the text is not a copy of one of the packet's sentences for this field",
}
PATH = re.compile(r"\$(?:\.[A-Za-z_][A-Za-z0-9_]*|\[[0-9]+\]|\[\"[^\"\\]*(?:\\.[^\"\\]*)*\"\])*")
#: Each NUL character and surrogate code point, which ``safe`` writes as U+FFFD.
UNSTORABLE = re.compile("[\x00\ud800-\udfff]")
#: Each character str.splitlines() breaks a line at, and each as its JSON escape.
LINE_BREAKS = "\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"
LINE_BREAK = re.compile(f"[{LINE_BREAKS}]")
ESCAPES = str.maketrans({character: f"\\u{ord(character):04x}" for character in LINE_BREAKS})


def safe(text: str) -> str:
    """``text`` with each NUL character and surrogate code point written as U+FFFD. ContractError when ``text`` is not
    exactly a str."""
    if type(text) is not str:
        raise ContractError("safe() takes text")
    return UNSTORABLE.sub("\ufffd", text)


def quoted(text: str) -> str:
    """``text`` as a JSON string on one line: NUL characters and surrogate code points written as U+FFFD (``safe``), the
    other characters as json.dumps writes them with ensure_ascii=False, and line breaks as their JSON escapes.
    ContractError when ``text`` is not exactly a str."""
    return json.dumps(safe(text), ensure_ascii=False).translate(ESCAPES)


def _text(value: object, name: str, limit: int) -> None:
    if not storable(value) or len(value) > limit or LINE_BREAK.search(value):
        raise ContractError(f"A diagnostic's {name} is text of at most {limit} characters with no NUL character, surrogate code point or line break")


@dataclass(frozen=True)
class Diagnostic:
    """One thing salvage found and did (see the module's docstring). ContractError when a field breaks these rules: the
    rule is a key of RULES; the path a JSON path (PATH) of at most 400 characters; the value and detail text of at most
    200; the allowed values a tuple of at most 400 texts of at most 200 characters each; every text exactly a str with no
    NUL character, surrogate code point or line break (LINE_BREAK)."""

    rule: str
    path: str
    value: str = ""
    allowed: tuple[str, ...] = ()
    detail: str = ""

    def __post_init__(self) -> None:
        if type(self.rule) is not str or self.rule not in RULES:
            raise ContractError(f"A diagnostic's rule is one of {', '.join(RULES)}")
        _text(self.path, "path", MAX_PATH)
        if PATH.fullmatch(self.path) is None:
            raise ContractError("A diagnostic's path is a JSON path that starts with $")
        _text(self.value, "value", MAX_VALUE)
        _text(self.detail, "detail", MAX_DETAIL)
        if type(self.allowed) is not tuple or len(self.allowed) > MAX_ALLOWED:
            raise ContractError(f"A diagnostic's allowed values are a tuple of at most {MAX_ALLOWED} texts")
        for item in self.allowed:
            _text(item, "allowed value", MAX_VALUE)

    def line(self) -> str:
        """The diagnostic as one line of a repair turn: its path, its value after "=", its rule's sentence, its detail and
        its allowed values."""
        parts = [f"- {self.path}" + (f" = {self.value}" if self.value else "") + f": {RULES[self.rule]}."]
        if self.detail:
            parts.append(f"{self.detail[0].upper()}{self.detail[1:]}.")
        if self.allowed:
            parts.append(f"Allowed: {', '.join(self.allowed)}.")
        return " ".join(parts)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "\u2026"


def _integer(value: int) -> str:
    """A whole number's digits, or "<int>" for one too long for Python to write (sys.get_int_max_str_digits)."""
    try:
        return str(value)[:MAX_VALUE]
    except ValueError:
        return "<int>"


def _parts(value: object, depth: int, budget: list[int]) -> str:
    """The JSON of a parsed JSON value, stopping once ``budget[0]`` characters are written or below depth 8."""
    if budget[0] <= 0 or depth > 8:
        return "\u2026"
    if isinstance(value, str):
        text = quoted(str(value[:MAX_VALUE]))
    elif value is None or isinstance(value, (bool, float)):
        text = repr(value) if isinstance(value, float) else json.dumps(value)
    elif isinstance(value, int):
        text = _integer(value)
    elif isinstance(value, Decimal):
        text = str(value)[:MAX_VALUE]
    elif isinstance(value, list):
        text = "[" + ",".join(_parts(item, depth + 1, budget) for item in value[:MAX_VALUE]) + "]"
    elif isinstance(value, dict):
        text = "{" + ",".join(f"{_parts(key, depth + 1, budget)}:{_parts(item, depth + 1, budget)}" for key, item in islice(value.items(), MAX_VALUE)) + "}"
    else:
        text = f"<{type(value).__name__}>"
    budget[0] -= len(text)
    return text


def excerpt(value: object) -> str:
    """The value as text of at most MAX_VALUE characters, with "\u2026" where it is cut: a str as a JSON string
    (``quoted``); a list or a dict as JSON of its first entries, with "\u2026" for what is nested more than 8 levels deep; a
    bool or None as JSON writes it; a number as Python writes it, and a whole number too long for Python to write as
    "<int>"; and any other value as its type's name in angle brackets. NUL characters and surrogate code points are
    written as U+FFFD, and line breaks as their JSON escapes."""
    return _clip(safe(_parts(value, 0, [MAX_VALUE])).translate(ESCAPES), MAX_VALUE)


def estimated_tokens(text: str) -> int:
    """The estimated tokens of ``text``: its UTF-8 bytes (a surrogate code point counted as 3) divided by BYTES_PER_TOKEN,
    rounded up. ContractError when ``text`` is not exactly a str."""
    if type(text) is not str:
        raise ContractError("estimated_tokens() takes text")
    return -(-len(text.encode("utf-8", "surrogatepass")) // BYTES_PER_TOKEN)


def _more(count: int) -> str:
    """The line of a repair turn that counts the diagnostics it leaves out."""
    return "- 1 more point is not listed; check it the same way." if count == 1 else f"- {count:,} more points are not listed; check them the same way."


def repair_text(diagnostics: tuple[Diagnostic, ...], tokens: int, target: int) -> str:
    """The repair turn, of at most MAX_REPAIR characters: a first line; the diagnostics' lines in order, up to the first
    that would not fit with room kept for a count line; when any are left out, a line that counts them; and a last line
    with the answer's estimated ``tokens`` against its visible ``target``, which is a target, not a limit. ContractError
    when ``diagnostics`` is not a tuple of Diagnostic or a size is not a whole number from 0 to MAX_SIZE."""
    if type(diagnostics) is not tuple or not all(isinstance(item, Diagnostic) for item in diagnostics):
        raise ContractError("repair_text() takes a tuple of Diagnostic")
    if any(type(value) is not int or not 0 <= value <= MAX_SIZE for value in (tokens, target)):
        raise ContractError(f"repair_text() takes sizes as whole numbers from 0 to {MAX_SIZE:,}")
    first = "These points of your answer need fixing. Answer again with the whole JSON object:"
    size = f"Size: about {tokens:,} tokens against a visible target of about {target:,} tokens, which is a target, not a limit."
    # Each listed line takes its own length and a newline; the count line, the longest one for these diagnostics, and the
    # size line each take theirs and a newline too.
    room = MAX_REPAIR - len(first) - len(_more(len(diagnostics))) - 1 - len(size) - 1
    lines = [first]
    for index, item in enumerate(diagnostics):
        line = item.line()
        if len(line) + 1 > room:
            lines.append(_more(len(diagnostics) - index))
            break
        lines.append(line)
        room -= len(line) + 1
    lines.append(size)
    return "\n".join(lines)
