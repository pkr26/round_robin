"""Generated domains of values, and oracles written from the documented rules of database/columns.py,
database/council_models.py and deliberation/spec.py, for backend/tests/council/test_council_behaviours.py ``RULES``. Not a
test module: the tests import it, and it imports only the standard library and simulator_support.py's shared hostile
table, nothing of round_robin.database or round_robin.deliberation.spec, so none of its oracles calls the code it judges.

Alphabets:

- ``CHARACTERS``: every ASCII character, then ``NON_ASCII``: letters with a diacritic, letters whose other case is or
  holds an ASCII letter (the Kelvin sign, the long s, the dotless i and the dotted capital I), two fullwidth letters and
  a fullwidth digit, two digits that are not ASCII, a space, two line breaks and two invisible characters that are not
  ASCII, the last code point of the Basic Multilingual Plane, a lone surrogate and the last code point.
- ``NEIGHBOURS``: both ends of the lower-case letters, the capital letters and the digits, the ASCII characters just
  outside those ends, the hyphen, the underscore, a point, a space, a tab, a newline, NUL, a letter with a diacritic and
  the Kelvin sign.

Generators, each giving (label, value) pairs:

- ``near(seeds, alphabet)``: each text at an edit distance of one from a seed over the alphabet (one character
  replaced, inserted or deleted, or one letter in its other case), and each seed upper-, lower- and title-cased, but
  not the seeds themselves;
- ``code_points(points)``: each code point as a one-character text; ``BMP_AND_PLANE_ENDS`` holds every code point of
  the Basic Multilingual Plane and the first and last of each other plane;
- ``in_type(value)``: the values next to a value in type (see its docstring), and ``kinds(*seeds)``: the shared
  hostile values, then each seed and the values next to it in type;
- ``json_kinds(seed)``: a value of each kind of JSON, and the seed in a list, in an object, and as its length, its
  number or its text where it has one; ``nested(values)``: each value as an item of a list, as a value of an object and,
  where it can be one, as a key;
- ``number_texts()``: texts of numbers in fourteen forms, and other texts (see its docstring); ``instant_texts()``: texts
  of instants in 34 forms that datetime.fromisoformat reads or nearly reads, and the texts at an edit distance of one from
  ``ISO`` (see its docstring);
  ``offsets()``: every whole-minute offset from UTC from -23:59 to +23:59, and offsets with seconds and microseconds.

Oracles, each written from the sentence its docstring quotes and none raising: ``spec_id_holds``, ``word_holds``,
``storable``, ``json_holds``, ``lean_holds`` and ``instant_holds``.

The domains' limits: each generator gives the values its line above states and no others; text, for instance, is
tried only at an edit distance of one from a rule's seeds.
"""

from __future__ import annotations

from collections import OrderedDict
import dataclasses
from datetime import datetime, timedelta
from decimal import Decimal
import json
from types import MappingProxyType, SimpleNamespace

from backend.tests.council.simulator_support import hostile_values

ASCII = tuple(chr(point) for point in range(128))
NON_ASCII = ("é", "ä", "K", "ſ", "ı", "İ", "Ａ", "ａ", "０", "٣", "¹", " ", "\u0085", " ",
             "​", "﻿", "￿", "\ud800", "\U0010ffff")
CHARACTERS = ASCII + NON_ASCII
NEIGHBOURS = ("a", "z", "A", "Z", "0", "9", "-", "_", " ", ".", "/", ":", "@", "[", "`", "{", "\t", "\n", "\x00", "é", "K")
BMP_AND_PLANE_ENDS = (*range(0x10000), *(plane * 0x10000 + offset for plane in range(1, 17) for offset in (0, 0xFFFF)))
#: The characters that a text of a given length is made of in the shapes of the length rules: an ASCII letter, a
#: letter of two bytes in UTF-8 and one of four bytes in UTF-8 and two units in UTF-16.
FILLERS = ("A", "é", "\U0001f600")


