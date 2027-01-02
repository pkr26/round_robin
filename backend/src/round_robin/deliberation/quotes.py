"""Verified quotes (IMPROVEMENT_PLAN 2.7): whether a quote is, once normalized, a part of the passage it cites; whether the
claim it backs holds a word or character that makes it unverifiable; and whether each numeral and each quantity-shaped word
of that claim is supported by a numeral or the same word of the passage that lies wholly inside the quote, or of a
calculation the claim cites.

``verify(quote, passage, claim="", calculations=())`` returns the first of these that applies:

- ``too_short``: the normalized quote, with the quotation marks and spaces at its ends removed, has fewer than 12
  characters, a character being a base character with the combining marks (Unicode category M) that follow it, and a run
  of combining marks at the start counting as one;
- ``mismatch``: that quote is not part of the normalized passage, starting and ending on whole characters (a quote that
  stops before an accent the passage puts on its last letter does not match);
- ``numbers_missing``: the normalized claim is unverifiable (see below); or it has numerals or quantity-shaped words (see
  below) that nothing of ``calculations``, the texts of the calculations the claim cites, supports, and at none of the
  first 64 places where the quote matches do the numerals and words of the passage that lie wholly inside the quote there
  support them all. A numeral or a word that the quote cuts supports nothing: the "1,600.50" that a quote stops inside
  supports neither 1,600 nor 1,600.50;
- ``verified``.

Normalization, of each text: characters of Unicode category Cf (format characters, such as zero-width spaces and soft
hyphens) and control characters that are not whitespace are removed; then NFKC; then each whitespace character becomes a
space, each quotation mark (Unicode's Quotation_Mark property, ``QUOTATION_MARKS``) a straight double quote and each dash
(Unicode category Pd, and the minus sign) a hyphen-minus; then each run of spaces, and each run of quotation marks,
becomes one, and spaces at the ends are removed. Letters keep their case and their accents.

Numerals are read in the normalized text, each digit written as its ASCII digit and each letter in lower case:

- A numeral of digits is a run of decimal digits (Unicode category Nd), with each further run of digits joined to it by
  "e" or "E" and a sign, by ASCII letters or by one character other than a space; with the "." or "," directly before
  its first digit, when there is one; when its first run has one to three digits, with each run of three digits after
  it that a single space joins to it before any other character does ("1 200", "1 600,00"); after any run of its
  digits, with the ASCII letters or "-fold" directly after it, or with a single space and one of the scale
  abbreviations k, m, b, t, bn, mn, tn, mm, mln, mil, mio, mrd, bln, cr, lac, lacs, grand, thou, bil, bill, mill, md,
  mld, tsd, tys, млн, млрд, millionen, milliarde and milliarden ("-fold" and the abbreviations in any case), when no
  alphanumeric character (str.isalnum) or underscore follows them ("15k", "21st", "2MM", "15kg", "10-fold", "15 k",
  "USD 2 M", "2 mln", "2 Millionen", the "15 Tsd" of "15 Tsd."); with each of the CJK and Hangul scale characters 百,
  千, 万, 萬, 億, 亿, 兆, 백, 천, 만, 억 and 조 that follows it directly ("15万", "3천"); and then with a scale word, "bn"
  or "mn" after it, directly or after a single space or hyphen, or with a fraction word joined to it as number words are
  joined, and with the number words joined after that ("2 million", "1.5 bn", "3 dozen", "2 hundred and fifty",
  "2 and a half", "2 thirds").
- The number words are these:
  - cardinals: zero, nil, nought, naught, one to nineteen and the tens from twenty to ninety, with the plurals of zero
    and of one to ninety ("zeros", "ones", "sixes", "tens", "twenties"); and the scale words hundred, thousand,
    million, billion, trillion, dozen, lakh and crore and their plurals;
  - ordinals: first to nineteenth, the tens from twentieth to ninetieth, hundredth, thousandth, millionth, billionth
    and trillionth;
  - fraction words: half, halves, quarter and quarters, and the ordinals from third on with their plurals ("thirds");
  - multiples: once, twice, thrice, single, sole, lone and dual; double, triple, treble and quadruple and their forms
    with "s", "d" and "ing" ("doubled", "tripling"); halve, halved and halving; and each cardinal and scale word in the
    singular with "fold" or "-fold" after it ("twofold", "ten-fold");
  - groups: pair, pairs, couple, couples, twin and twins;
  - the quantifiers of a definite number: no, none, nothing, both, either and neither;
  - "a" or "an", a single space, at most two words each followed by a single space, and a unit of time in the singular
    (second, minute, hour, day, night, week, fortnight, month, quarter, year, decade or century), where a word is made
    of alphanumeric characters (str.isalnum) other than decimal digits, with single hyphens between them: the whole is
    one number word ("a week", "an hour", "a working day", "a second year").
- A numeral of words is a run of number words, each joined to the next by ", ", " and ", " and a ", "-and-a-",
  " point ", a single space or a hyphen, or by " a " before a scale word, with no alphanumeric character or underscore
  directly before its first word or directly after any of its words ("twenty-five", "twenty-first", "two hundred and
  fifty", "one point five million", "two thirds", "half a million", "twice a year"); "phone", "someone" and "often"
  hold none. Its words are read in any case, as Python's re.IGNORECASE compares letters (so "ı" and "İ" also match
  "i").
- "a" or "an" with no alphanumeric character or underscore next to it, and not part of a number word or of a join, is a
  numeral of its own, in any case ("a printer" holds "a").
- A Roman numeral in standard form, from I to MMMCMXCIX, is a numeral when it is written in capitals ("I", "XII",
  "MM") or in lower case with at least two letters ("xii", "iv", "cm"), and has no alphanumeric character or underscore
  next to it; one in mixed case ("Mix") is not read.
- A numeral of digits or of words also holds a percent, per mille or per ten thousand sign after it, directly or after
  a single space, or "percent" or "per cent" after a single space, in any case; its written form has no space before
  the sign and writes "percent" and "per cent" as "%" ("19 %", "19 percent" and "19%" are each written "19%").
- So "1,600.00", "15.12.2026", "6-8", "1/2", "9:30", "12h30", "1.5e3", ".50", the "2.1.3" of "v2.1.3", "2 million",
  "21st", "twenty-first", "a working day" and "one million, two hundred thousand" are each one numeral, and no part of
  a numeral is a numeral.
- A handle (O1 to O8, K1 to K12, E1 to E150, C1 to C40 or F1 to F999) is not read as a numeral when no alphanumeric
  character (str.isalnum) or underscore is next to it and no character other than a space and then a digit follows it:
  "O2" and "E12's" are handles, while "e12", "E12a", "E151", "E12,500" and "E12-14" hold the numerals 12, "12a", 151,
  "12,500" and "12-14". A handle in a claim is a quantity-shaped word (below).
- A numeral has a value when it is made only of digits, "." and ",", begins with a digit and reads exactly one way. Its
  readings are those of these conventions that fit it: "," groups thousands and "." marks the decimals; "." groups
  thousands and "," marks the decimals; and Indian grouping, where "," sets off the last three digits of the whole part
  and then every two ("1,00,000"). A convention fits when the decimal mark occurs at most once and after every group
  mark; when, if the whole part has group marks, its first group has one to three digits (one or two in Indian grouping)
  and each later one three (in Indian grouping, two, and the last three); and when the whole part, unless it is 0, does
  not begin with 0. So "1600", "1,600.00", "1.600,00", "2,5" and "1,00,000" each have a value, while "1,600", "2.500" and
  "45,000" read two ways and "0100", "15.12.2026", "1 200" and ".50" none, so that none of these has a value. A numeral
  that holds a letter or a sign, such as "two", "2 million", "15k", "21st", "a week", "XII" or "20%", has none either.
- In a claim or a calculation, a numeral that reads two ways takes the first convention's reading: "1,600" is 1600 and
  "2.500" is 2.5.
- One numeral supports another when both have a value and the values are equal, or when both are written the same, as
  read above: "1,600.00" supports 1600 and "1,600"; "١,٦٠٠" supports "1,600"; "2.500" in a passage supports only
  "2.500"; "Two" supports "two" but not 2; and "a week" supports "a week" but not "a month", "one week" or "7 days".

A word is a run of characters for which str.isalnum() is true (the regex ``[^\\W_]+``). A claim's words are read in each
piece of the normalized claim outside its numerals; a passage's and a calculation's, in the pieces that the start and the
end of each of its numerals cut it into, so that the "month" of "USD 20 a month" and the "TY" of "TY0" are among them. A
word of a claim is quantity-shaped (the catch-all of the lead's note of 2026-12-19 04:25 on rd-3) when:

- it ends in teen, ty, th, fold, illion, uple or tuple, or in one of these with "s" or "es" after it, or in "ties", its
  letters compared as re.IGNORECASE compares them ("fiveteen", "fourty", "fourties", "with", "warranty", "month",
  "months", "manyfold", "zillions", "octuple");
- it holds a character with a numeric value (str.isnumeric), as a handle such as "O2", "K10" or "E12" does;
- it is two or more of the cardinals and scale words in the singular and the ordinals above, run together, with an "s"
  after them or not, its letters compared as re.IGNORECASE compares them ("twentyfive", "OneHundred", "twentyfifth");
- or, standing alone, it would be read as one numeral: the "five" of "twenty_five", which the underscore keeps out of a
  numeral.

Each quantity-shaped word of a claim needs the same word, written as the claim writes it, letter case included, among the
words of a calculation the claim cites or among the words of the passage that lie wholly inside the quote at the place
that supports the claim (see numbers_missing). So "Warranty" is not supported by "warranty", nor "months" by "month", and
a quote that stops after the "fourty" of "fourtyfold" supports neither word. The words that state an indefinite number,
those of the catch-all's vague list among them, make a claim unverifiable instead.

A claim is unverifiable, so that verify() gives it numbers_missing whatever the quote and the calculations hold, when it
holds, in any case:

- a word that states an indefinite number: few, fewer, fewest, several, many, numerous, multiple, various, countless,
  innumerable, myriad, umpteen, handful or plenty;
- a cardinal or a scale word in the singular with no alphanumeric character or underscore before it, or a digit, with
  "ish", "-ish", "-odd", "-something" or "-plus" directly after it and no alphanumeric character or underscore after
  that ("twentyish", "twenty-odd", "20-odd", "ten-plus");
- outside its numerals, a character that has a numeric value and is not a decimal digit (str.isnumeric() and not
  str.isdecimal()), such as the CJK numerals 十 and 二, or 万 with no digit before it;
- before normalization, a character with a numeric value whose NFKC form has none: the 32 Roman numeral characters
  U+2160 to U+217F, such as "Ⅻ" and "ⅰ", which NFKC writes as letters (so that "AⅠ" would be the word "AI").

Other words are not read as quantities, and a claim whose amount rests only on them is checked for its quote, its
numerals and its quantity-shaped words, not for what they mean: a verified quote proves provenance, not entailment
(IMPROVEMENT_PLAN 2.4). Among them are time and date words ("next-day", "tomorrow", "February"), period words
("monthly", "quarterly"), amount words other than the indefinite ones ("all", "lots of", "unlimited"), "free", number and
scale words of other languages, alone ("zehn") or after digits but not among the abbreviations above ("2 Tausend" holds
the numeral 2), misspelt number words with none of the endings ("elevn"), comparisons ("at least", "up to"), units
("days", "kg"), and signs, marks and letters before or after a numeral other than those read above: "-5", "+5", "~5",
"<5", "5×", "×5", "x5" and "USD5" each hold the numeral 5. A number word or Roman numeral is read whatever it means in
its sentence: "one" and "I" as pronouns, "second" as a unit of time, "single" in "single sign-on", "no" in "no later
than", "a" in "a printer", and the "a month" of "USD 20 a month", which "USD 20.00 per month" therefore does not support;
a unit that is also a Roman numeral, such as "cm", is read as one. ADR 0025 lists these and the module's other known
limits.

Each argument is exactly a str, or for ``calculations`` a tuple or list of at most 40 of them, with no NUL character and no
surrogate code point, within the lengths ``LIMITS`` gives; anything else raises QuoteError. ``numerals(text)`` reads
``text`` as a claim.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
import re
import sys
import unicodedata

from round_robin.domain.frame import storable

__all__ = ["LIMITS", "MAX_PASSAGE", "MIN_QUOTE", "MISMATCH", "NUMBERS_MISSING", "QUOTATION_MARKS", "QuoteError", "RESULTS", "TOO_SHORT", "VERIFIED",
           "numerals", "verify"]

VERIFIED, MISMATCH, TOO_SHORT, NUMBERS_MISSING = "verified", "mismatch", "too_short", "numbers_missing"
RESULTS = (VERIFIED, MISMATCH, TOO_SHORT, NUMBERS_MISSING)
MIN_QUOTE = 12
#: How many of the places where a quote matches are read for the numerals that lie inside it.
MAX_PLACES = 64
#: The most characters a passage, and a calculation, may hold: one limit, which deliberation/agenda.py takes as the most
#: characters an evidence item's title and text hold (MAX_DOCUMENT), so that verify() takes each item's text in either role.
MAX_PASSAGE = 200_000
#: The most characters each argument may hold, and the most calculations a claim may cite (the C1 to C40 handles).
LIMITS = (("quote", 2000), ("passage", MAX_PASSAGE), ("claim", 4000), ("calculation", MAX_PASSAGE), ("calculations", 40))
_LIMIT = dict(LIMITS)
#: The 30 characters of Unicode's Quotation_Mark property (PropList.txt): the straight, curly, low-9, reversed-9, angle,
#: corner-bracket and double prime quotation marks, and full-width, half-width and vertical forms of some of them.
QUOTATION_MARKS = ('"\'\u00ab\u00bb\u2018\u2019\u201a\u201b\u201c\u201d\u201e\u201f\u2039\u203a\u2e42\u300c\u300d\u300e\u300f\u301d\u301e\u301f'
                   "\ufe41\ufe42\ufe43\ufe44\uff02\uff07\uff62\uff63")
#: The number words (see the module's docstring), by kind.
_CARDINALS = ("zero", "nil", "nought", "naught", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
              "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen", "twenty", "thirty", "forty", "fifty", "sixty",
              "seventy", "eighty", "ninety")
#: The plurals of zero and of one to ninety: "zeros", "ones", "sixes", "tens", "twenties".
_PLURALS = ("zeros", *(word[:-1] + "ies" if word.endswith("y") else word + "es" if word.endswith("x") else word + "s" for word in _CARDINALS[4:]))
_SCALE_WORDS = ("hundred", "thousand", "million", "billion", "trillion", "dozen", "lakh", "crore")
_ORDINALS = ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth", "eleventh", "twelfth", "thirteenth",
             "fourteenth", "fifteenth", "sixteenth", "seventeenth", "eighteenth", "nineteenth", "twentieth", "thirtieth", "fortieth", "fiftieth",
             "sixtieth", "seventieth", "eightieth", "ninetieth", "hundredth", "thousandth", "millionth", "billionth", "trillionth")
#: The fractions: half, quarter and the ordinals from third, in the singular and the plural.
_FRACTIONS = ("half", "halves", "quarter", "quarters", *(word + tail for word in _ORDINALS[2:] for tail in ("", "s")))
#: The multiples: once, twice, thrice, single, sole, lone and dual; the verbs double, triple, treble and quadruple with "s",
#: "d" and "ing", and halve, halved and halving; and each cardinal and scale word in the singular with "fold" or "-fold" after
#: it.
_MULTIPLES = ("once", "twice", "thrice", "single", "sole", "lone", "dual",
              *(stem + tail for stem in ("doubl", "tripl", "trebl", "quadrupl") for tail in ("e", "es", "ed", "ing")), "halve", "halved", "halving",
              *(word + tail for word in (*_CARDINALS, *_SCALE_WORDS) for tail in ("fold", "-fold")))
_GROUPS = ("pair", "pairs", "couple", "couples", "twin", "twins")
#: The quantifiers that state a definite number: none (no, none, nothing, neither), one of two (either) or two (both).
_QUANTIFIERS = ("no", "none", "nothing", "both", "either", "neither")
_NUMBER_WORDS = tuple(dict.fromkeys((*_CARDINALS, *_PLURALS, *_SCALE_WORDS, *(word + "s" for word in _SCALE_WORDS), *_ORDINALS, *_FRACTIONS,
                                     *_MULTIPLES, *_GROUPS, *_QUANTIFIERS)))
#: The units of time that "a" or "an" reads as one of.
_UNITS = ("second", "minute", "hour", "day", "night", "week", "fortnight", "month", "quarter", "year", "decade", "century")
#: The words that state an indefinite number, which make a claim unverifiable.
_INDEFINITE = ("few", "fewer", "fewest", "several", "many", "numerous", "multiple", "various", "countless", "innumerable", "myriad", "umpteen",
               "handful", "plenty")
#: The scale abbreviations read after a run of digits and a single space ("15 k", "USD 2 M", "2 mln", "2 Mio.", "2 grand",
#: "2 Millionen", "15 Tsd."); the Cyrillic млн and млрд are written as escapes.
_ABBREVIATIONS = ("k", "m", "b", "t", "bn", "mn", "tn", "mm", "mln", "mil", "mio", "mrd", "bln", "cr", "lac", "lacs", "grand", "thou", "bil", "bill",
                  "mill", "md", "mld", "tsd", "tys", "\u043c\u043b\u043d", "\u043c\u043b\u0440\u0434", "millionen", "milliarde", "milliarden")


def _any(words: tuple[str, ...]) -> str:
    """A pattern for one of ``words`` with no alphanumeric character or underscore after it, the longest tried first."""
    return "(?:" + "|".join(sorted(words, key=len, reverse=True)) + r")(?!\w)"


_PLAIN = _any(_NUMBER_WORDS)
#: "a" or "an", a single space, at most two words each followed by a single space, and a unit of time, where a word is made
#: of alphanumeric characters other than decimal digits, with single hyphens between them.
_ARTICLE = rf"an? (?:[^\W\d_]+(?:-[^\W\d_]+)* ){{0,2}}{_any(_UNITS)}"
_WORD = rf"(?:{_ARTICLE}|{_PLAIN})"
_FRACTION = _any(_FRACTIONS)
#: A scale word, in the singular or the plural, "bn" or "mn".
_SCALE = _any((*_SCALE_WORDS, *(word + "s" for word in _SCALE_WORDS), "bn", "mn"))
#: What joins a number word to the one before it: ", ", " and ", " and a ", "-and-a-", " point ", a space or a hyphen,
#: or " a " before a scale word.
_JOIN = rf"(?:, | and a | and |-and-a-| point | a (?={_SCALE})| |-)"
_JOINED = rf"(?:{_JOIN}{_WORD})*"
#: The CJK and Hangul scale characters 百 千 万 萬 億 亿 兆 백 천 만 억 조.
_CJK_SCALES = "\u767e\u5343\u4e07\u842c\u5104\u4ebf\u5146\ubc31\ucc9c\ub9cc\uc5b5\uc870"
#: After a run of digits: ASCII letters directly, or "-fold", with no alphanumeric character or underscore after them; or a
#: single space and a scale abbreviation, in any case.
_SUFFIX = rf"(?:[A-Za-z]+(?!\w)|-(?i:fold)(?!\w)| (?i:{_any(_ABBREVIATIONS)}))?"
#: A percent, per mille or per ten thousand sign, directly or after a single space, or a single space and "percent" or
#: "per cent", in any case.
_PERCENT = r"(?: ?[%\u2030\u2031]| (?i:percent|per cent)(?!\w))?"
#: A Roman numeral: in capitals, or of at least two letters in lower case.
_ROMAN = (r"(?=[MDCLXVI])M{0,3}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})"
          r"|(?=[mdclxvi]{2})m{0,3}(?:cm|cd|d?c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})")
#: A numeral, in a normalized text whose handles are spaces: a numeral of words, a numeral of digits, "a" or "an", or a
#: Roman numeral (see the module's docstring).
NUMERAL = re.compile(rf"(?i:(?<!\w){_WORD}{_JOINED}){_PERCENT}"
                     rf"|[.,]?(?:\d{{1,3}}(?: \d{{3}})+(?!\d)|\d+){_SUFFIX}(?:(?:[eE][+-]|[A-Za-z]+|[^ \d])\d+{_SUFFIX})*[{_CJK_SCALES}]*"
                     rf"(?i:(?:(?:[ -]?{_SCALE}|{_JOIN}{_FRACTION}){_JOINED})?){_PERCENT}"
                     r"|(?i:(?<!\w)an?(?!\w))"
                     rf"|(?<!\w)(?:{_ROMAN})(?!\w)")
#: What a percentage's written form drops: the space before its sign, and "percent" or "per cent", written as "%".
PERCENT_SPACE, PERCENT_WORD = re.compile(r" (?=[%\u2030\u2031]$)"), re.compile(r" (?:percent|per cent)$")
#: The words and endings that make a claim unverifiable: a word that states an indefinite number, with no alphanumeric
#: character (str.isalnum) next to it, or a cardinal, a scale word or a digit with "ish", "-ish", "-odd", "-something" or
#: "-plus" directly after it (see the module's docstring). Letters in any case.
_STEMS = "|".join(sorted((*_CARDINALS, *_SCALE_WORDS), key=len, reverse=True))
_VAGUE_WORDS = "|".join(sorted(_INDEFINITE, key=len, reverse=True))
VAGUE = re.compile(rf"(?i:(?<![^\W_])(?:{_VAGUE_WORDS})(?![^\W_])|(?:(?<!\w)(?:{_STEMS})|\d)(?:-?ish|-odd|-something|-plus)(?!\w))")
#: A word: a run of characters for which str.isalnum() is true.
TOKEN = re.compile(r"[^\W_]+")
#: The catch-all's endings as the lead's acceptance writes them (rd-3 notes, 2026-12-19 04:25), and a word's end in one of
#: them, also with "s" or "es" after it, or in "ties", letters compared as re.IGNORECASE compares them. The longest such end
#: has 8 characters ("illiones"), so it is looked for in a word's last 8.
_ENDINGS = ("teen", "ty", "th", "fold", "illion", "uple", "tuple")
ENDING = re.compile(rf"(?:{'|'.join(_ENDINGS)})(?:s|es)?\Z|ties\Z", re.IGNORECASE)
#: Two or more of the cardinals and scale words in the singular and the ordinals, run together, with an "s" after them or not,
#: in any case.
_RUN = "|".join(sorted((*_CARDINALS, *_SCALE_WORDS, *_ORDINALS), key=len, reverse=True))
COMPOUND = re.compile(rf"(?:{_RUN})(?:{_RUN})+s?", re.IGNORECASE)
#: A handle, which is not read as a numeral (see the module's docstring).
HANDLE = re.compile(r"(?<!\w)(?:O[1-8]|K(?:1[0-2]|[1-9])|E(?:150|1[0-4][0-9]|[1-9][0-9]?)|C(?:40|[1-3][0-9]|[1-9])|F[1-9][0-9]{0,2})(?!\w|[^ ]\d)")
#: The written form of a numeral that may have a value: ASCII digits, "." and ",", beginning with a digit.
VALUED = re.compile(r"[0-9]+(?:[.,][0-9]+)*")
#: The conventions a numeral is read in, first the one a claim takes: its group mark, its decimal mark and whether it
#: groups the Indian way.
CONVENTIONS = ((",", ".", False), (".", ",", False), (",", ".", True))
SPACES, MARKS = re.compile(" {2,}"), re.compile('"{2,}')


class QuoteError(ValueError):
    """An argument of verify() or numerals() that this module refuses: text that is not exactly a str, holds a NUL
    character or a surrogate code point, or is longer than its limit; or calculations that are not a tuple or list of at
    most 40 such texts."""


def _checked(value: object, name: str) -> str:
    if not storable(value) or len(value) > _LIMIT[name]:
        raise QuoteError(f"{name} must be text of at most {_LIMIT[name]} characters, with no NUL character or surrogate code point")
    return value


@lru_cache(maxsize=1)
def _table() -> dict[int, str | None]:
    """The character map applied after NFKC: whitespace to a space, quotation marks to '"', dashes to '-'."""
    table: dict[int, str | None] = {ord(mark): '"' for mark in QUOTATION_MARKS}
    for point in range(sys.maxunicode + 1):
        character = chr(point)
        if character.isspace():
            table[point] = " "
        elif unicodedata.category(character) == "Pd" or character == "\u2212":
            table[point] = "-"
    return table


@lru_cache(maxsize=1)
def _digits() -> dict[int, str]:
    """Each decimal digit (Unicode category Nd, which ``\\d`` matches) and the ASCII digit of its value."""
    return {point: str(unicodedata.decimal(chr(point))) for point in range(sys.maxunicode + 1) if chr(point).isdecimal()}


@lru_cache(maxsize=1)
def _lettered() -> frozenset[str]:
    """Each character with a numeric value (str.isnumeric) whose NFKC form has none: the 32 Roman numeral characters U+2160
    to U+217F, which NFKC writes as letters."""
    return frozenset(character for character in map(chr, range(sys.maxunicode + 1))
                     if character.isnumeric() and not any(part.isnumeric() for part in unicodedata.normalize("NFKC", character)))


def _dropped(character: str) -> bool:
    """A format character (category Cf), or a control character (Cc) that is not whitespace: removed before NFKC."""
    category = unicodedata.category(character)
    return category == "Cf" or category == "Cc" and not character.isspace()


def _normalized(text: str) -> str:
    """``text`` normalized as the module's docstring says."""
    kept = "".join(character for character in text if not _dropped(character))
    mapped = unicodedata.normalize("NFKC", kept).translate(_table())
    return MARKS.sub('"', SPACES.sub(" ", mapped)).strip(" ")


