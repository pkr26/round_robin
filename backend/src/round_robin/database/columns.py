"""Column types for the Council's tables (database/council_models.py) and the three council columns of ``steps``.

Each type checks a value when a statement binds it, before the database sees it, and raises InvalidRow for a value it
does not take; SQLAlchemy raises that as a ``sqlalchemy.exc.StatementError`` whose ``orig`` is the InvalidRow. After
``check_assignments(model)``, each such column of ``model`` also checks a value when it is assigned to an instance or
given to its constructor, and raises InvalidRow there. Each type takes values of exactly the types below, not of a
subclass, and each type but Json passes None on:

- Code(length, minimum=1) and Words(limit, minimum=1): a str of ``minimum`` to ``length`` (or ``limit``) characters, with
  no NUL character and no surrogate code point; their bounds are of exactly the type int, with 0 <= minimum <= limit <=
  1,000,000;
- Whole and BigWhole: an int, not a bool, within a 32-bit or a 64-bit signed integer;
- Lean: a Decimal, an int that is not a bool, or a str that Decimal reads, whose value is finite, has at most four decimal
  places and is less than 10 in absolute value, so that NUMERIC(5, 4) holds it unrounded;
- Flag: a bool;
- Json(kind): a list or a dict, as ``kind`` says, holding only None, bools, ints within a 64-bit signed integer, text
  with no NUL character or surrogate code point, and lists and dicts with text keys, nested at most 32 deep, with at most
  100,000 values in all and at most 1,000,000 characters of compact JSON;
- Instant: an aware datetime (its utcoffset() is not None) whose time in UTC falls within the years 1 to 9999, or a str of
  at most 64 characters with no NUL character and no surrogate code point that datetime.fromisoformat reads as such a
  datetime; it stores the value in UTC and gives it back with the UTC timezone.

Any other exception raised while a type checks a value is raised as InvalidRow. With SQLAlchemy's own types instead,
SQLite stores a NaN as NULL, and a float or over-long text as given, PostgreSQL rounds a float bound to an integer
column, and a lone surrogate in text raises UnicodeEncodeError on both.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from decimal import Decimal
from functools import wraps
import json
import re

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Integer, Numeric, String, Text, event, inspect
from sqlalchemy.orm import Mapper
from sqlalchemy.types import TypeDecorator

__all__ = ["BigWhole", "Code", "Flag", "Instant", "InvalidRow", "Json", "Lean", "Whole", "Words", "check_assignments"]

#: A NUL character or a surrogate code point: the characters domain/frame.py ``storable`` refuses.
UNSTORABLE = re.compile("[\x00\ud800-\udfff]")
INT32, INT64 = (-2**31, 2**31 - 1), (-2**63, 2**63 - 1)
LEAN_PLACES, LEAN_BOUND = Decimal("0.0001"), Decimal(10)
MAX_DEPTH, MAX_VALUES, MAX_JSON = 32, 100_000, 1_000_000


class InvalidRow(ValueError):
    """A value a column of the Council's tables refuses before the database sees it, or an argument that a call of this
    module, or one_of or purge_council_rows (database/council_models.py), refuses."""


def _checking(check: Callable) -> Callable:
    @wraps(check)
    def bind(self, value, dialect):
        try:
            return check(self, value)
        except InvalidRow:
            raise
        except Exception as error:
            raise InvalidRow(f"The value cannot be checked: {type(error).__name__}") from error
    return bind


class _Checked(TypeDecorator):
    """The base of the types below: a value of another type than the stored one counts as a change, so it is bound and
    checked, and the comparison raises nothing."""

    cache_ok = True

    def compare_values(self, x, y) -> bool:
        try:
            return type(x) is type(y) and bool(x == y)
        except Exception:
            return False


def _text(value: object, minimum: int, limit: int) -> str:
    if type(value) is not str or not minimum <= len(value) <= limit or UNSTORABLE.search(value):
        raise InvalidRow(f"Use text of {minimum} to {limit} characters with no NUL character or surrogate code point")
    return value


def _whole(value: object, bounds: tuple[int, int]) -> int:
    if type(value) is not int or not bounds[0] <= value <= bounds[1]:
        raise InvalidRow(f"Use a whole number from {bounds[0]} to {bounds[1]}")
    return value


def _bounds(limit: object, minimum: object) -> None:
    if type(limit) is not int or type(minimum) is not int or not 0 <= minimum <= limit <= MAX_JSON:
        raise InvalidRow(f"A text column's bounds are whole numbers with 0 <= minimum <= limit <= {MAX_JSON:,}")


class Code(_Checked):
    impl = String
    cache_ok = True

    def __init__(self, length: int, minimum: int = 1) -> None:
        _bounds(length, minimum)
        super().__init__(length)
        self.length, self.minimum = length, minimum

    @_checking
    def process_bind_param(self, value):
        return None if value is None else _text(value, self.minimum, self.length)


class Words(_Checked):
    impl = Text
    cache_ok = True

    def __init__(self, limit: int, minimum: int = 1) -> None:
        _bounds(limit, minimum)
        super().__init__()
        self.limit, self.minimum = limit, minimum

    @_checking
    def process_bind_param(self, value):
        return None if value is None else _text(value, self.minimum, self.limit)


class Whole(_Checked):
    impl = Integer
    cache_ok = True

    @_checking
    def process_bind_param(self, value):
        return None if value is None else _whole(value, INT32)


class BigWhole(_Checked):
    impl = BigInteger
    cache_ok = True

    @_checking
    def process_bind_param(self, value):
        return None if value is None else _whole(value, INT64)


class Lean(_Checked):
    impl = Numeric(5, 4)
    cache_ok = True

    @_checking
    def process_bind_param(self, value):
        if value is None:
            return None
        number = Decimal(value) if type(value) in (Decimal, int, str) else None
        if number is None or not number.is_finite() or number.copy_abs() >= LEAN_BOUND or number != number.quantize(LEAN_PLACES):
            raise InvalidRow("Use a finite decimal of at most four places, less than 10 in absolute value")
        return number


class Flag(_Checked):
    impl = Boolean
    cache_ok = True

    @_checking
    def process_bind_param(self, value):
        if value is not None and type(value) is not bool:
            raise InvalidRow("Use true or false")
        return value


def _values(value: object, depth: int) -> Iterator[object]:
    if depth > MAX_DEPTH:
        raise InvalidRow(f"JSON is nested at most {MAX_DEPTH} deep")
    yield value
    if type(value) is list:
        for item in value:
            yield from _values(item, depth + 1)
    elif type(value) is dict:
        for key, item in value.items():
            _text(key, 0, MAX_JSON)
            yield from _values(item, depth + 1)
    elif type(value) is str:
        _text(value, 0, MAX_JSON)
    elif type(value) is int:
        _whole(value, INT64)
    elif value is not None and type(value) is not bool:
        raise InvalidRow("JSON holds only null, true, false, whole numbers, text, lists and objects")


class Json(_Checked):
    impl = JSON
    cache_ok = True

    def __init__(self, kind: type) -> None:
        if kind is not list and kind is not dict:
            raise InvalidRow("A JSON column holds a list or a dict")
        super().__init__()
        self.kind = kind

    @_checking
    def process_bind_param(self, value):
        if type(value) is not self.kind:
            raise InvalidRow(f"Use a JSON {'list' if self.kind is list else 'object'}")
        for count, _ in enumerate(_values(value, 1)):
            if count >= MAX_VALUES:
                raise InvalidRow(f"JSON holds at most {MAX_VALUES:,} values")
        if len(json.dumps(value, ensure_ascii=False, separators=(",", ":"))) > MAX_JSON:
            raise InvalidRow(f"JSON is at most {MAX_JSON:,} characters")
        return value


class Instant(_Checked):
    impl = DateTime(timezone=True)
    cache_ok = True

    @_checking
    def process_bind_param(self, value):
        if value is None:
            return None
        moment = datetime.fromisoformat(_text(value, 1, 64)) if type(value) is str else value
        if type(moment) is not datetime or moment.utcoffset() is None:
            raise InvalidRow("Use a date and time with a timezone")
        return moment.astimezone(timezone.utc)

    def process_result_value(self, value, dialect):
        # SQLite gives back the UTC time it stored without a timezone; PostgreSQL gives it in the session's timezone.
        if value is None:
            return None
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def check_assignments(model: type) -> None:
    """Make each column of ``model`` whose type is one of this module's check each value assigned to it (see above);
    InvalidRow when ``model`` is not a mapped class of database/models.py's Base."""
    from .models import Base
    mapper = inspect(model, raiseerr=False) if issubclass(type(model), type) and issubclass(model, Base) and model is not Base else None
    if not isinstance(mapper, Mapper):
        raise InvalidRow("check_assignments() takes a mapped class")
    for attribute in mapper.column_attrs:
        kind = attribute.columns[0].type
        if isinstance(kind, _Checked):
            event.listen(getattr(model, attribute.key), "set", lambda target, value, old, initiator, kind=kind: kind.process_bind_param(value, None),
                         retval=True)