def near(seeds, alphabet=NEIGHBOURS) -> list[tuple[str, str]]:
    """Each text at an edit distance of one from a seed over ``alphabet``, and each seed upper-, lower- and title-cased,
    by a label; but the seeds."""
    found: dict[str, str] = {}
    for seed in seeds:
        for index in range(len(seed) + 1):
            for character in alphabet:
                found.setdefault(seed[:index] + character + seed[index:], f"{seed!r} with {character!r} inserted at {index}")
                if index < len(seed):
                    found.setdefault(seed[:index] + character + seed[index + 1:], f"{seed!r} with {character!r} at {index}")
            if index < len(seed):
                found.setdefault(seed[:index] + seed[index + 1:], f"{seed!r} without its character {index}")
                if seed[index].swapcase() != seed[index]:
                    found.setdefault(seed[:index] + seed[index].swapcase() + seed[index + 1:], f"{seed!r} with its character {index} in its other case")
        for label, text in (("upper-cased", seed.upper()), ("lower-cased", seed.lower()), ("title-cased", seed.title())):
            found.setdefault(text, f"{seed!r} {label}")
    return [(label, text) for text, label in found.items() if text not in seeds]


def code_points(points) -> list[tuple[str, str]]:
    return [(f"U+{point:04X}", chr(point)) for point in points]


class _Str(str):
    pass


class _Int(int):
    pass


class _Float(float):
    pass


class _Decimal(Decimal):
    pass


class _List(list):
    pass


class _Tuple(tuple):
    pass


class _Dict(dict):
    pass


class _Moment(datetime):
    pass


def hashable(value) -> bool:
    try:
        hash(value)
    except Exception:  # noqa: BLE001 - a value whose hash raises is no key
        return False
    return True


def in_type(value, depth: int = 0) -> list[tuple[str, object]]:
    """The values next to ``value`` in type: for a str, an instance of a subclass and its bytes; for a bool, its int; for an
    int, an instance of a subclass, its Decimal, its text, its float when one holds it exactly, and True or False for 1
    or 0; for a float, an instance of a subclass; for a Decimal, an instance of a subclass, its float and its text; for a
    list or a tuple, the other and an instance of a subclass, and, down to two levels, the value with one item so
    changed; for a dict, an instance of a subclass, a read-only mapping and an ordered dict of it, and, down to two
    levels, the dict with one value or one key so changed; for a datetime, an instance of a subclass, its date, its naive
    time and its ISO text; for a dataclass, an instance of a subclass, an object with its fields and one made with
    ``object.__new__``."""
    kind, found = type(value), []
    if kind is str:
        found += [("a str subclass", _Str(value)), ("bytes", value.encode("utf-8", "surrogatepass"))]
    elif kind is bool:
        found += [("an int", int(value))]
    elif kind is int:
        found += [("an int subclass", _Int(value)), ("a Decimal", Decimal(value)), ("text", str(value))]
        found += [("a float", float(value))] if -2**53 <= value <= 2**53 else []
        found += [("True", True)] if value == 1 else [("False", False)] if value == 0 else []
    elif kind is float:
        found += [("a float subclass", _Float(value))]
    elif kind is Decimal:
        found += [("a Decimal subclass", _Decimal(value)), ("a float", float(value)), ("text", str(value))]
    elif kind is list or kind is tuple:
        found += [("a tuple" if kind is list else "a list", (tuple if kind is list else list)(value)),
                  ("a list subclass" if kind is list else "a tuple subclass", (_List if kind is list else _Tuple)(value))]
        if depth < 2:
            found += [(f"item {index} as {label}", kind([*value[:index], changed, *value[index + 1:]])) for index, item in enumerate(value)
                      for label, changed in in_type(item, depth + 1)]
    elif kind is dict:
        found += [("a dict subclass", _Dict(value)), ("a read-only mapping", MappingProxyType(value)), ("an ordered dict", OrderedDict(value))]
        if depth < 2:
            for key, item in value.items():
                found += [(f"{key!r}'s value as {label}", {**value, key: changed}) for label, changed in in_type(item, depth + 1)]
                found += [(f"key {key!r} as {label}", {**{other: value[other] for other in value if other != key}, changed: item})
                          for label, changed in in_type(key, depth + 1) if hashable(changed)]
    elif kind is datetime:
        found += [("a datetime subclass", _Moment(*value.timetuple()[:6], value.microsecond, tzinfo=value.tzinfo)), ("its date", value.date()),
                  ("naive", value.replace(tzinfo=None)), ("ISO text", value.isoformat())]
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        fields = {item.name: getattr(value, item.name) for item in dataclasses.fields(value) if item.init}
        subclass = type(f"_{kind.__name__}Subclass", (kind,), {})
        found += [("an instance of a subclass", subclass(**fields)), ("an object with its fields", SimpleNamespace(**fields)),
                  ("one made with object.__new__", object.__new__(kind))]
    return found