def _starts(text: str) -> list[int]:
    """The index of each character that begins a whole character: one that is not a combining mark (category M), and the
    first character."""
    return [index for index, character in enumerate(text) if index == 0 or unicodedata.category(character)[0] != "M"]


def _joined(text: str, starts: list[int]) -> str:
    """``text`` with NUL, which _normalized() never leaves, before and after each whole character: the whole character
    that begins at starts[k] is preceded by the NUL at starts[k] + k."""
    return "\0" + "\0".join(text[start:end] for start, end in zip(starts, [*starts[1:], len(text)])) + "\0"


# --- Numerals -----------------------------------------------------------------------------------------------------------


def _numerals(text: str) -> list[tuple[int, int, str]]:
    """The start, end and written form of each numeral of ``text``, a normalized text: its characters, each digit written
    as its ASCII digit and each letter in lower case, without the space before a percentage's sign and with its "percent"
    or "per cent" written as "%". A handle is read as spaces, so that no numeral holds any part of it."""
    masked = HANDLE.sub(lambda match: " " * len(match.group()), text)
    return [(match.start(), match.end(), PERCENT_WORD.sub("%", PERCENT_SPACE.sub("", match.group().translate(_digits()).lower())))
            for match in NUMERAL.finditer(masked)]


def _unverifiable(text: str, found: list[tuple[int, int, str]]) -> bool:
    """Whether ``text``, a normalized claim whose numerals are ``found``, holds a word or ending VAGUE finds, or, outside its
    numerals, a character with a numeric value that is not a decimal digit (str.isnumeric() and not str.isdecimal())."""
    bounds = [0, *(edge for start, end, _ in found for edge in (start, end)), len(text)]
    rest = "".join(text[bounds[index]:bounds[index + 1]] for index in range(0, len(bounds), 2))
    return VAGUE.search(text) is not None or any(character.isnumeric() and not character.isdecimal() for character in rest)


def _reading(written: str, group: str, decimal: str, indian: bool) -> Decimal | None:
    """The value of the numeral ``written`` under one convention, or None when the convention does not fit it (see the
    module's docstring); ``written`` holds only ASCII digits, "." and ",", and begins with a digit."""
    whole, point, fraction = written.partition(decimal)
    sizes = [len(item) if item.isdigit() else 0 for item in whole.split(group)]
    if point and not fraction.isdigit() or 0 in sizes or whole[0] == "0" and whole != "0":
        return None
    first, later = sizes[0], sizes[1:]
    if later and not (first <= 2 and set(later[:-1]) <= {2} and later[-1] == 3 if indian else first <= 3 and set(later) == {3}):
        return None
    return Decimal(whole.replace(group, "") + point.replace(decimal, ".") + fraction)


def _value(written: str, claim: bool) -> Decimal | None:
    """The value of the numeral ``written``: its one reading or, read as a claim's or a calculation's, the first
    convention's reading when it has two; otherwise None."""
    if VALUED.fullmatch(written) is None:
        return None
    readings = {reading for reading in (_reading(written, *convention) for convention in CONVENTIONS) if reading is not None}
    if len(readings) == 1:
        return readings.pop()
    return _reading(written, *CONVENTIONS[0]) if claim and len(readings) == 2 else None