def kinds(*seeds) -> list[tuple[str, object]]:
    """The shared hostile values, then each seed and the values next to it in type (``in_type``)."""
    found = list(hostile_values().items())
    for seed in seeds:
        found += [(f"the seed {seed!r:.40}", seed), *((f"{label} of the seed {seed!r:.40}", value) for label, value in in_type(seed))]
    return found


def json_kinds(seed) -> list[tuple[str, object]]:
    """For a field of a JSON document: a value of each kind of JSON, and ``seed`` in a list, in an object, and as its
    length, its number or its text where it has one."""
    found = [("null", None), ("true", True), ("false", False), ("0", 0), ("1", 1), ("-1", -1), ("2**63", 2**63), ("an empty text", ""), ("a space", " "),
             ("a text", "x"), ("an empty list", []), ("an empty object", {}), ("a long text", "x" * 1_000)]
    found += [("the seed in a list", [seed]), ("the seed in an object", {"value": seed})]
    if type(seed) is str:
        found += [("the seed's length", len(seed))] + ([("the seed as a number", int(seed))] if seed.isdigit() else [])
    elif type(seed) is int:
        found += [("the seed as text", str(seed))]
    return found


def nested(values) -> list[tuple[str, object]]:
    """Each value as an item of a list, as the value of an object and, when it can be one, as a key."""
    found = []
    for label, value in values:
        found += [(f"[{label}]", [value]), (f"{{'k': {label}}}", {"k": value})]
        if hashable(value):
            found.append((f"{{{label}: 1}}", {value: 1}))
    return found


def number_texts() -> list[tuple[str, str]]:
    """Texts of ten numbers, each in fourteen forms (plain, a plus sign, spaces around, a tab and a newline around, an
    exponent with E and with e, an underscore, a leading zero, trailing zeros, Arabic-Indic and fullwidth digits, a
    decimal comma, a leading point and a trailing point), and 24 other texts: NaNs and infinities, exponents at the ends of
    Decimal's default range, empty and blank text, a word, hexadecimal, misplaced underscores, signs and points, a vulgar
    fraction, incomplete exponents, a NUL, a surrogate and an Arabic decimal separator."""
    values = ("0", "0.5", "1", "9.9999", "0.0001", "10", "0.00001", "-0.5", "-9.9999", "1.00000")
    forms = {"plain": lambda text: text, "a plus sign": lambda text: text if text.startswith("-") else "+" + text,
             "spaces around": lambda text: f" {text} ", "a tab and a newline around": lambda text: f"\t{text}\n",
             "an exponent": lambda text: f"{Decimal(text).scaleb(4)}E-4" if Decimal(text) else "0E-4",
             "a small exponent letter": lambda text: f"{Decimal(text).scaleb(4)}e-4" if Decimal(text) else "0e-4",
             "an underscore": lambda text: text.replace(".", "_0.", 1) if "." in text else text + "_0",
             "a leading zero": lambda text: "0" + text if not text.startswith("-") else "-0" + text[1:],
             "trailing zeros": lambda text: text + ("000" if "." in text else ".000"),
             "Arabic-Indic digits": lambda text: text.translate(str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")),
             "fullwidth digits": lambda text: text.translate(str.maketrans("0123456789", "０１２３４５６７８９")),
             "a decimal comma": lambda text: text.replace(".", ","), "a leading point": lambda text: text.replace("0.", ".", 1),
             "a trailing point": lambda text: text + "." if "." not in text else text}
    found = [(f"{value} with {name}", form(value)) for value in values for name, form in forms.items()]
    found += [(repr(text), text) for text in ("NaN", "-NaN", "sNaN", "Infinity", "-Inf", "inf", "1E+999999", "1E-999999", "", " ", "half", "0x1", "1_", "_1",
                                              "1__0", "0.5.1", "--1", "+-1", "½", "1e", "e1", "0.5\x00", "\ud8000.5", "٫5")]
    return found


#: An instant as datetime.isoformat writes one, the seed of ``instant_texts``.
ISO = "2026-12-20T10:00:00+00:00"


def instant_texts() -> list[tuple[str, str]]:
    """Texts of instants in 34 forms that datetime.fromisoformat reads or nearly reads (among them Z and z, other
    separators, fewer or more parts of the time, a comma, the basic format, week and ordinal dates, offsets of other
    forms, years 1 and 9999 at offsets either side of UTC, spaces, fullwidth digits and a bracketed zone), and each text
    at an edit distance of one from ``ISO`` over 0, 9, -, :, +, Z, T, a space, a point, x, NUL, a lone surrogate and a
    character outside the Basic Multilingual Plane."""
    forms = [ISO, "2026-12-20T10:00:00Z", "2026-12-20T10:00:00z", "2026-12-20 10:00:00+00:00", "2026-12-20x10:00:00+00:00", "2026-12-20T10:00+00:00",
             "2026-12-20T10+00:00", "2026-12-20T10:00:00.5+00:00", "2026-12-20T10:00:00.123456+00:00", "2026-12-20T10:00:00.1234567+00:00",
             "2026-12-20T10:00:00,5+00:00", "20261220T100000+0000", "20261220T100000Z", "2026-W51-7T10:00:00+00:00", "2026-354T10:00:00+00:00",
             "2026-12-20T10:00:00+05:45", "2026-12-20T10:00:00+0545", "2026-12-20T10:00:00+05", "2026-12-20T10:00:00-07:00:30",
             "2026-12-20T10:00:00+05:45:30.5", "2026-12-20T10:00:00+24:00", "2026-12-20T24:00:00+00:00", "2026-12-20", "2026-12-20T10:00:00",
             "0001-01-01T00:00:00+00:00", "0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00", "9999-12-31T23:59:59+01:00", " " + ISO, ISO + " ",
             ISO + "\n", "２０２６-12-20T10:00:00+00:00", ISO + "[UTC]", ""]
    return [(repr(text), text) for text in forms] + near([ISO], ("0", "9", "-", ":", "+", "Z", "T", " ", ".", "x", "\x00", "\ud800", "\U0001f600"))


def offsets() -> list[tuple[str, timedelta]]:
    """Every whole-minute offset from UTC from -23:59 to +23:59, and five offsets with seconds or microseconds."""
    found = [(f"{minutes:+d} min", timedelta(minutes=minutes)) for minutes in range(-1439, 1440)]
    return found + [(str(offset), offset) for offset in (timedelta(hours=5, minutes=45, seconds=30), timedelta(hours=-3, microseconds=-1),
                                                         timedelta(hours=23, minutes=59, seconds=59, microseconds=999_999),
                                                         -timedelta(hours=23, minutes=59, seconds=59, microseconds=999_999), timedelta(microseconds=1))]


# --- the oracles -----------------------------------------------------------------------------------------------------

LOWER, DIGITS = frozenset("abcdefghijklmnopqrstuvwxyz"), frozenset("0123456789")
WORD_CHARACTERS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


def verdict(holds: bool) -> str:
    return "passes" if holds else "refused"


def spec_id_holds(value) -> bool:
    """deliberation/spec.py: "at most 64 characters: words of lower-case ASCII letters and digits joined by hyphens, the
    first beginning with a letter, followed by ``-v`` and a version from 1 to 9999 with no leading zero"."""
    if type(value) is not str or len(value) > 64:
        return False
    head, joiner, version = value.rpartition("-v")
    if not joiner or not 1 <= len(version) <= 4 or not set(version) <= DIGITS or version[0] == "0":
        return False
    words = head.split("-")
    return all(words) and all(set(word) <= LOWER | DIGITS for word in words) and words[0][0] in LOWER


def word_holds(value) -> bool:
    """database/council_models.py one_of: "of exactly the type str and hold 1 to 64 ASCII letters, digits, hyphens and
    underscores"."""
    return type(value) is str and 1 <= len(value) <= 64 and set(value) <= WORD_CHARACTERS


def storable(text: str) -> bool:
    """database/columns.py: "no NUL character and no surrogate code point", for a str. UTF-8 encodes every code point but
    the surrogates."""
    if type(text) is not str:
        return False
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return "\x00" not in text


def _json_values(value, depth: int, tally: list[int]) -> bool:
    if depth > 32:
        return False
    tally[0] += 1
    if tally[0] > 100_000:
        return False
    kind = type(value)
    if value is None or kind is bool:
        return True
    if kind is int:
        return -2**63 <= value <= 2**63 - 1
    if kind is str:
        return storable(value)
    if kind is list:
        return all(_json_values(item, depth + 1, tally) for item in value)
    if kind is dict:
        return all(type(key) is str and storable(key) and _json_values(item, depth + 1, tally) for key, item in value.items())
    return False


def json_holds(value, kind: type) -> bool:
    """database/columns.py Json(kind): "a list or a dict, as ``kind`` says, holding only None, bools, ints within a 64-bit
    signed integer, text with no NUL character or surrogate code point, and lists and dicts with text keys, nested at most
    32 deep, with at most 100,000 values in all and at most 1,000,000 characters of compact JSON"."""
    if type(value) is not kind or not _json_values(value, 1, [0]):
        return False
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"))) <= 1_000_000


def lean_holds(value) -> bool:
    """database/columns.py Lean: "a Decimal, an int that is not a bool, or a str that Decimal reads, whose value is finite,
    has at most four decimal places and is less than 10 in absolute value"."""
    if not (type(value) is Decimal or type(value) is int or type(value) is str):
        return False
    try:
        number = Decimal(value)
        return number.is_finite() and number.copy_abs() < 10 and number == number.quantize(Decimal("0.0001"))
    except ArithmeticError:
        return False
    except ValueError:
        return False


def utc_of(moment: datetime) -> datetime | None:
    """An aware datetime's time in UTC, as a naive datetime, by arithmetic on its naive time and its offset; None when
    that time lies outside the years 1 to 9999."""
    try:
        return moment.replace(tzinfo=None) - moment.utcoffset()
    except OverflowError:
        return None


def instant_holds(value) -> bool:
    """database/columns.py Instant: "an aware datetime (its utcoffset() is not None) whose time in UTC falls within the years
    1 to 9999, or a str of at most 64 characters with no NUL character and no surrogate code point that
    datetime.fromisoformat reads as such a datetime"."""
    if type(value) is str:
        if len(value) > 64 or not storable(value):
            return False
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return False
    try:
        return type(value) is datetime and value.utcoffset() is not None and utc_of(value) is not None
    except Exception:  # noqa: BLE001 - a tzinfo whose utcoffset raises gives no aware datetime
        return False


__all__ = ["BMP_AND_PLANE_ENDS", "CHARACTERS", "FILLERS", "ISO", "NEIGHBOURS", "code_points", "hashable", "in_type", "instant_holds", "instant_texts", "json_holds",
           "json_kinds", "kinds", "lean_holds", "near", "nested", "number_texts", "offsets", "spec_id_holds", "storable", "utc_of", "verdict", "word_holds"]