def _keys(written: str, value: Decimal | None) -> frozenset[tuple[str, str | Decimal]]:
    """What a numeral offers in support: its written form and, when it has one, its value. Two numerals support each
    other when they share one. Decimal values compare and hash by their exact value, so 1600 and 1600.00 share one."""
    return frozenset((("written", written), *((("value", value),) if value is not None else ())))


# A file of a meeting is cut into passages where this function finds no numeral across the cut (agenda.py). So a change to
# what it reads as one changes the packets of meetings already given files, and ends those in progress (ADR 0032).
def numerals(text: str) -> tuple[tuple[str, Decimal | None], ...]:
    """Each numeral of ``text``, normalized and read as a claim (see the module's docstring): its written form, as
    _numerals() gives it, and its value, or None when it has none. ``text`` is checked as a claim."""
    return tuple((written, _value(written, claim=True)) for _, _, written in _numerals(_normalized(_checked(text, "claim"))))


# --- Words --------------------------------------------------------------------------------------------------------------


def _shaped(word: str) -> bool:
    """Whether ``word``, a word of a normalized claim, is quantity-shaped (see the module's docstring)."""
    return (ENDING.search(word[-8:]) is not None or any(character.isnumeric() for character in word) or COMPOUND.fullmatch(word) is not None
            or NUMERAL.fullmatch(word) is not None)


def _claim_words(text: str, found: list[tuple[int, int, str]]) -> frozenset[str]:
    """The quantity-shaped words of ``text``, a normalized claim whose numerals are ``found``, read in each piece of it
    outside its numerals."""
    edges = [0, *(edge for start, end, _ in found for edge in (start, end)), len(text)]
    return frozenset(match.group() for low, high in zip(edges[::2], edges[1::2]) for match in TOKEN.finditer(text, low, high) if _shaped(match.group()))


def _words(text: str, found: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """The start, end and characters of each word of ``text``, a normalized passage or calculation whose numerals are
    ``found``, read in the pieces that the start and the end of each numeral cut it into."""
    edges = sorted({0, len(text), *(edge for start, end, _ in found for edge in (start, end))})
    return [(match.start(), match.end(), match.group()) for low, high in zip(edges, edges[1:]) for match in TOKEN.finditer(text, low, high)]


# A claim cites at most 40 calculations (LIMITS), and the C1 check of a council board (orchestration/council.py
# _cell_evidence) verifies each quote of a cell with the texts of the calculations that cell cites.
@lru_cache(maxsize=64)
def _held(text: str) -> tuple[frozenset[tuple[str, str | Decimal]], frozenset[str]]:
    """What a calculation offers in support: the keys of its numerals, read as a claim's, and its words."""
    normal = _normalized(text)
    found = _numerals(normal)
    return (frozenset().union(*(_keys(written, _value(written, claim=True)) for _, _, written in found)),
            frozenset(word for _, _, word in _words(normal, found)))


# --- Quotes -------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Passage:
    """A normalized passage: its text, the same text joined by whole characters, where each whole character starts, the
    start, end and keys of each of its numerals, read as a passage's, and the start, end and characters of each of its
    words."""

    text: str
    joined: str
    starts: tuple[int, ...]
    lows: tuple[int, ...]
    highs: tuple[int, ...]
    keys: tuple[frozenset[tuple[str, str | Decimal]], ...]
    word_lows: tuple[int, ...]
    word_highs: tuple[int, ...]
    words: tuple[str, ...]


@lru_cache(maxsize=16)
def _passage(passage: str) -> _Passage:
    text = _normalized(passage)
    starts = _starts(text)
    found = _numerals(text)
    words = _words(text, found)
    return _Passage(text, _joined(text, starts), tuple(starts), tuple(low for low, _, _ in found), tuple(high for _, high, _ in found),
                    tuple(_keys(written, _value(written, claim=False)) for _, _, written in found), tuple(low for low, _, _ in words),
                    tuple(high for _, high, _ in words), tuple(word for _, _, word in words))


def _covered(passage: _Passage, joined: str, size: int) -> Iterator[tuple[frozenset[tuple[str, str | Decimal]], frozenset[str]]]:
    """For each of the first MAX_PLACES places where ``joined``, a quote of ``size`` whole characters, matches the passage:
    the keys of the passage's numerals and the passage's words that lie wholly inside the quote there. Neither numerals nor
    words overlap one another, so those of each that start at or after the quote's start and end at or before its end are a
    run of them."""
    index, count = passage.joined.find(joined), len(passage.starts)
    for _ in range(MAX_PLACES):
        if index < 0:
            return
        first = bisect_left(range(count), index, key=lambda position: passage.starts[position] + position)
        start = passage.starts[first]
        end = passage.starts[first + size] if first + size < count else len(passage.text)
        yield (frozenset().union(*passage.keys[bisect_left(passage.lows, start):bisect_right(passage.highs, end)]),
               frozenset(passage.words[bisect_left(passage.word_lows, start):bisect_right(passage.word_highs, end)]))
        index = passage.joined.find(joined, index + 1)


def _calculations(values: object) -> tuple[str, ...]:
    if type(values) not in (tuple, list) or len(values) > _LIMIT["calculations"]:
        raise QuoteError(f"calculations must be a tuple or list of at most {_LIMIT['calculations']} texts")
    return tuple(_checked(value, "calculation") for value in values)


def _at_a_place(keys: list[frozenset[tuple[str, str | Decimal]]], words: frozenset[str],
                places: list[tuple[frozenset[tuple[str, str | Decimal]], frozenset[str]]]) -> bool:
    """Whether at one of ``places`` the passage's numerals inside the quote support each of ``keys`` and its words there
    hold each of ``words``."""
    return any(all(item & inside for item in keys) and words <= covered for inside, covered in places)


def _supported(keys: list[frozenset[tuple[str, str | Decimal]]], words: frozenset[str],
               places: list[tuple[frozenset[tuple[str, str | Decimal]], frozenset[str]]], calculations: tuple[str, ...]) -> bool:
    """Whether the claim's numerals, as ``keys``, and its quantity-shaped words are supported: by the quote alone at one of
    ``places``, or by the calculations read so far and the quote at one place for the rest. Each calculation is read, in
    order, only when those before it and the quote do not support the claim."""
    if _at_a_place(keys, words, places):
        return True
    held_keys: set[tuple[str, str | Decimal]] = set()
    held_words: set[str] = set()
    for text in calculations:
        more_keys, more_words = _held(text)
        held_keys.update(more_keys)
        held_words.update(more_words)
        if _at_a_place([item for item in keys if item.isdisjoint(held_keys)], words - held_words, places):
            return True
    return False


def verify(quote: str, passage: str, claim: str = "", calculations: tuple[str, ...] | list[str] = ()) -> str:
    """One of RESULTS, as the module's docstring says: whether ``quote``, normalized, is a part of the normalized ``passage``
    of at least 12 whole characters; whether ``claim`` is unverifiable; and whether each numeral and each quantity-shaped
    word of ``claim`` is supported by one of ``calculations`` or by the passage inside the quote, at one place where the
    quote matches (one of the first 64) for all of them."""
    quote, passage, claim, calculations = _checked(quote, "quote"), _checked(passage, "passage"), _checked(claim, "claim"), _calculations(calculations)
    cited = _normalized(quote).strip(' "')
    starts = _starts(cited)
    if len(starts) < MIN_QUOTE:
        return TOO_SHORT
    joined, read = _joined(cited, starts), _passage(passage)
    if joined not in read.joined:
        return MISMATCH
    stated = _normalized(claim)
    found = _numerals(stated)
    if not _lettered().isdisjoint(claim) or _unverifiable(stated, found):
        return NUMBERS_MISSING
    keys = [_keys(written, _value(written, claim=True)) for _, _, written in found]
    words = _claim_words(stated, found)
    if not keys and not words or _supported(keys, words, list(_covered(read, joined, len(starts))), calculations):
        return VERIFIED
    return NUMBERS_MISSING
