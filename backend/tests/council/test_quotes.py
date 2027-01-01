"""Verified quotes (deliberation/quotes.py; IMPROVEMENT_PLAN 2.7; rd-3 acceptance 1): a labelled corpus with no false accept and
no false reject; Hypothesis properties of the normalization and of the numbers check, among them three independent oracles
that know the numbers they write: one writes amounts in digits in nine conventions; one writes them in English words, with
a scale word, with a "k", "m", "b", "bn" or "mn" suffix, directly or after a space, or with a CJK or Hangul scale
character; and one writes numbers in each form of its own list of the kinds the module reads. The lead's fail-closed
acceptance (rd-3 notes, 2026-12-19 04:25) is checked by a property whose tokens come from that acceptance's text and from
this module's own lists, not from quotes.py, with its guard; a property shows that a claim only adds conditions to its
quote; tables pin the catch-all, the rows of round 5's review and each known limit ADR 0025 names; a property checks the
words and characters the module makes unverifiable; and a table shows how numerals are read."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
from functools import lru_cache
import re
import sys
import unicodedata

from hypothesis import HealthCheck, example, given, settings, strategies as st
import pytest

from round_robin.deliberation.quotes import (LIMITS, MAX_PASSAGE, MIN_QUOTE, MISMATCH, NUMBERS_MISSING, QUOTATION_MARKS, RESULTS, TOO_SHORT, VERIFIED,
                                             QuoteError, numerals, verify)

from backend.tests.council.council_support import HOSTILE, UNSTORABLE_IDS, UNSTORABLE_VALUES, lookalikes
from backend.tests.council.quote_corpus import CORPUS, PASSAGES

PROPERTY = settings(max_examples=1500, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much])


def result(entry) -> str:
    passage, quote, claim, calculations, _ = entry
    return verify(quote, PASSAGES[passage], claim, tuple(PASSAGES[name] for name in calculations))


# --- The labelled corpus ----------------------------------------------------------------------------------------------


def test_the_corpus_holds_at_least_200_pairs_and_each_kind_the_plan_names():
    """At least 200 pairs, with each result, and with curly and straight quotes, no-break spaces, line breaks, ligatures,
    full-width digits, the rupee and naira signs, z with acute and s with comma below, claims with missing numbers and
    quotes under 12 characters; quotes with number words, a scale word, a "k" suffix and the CJK and Hangul scale
    characters for 10,000, each with a claim that a reader of digits alone would verify and that is missing; and, from
    round 4's review and the module's fail-closed rules, a missing claim of "a week" against "14 days", of "first-year"
    against "second-year", of "twenty-first" against "twenty-third", of "a single" location and "both" locations against
    three, of "A third" against "Half", of "USD 2" against "USD 2 M" and "USD 2MM", of "a few days" against "14 days",
    of "Tier II" against "Tier III", of "20%" against "USD 20", of "a printer" against three printers, and of "a few
    days" against "a few days"; and, from the lead's catch-all and round 5's review, a missing claim of "fourty",
    "twentyfive", "twenty_five", "manyfold", "octuple" and "zillions" against quotes that state other numbers, of a handle
    the quote does not hold, of "K12" against "K10", of "Warranty" and "months" against "12-month warranty", of a word that
    the quote cuts, of a word of the passage outside the quote, of "2 Millionen", "2 mld", "2 bill" and "2 Tsd." against
    "PLN 2", of "PLN 2" against "PLN 2 Millionen", and of a Roman numeral character."""
    assert len(CORPUS) >= 200
    assert set(Counter(entry[4] for entry in CORPUS)) == set(RESULTS)
    texts = "".join(PASSAGES[entry[0]] + entry[1] for entry in CORPUS)
    for character in ("\u201c", "\u2019", '"', "'", "\u00a0", "\n", "\ufb01", "\uff11", "\u20b9", "\u20a6", "\u017a", "\u0219"):
        assert character in texts, character
    assert any(entry[4] == NUMBERS_MISSING for entry in CORPUS) and any(entry[4] == TOO_SHORT for entry in CORPUS)
    missing = [(entry[1], entry[2]) for entry in CORPUS if entry[4] == NUMBERS_MISSING]
    for written, claim in (("two weeks", "ten days"), ("2 million", "USD 2"), ("15k", "USD 15 "), ("1.5\u4e07", "1.5 yen"), ("15\ub9cc", "15 won"),
                           ("14 days", "within a week"), ("second-year", "first-year"), ("twenty-third", "twenty-first"), ("three shop", "a single"),
                           ("three shop", "both"), ("Half of", "A third"), ("USD 2 M", "USD 2"), ("USD 2MM", "USD 2"), ("14 days", "a few days"),
                           ("Tier III", "Tier II"), ("USD 20", "20%"), ("three printers", "a printer"), ("a few days", "a few days"),
                           ("14 days", "fourty"), ("14 working days", "twentyfive"), ("14 working days", "twenty_five"), ("three shop", "manyfold"),
                           ("three printers", "octuple"), ("3 users", "zillions"), ("upfront 1,600.00 USD", "O2 costs"), ("K10", "K12"),
                           ("12-month warranty", "Warranty: 12 months"), ("gives fourty", "fourty"), ("manyfold, each", "fourty days"),
                           ("PLN 2 per seat", "2 Millionen"), ("PLN 2 per seat", "PLN 2 mld"), ("PLN 2 per seat", "USD 2 bill"),
                           ("PLN 2 per seat", "2 Tsd."), ("PLN 2 Millionen", "PLN 2"), ("Tier III", "Tier \u2162"), ("Tier \u2162", "Tier \u2162")):
        assert any(written in quote and claim in text for quote, text in missing), written


def test_the_corpus_has_no_false_accept_and_no_false_reject():
    """A false accept is a pair labelled other than verified that verifies; a false reject, one labelled verified that does
    not."""
    false_accepts = [index for index, entry in enumerate(CORPUS) if entry[4] != VERIFIED and result(entry) == VERIFIED]
    false_rejects = [index for index, entry in enumerate(CORPUS) if entry[4] == VERIFIED and result(entry) != VERIFIED]
    assert (false_accepts, false_rejects) == ([], [])


@pytest.mark.parametrize("entry", CORPUS, ids=[f"{index}-{entry[0]}-{entry[4]}" for index, entry in enumerate(CORPUS)])
def test_each_pair_of_the_corpus_gets_its_label(entry):
    assert result(entry) == entry[4]


# --- Properties -------------------------------------------------------------------------------------------------------

#: Whole characters a passage is built from: letters of several scripts, precomposed and with a combining mark, the fi and
#: fl ligatures, ASCII and full-width digits, currency signs, punctuation, CJK, a Hangul syllable and an emoji. None is a
#: space, a quotation mark, a dash or a format character.
SOLID = ("a", "b", "c", "d", "e", "f", "i", "l", "x", "y", "z", "A", "Q", "0", "1", "5", "7", "9", "\u00e9", "e\u0301", "\u0141", "\u017a",
         "z\u0301", "\u0219", "\u021b", "\u00fc", "u\u0308", "\ufb01", "\ufb02", "\uff11", "\uff15", "\u20b9", "\u20a6", "\u20ac", "$", "%", ".", ",", ":",
         ";", "(", ")", "/", "+", "\u4fdd", "\u8a3c", "\u6708", "\uac00", "\U0001F44D")
#: Some SOLID characters, each with another written form that NFKC makes the same: an accent precomposed or as a combining
#: mark, s and t with a comma below as a combining mark, a ligature's letters, an ASCII digit for a full-width one, and a
#: Hangul syllable's jamo.
EQUIVALENT = {"\u00e9": "e\u0301", "e\u0301": "\u00e9", "\u017a": "z\u0301", "z\u0301": "\u017a", "\u00fc": "u\u0308", "u\u0308": "\u00fc",
              "\u0219": "s\u0326", "\u021b": "t\u0326", "\ufb01": "fi", "\ufb02": "fl", "\uff11": "1", "\uff15": "5", "\uac00": "\u1100\u1161"}
WHITESPACE = (" ", "\u00a0", "\n", "\t", "\r\n", "\u202f", "\u3000", "  ", "\u2028")
QUOTE_MARKS = ('"', "'", "\u2018", "\u2019", "\u201c", "\u201d", "\u201e", "\u00ab", "\u00bb", "\u2039", "\u300c")
DASHES = ("-", "\u2010", "\u2011", "\u2013", "\u2014", "\u2212")
FORMAT = ("\u200b", "\u00ad", "\u2060", "\ufeff")
UNIT = st.one_of(st.sampled_from(SOLID), st.sampled_from(SOLID), st.sampled_from(SOLID), st.sampled_from(WHITESPACE), st.sampled_from(QUOTE_MARKS),
                 st.sampled_from(DASHES), st.sampled_from(FORMAT))


@st.composite
def cut_quotes(draw) -> tuple[str, str]:
    """A passage of SOLID, WHITESPACE, QUOTE_MARKS, DASHES and FORMAT units, and a perturbed copy of a part of it that
    holds at least 12 SOLID units: in the part, each WHITESPACE unit is replaced by a run of one to three of them, each
    quotation mark by one of QUOTE_MARKS, each dash by one of DASHES, each format character by one of FORMAT or by nothing,
    and each SOLID unit that EQUIVALENT gives another written form by that form or by itself."""
    units = draw(st.lists(UNIT, min_size=12, max_size=90))
    start = draw(st.integers(0, len(units) - 1))
    end = draw(st.integers(start + 1, len(units)))
    part = units[start:end]
    if sum(unit in SOLID for unit in part) < MIN_QUOTE:
        part = [*part, *draw(st.lists(st.sampled_from(SOLID), min_size=MIN_QUOTE, max_size=MIN_QUOTE))]
        units = [*units[:start], *part, *units[end:]]
    perturbed = []
    for unit in part:
        if unit in WHITESPACE:
            perturbed.append("".join(draw(st.lists(st.sampled_from(WHITESPACE), min_size=1, max_size=3))))
        elif unit in QUOTE_MARKS:
            perturbed.append(draw(st.sampled_from(QUOTE_MARKS)))
        elif unit in DASHES:
            perturbed.append(draw(st.sampled_from(DASHES)))
        elif unit in FORMAT:
            perturbed.append(draw(st.sampled_from(("", *FORMAT))))
        else:
            perturbed.append(EQUIVALENT[unit] if unit in EQUIVALENT and draw(st.booleans()) else unit)
    return "".join(units), "".join(perturbed)


@PROPERTY
@given(cut_quotes())
@example(("Supplier B\u2019s \u201cTagMaster\u201d costs USD 1,600.00", "Supplier B's \"TagMaster\" costs USD 1,600.00"))
@example(("Caf\u00e9\u00a0Ren\u00e9 serves cre\u0300me", "Cafe\u0301 Rene\u0301\nserves cr\u00e8me"))
def test_every_part_of_a_passage_with_12_or_more_solid_characters_verifies_after_its_spaces_quotation_marks_and_dashes_change(pair):
    passage, quote = pair
    assert verify(quote, passage) == VERIFIED


#: Whole characters whose marks no precomposed character holds, so NFKC keeps each mark after its base character, and
#: SOLID characters without those bases.
MARKED = ("q\u0303", "\u0915\u093e", "\u1ecd\u0301", "x\u0304\u0323", "\u0928\u094b\u0902")
PLAIN = tuple(unit for unit in SOLID if unit not in ("x",))


@st.composite
def cut_marks(draw) -> tuple[str, str]:
    """A passage of PLAIN and MARKED characters and spaces, and a part of it that ends with a MARKED character, with that
    character's marks left out: a quote that stops inside a whole character. No base character of MARKED stands alone in
    the passage."""
    unit = st.one_of(st.sampled_from(PLAIN), st.sampled_from(MARKED), st.sampled_from(WHITESPACE))
    before = draw(st.lists(unit, max_size=30))
    part = draw(st.lists(st.one_of(st.sampled_from(PLAIN), st.sampled_from(MARKED)), min_size=MIN_QUOTE, max_size=30))
    last = draw(st.sampled_from(MARKED))
    after = draw(st.lists(unit, max_size=30))
    return "".join([*before, *part, last, *after]), "".join([*part, last[0]])


@PROPERTY
@given(cut_marks())
@example(("Delivery in 7 \u0926\u093f\u0928\u094b\u0902 from order.", "Delivery in 7 \u0926\u093f\u0928"))
def test_a_quote_that_stops_inside_a_whole_character_does_not_verify(pair):
    passage, quote = pair
    assert verify(quote, passage) == MISMATCH


#: Characters a passage never holds in absent_quotes: their NFKC forms hold no letter or digit that PRESENT does.
ABSENT = ("n", "o", "p", "q", "r", "s", "t", "N", "R", "6", "8", "\u00f1", "\u0219", "\u017c", "\u0131", "\u4e2d", "\uac01")
PRESENT = ("a", "b", "c", "d", "e", "f", "0", "1", "2", "3", "\u00e9", "\u0141", "\u4fdd", "\uac00", ".", ",", "%", "(", ")")


@st.composite
def absent_quotes(draw) -> tuple[str, str]:
    """A passage of PRESENT characters, spaces, quotation marks, dashes and format characters, and a quote of the same kinds
    of characters that holds at least one ABSENT character: often a part of the passage with one of its characters
    replaced by an ABSENT one, otherwise any such text."""
    unit = st.one_of(st.sampled_from(PRESENT), st.sampled_from(PRESENT), st.sampled_from(WHITESPACE), st.sampled_from(QUOTE_MARKS),
                     st.sampled_from(DASHES), st.sampled_from(FORMAT))
    units = draw(st.lists(unit, min_size=12, max_size=80))
    if draw(st.booleans()):
        start = draw(st.integers(0, len(units) - 1))
        part = units[start:draw(st.integers(start + 1, len(units)))]
    else:
        part = draw(st.lists(unit, min_size=1, max_size=40))
    index = draw(st.integers(0, len(part) - 1))
    part[index] = draw(st.sampled_from(ABSENT))
    return "".join(units), "".join(part)


@PROPERTY
@given(absent_quotes())
@example(("Payment is due within 30 days", "Payment is due within 60 days"))
@example(("Caf\u00e9 Ren\u00e9 serves", "Cafe Rene serves"))
def test_no_quote_that_holds_a_character_absent_from_the_passage_verifies(pair):
    passage, quote = pair
    assert verify(quote, passage) in (MISMATCH, TOO_SHORT)


@PROPERTY
@given(st.integers(0, 10**12), st.integers(0, 99), st.integers(1, 10**6))
@example(1600, 0, 240)
@example(999, 5, 1)
def test_a_number_of_the_quote_verifies_grouped_or_not_and_a_missing_one_through_a_cited_calculation(amount, cents, other):
    """A number of the quote verifies in a claim with or without grouping and trailing zeros, and beside the handles O2 and
    E12, which the quote holds; a number the quote does not hold is missing until a cited calculation holds it. A handle in
    a claim is a quantity-shaped word, so a quote without it supports no claim that writes it."""
    value = Decimal(f"{amount}.{cents:02d}")
    quote = f"O2 (E12) USD {amount:,}.{cents:02d} upfront"
    passage = f"The quote is {quote} for the printer."
    for written in (f"{amount}.{cents:02d}", f"{amount:,}.{cents:02d}", format(value.normalize(), "f"), format(value.normalize(), ",f")):
        assert verify(quote, passage, f"O2 (E12) costs {written}") == VERIFIED
        assert verify(quote.removeprefix("O2 (E12) "), passage, f"O2 (E12) costs {written}") == NUMBERS_MISSING
    absent = format(value + other, "f")
    assert verify(quote, passage, f"O2 costs {absent}") == NUMBERS_MISSING
    assert verify(quote, passage, f"O2 costs {absent}", (f"C1 total {absent} USD",)) == VERIFIED


@PROPERTY
@given(st.integers(1, 10**9), st.integers(0, 99), st.data())
@example(1600, 50, None)
def test_a_quote_that_cuts_a_numeral_supports_no_number_of_it(amount, cents, data):
    """A quote cut anywhere inside the passage's numeral still verifies as a quote, but supports neither the whole number
    nor the part of it the quote shows; the quote that holds the whole numeral supports the whole number."""
    written = f"{amount:,}.{cents:02d}"
    passage = f"The setup fee is USD {written}, payable on delivery."
    whole = Decimal(f"{amount}.{cents:02d}")
    cut = data.draw(st.integers(1, len(written) - 1)) if data is not None else written.index(".")
    for quote, shown in ((f"The setup fee is USD {written[:cut]}", written[:cut]), (f"{written[cut:]}, payable on delivery.", written[cut:])):
        assert verify(quote, passage) == VERIFIED
        assert verify(quote, passage, f"the fee is {whole}") == NUMBERS_MISSING
        assert verify(quote, passage, f"the fee is {shown}") == NUMBERS_MISSING
    for claim in (f"the fee is {whole}", f"the fee is {written}"):
        assert verify(f"The setup fee is USD {written},", passage, claim) == VERIFIED


def test_the_numerals_inside_a_quote_are_read_at_its_first_64_places():
    """A quote that matches at more than 64 places is read for numerals at its first 64 only; and a numeral the quote cuts,
    the 19 that "the price is 1" stops inside, supports nothing at any place."""
    late = "the price is 19; " * 64 + "the price is 1; "
    assert verify("the price is 1", late, "the price is 1") == NUMBERS_MISSING
    early = "the price is 19; " * 63 + "the price is 1; "
    assert verify("the price is 1", early, "the price is 1") == VERIFIED
    for passage in (late, early):
        assert verify("the price is 1", passage, "the price is 19") == NUMBERS_MISSING
        assert verify("the price is 19", passage, "the price is 19") == VERIFIED


# --- An independent oracle for numerals --------------------------------------------------------------------------------

#: How a passage writes an amount, in nine conventions: its group mark, its decimal mark, whether it groups the Indian way
#: (the last three digits, then by twos) and whether it writes Arabic-Indic digits.
CONVENTIONS = {"en": (",", ".", False, False), "de": (".", ",", False, False), "in": (",", ".", True, False), "ch": ("'", ".", False, False),
               "ch2": ("\u2019", ".", False, False), "fr": ("\u202f", ",", False, False), "pl": ("\u00a0", ",", False, False),
               "sp": (" ", ",", False, False), "ar": ("\u066c", "\u066b", False, True)}
ARABIC_INDIC = str.maketrans("0123456789", "\u0660\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669")
ASCII_DIGITS = str.maketrans("\u0660\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669", "0123456789")
#: What may stand before an amount in a passage, and in a claim. No claim prefix ends with a handle letter (O, K, E, C or F),
#: so no prefix and amount form a handle; the numerals table below covers handles.
PASSAGE_PREFIXES = ("", "USD ", "USD", "EUR", "Rs", "K", "R", "N", "\u20b9", "\u20a6", "\u20ac ", "$")
CLAIM_PREFIXES = ("", "USD", "USD ", "EUR", "Rs", "R", "N", "ZMW", "\u20b9", "$")


def grouped(whole: str, mark: str, indian: bool) -> str:
    """The digits ``whole`` grouped with ``mark``: by threes, or the Indian way."""
    if indian and len(whole) > 3:
        head = whole[:-3]
        return mark.join([head[max(0, end - 2):end] for end in range(len(head), 0, -2)][::-1] + [whole[-3:]])
    return mark.join([whole[max(0, end - 3):end] for end in range(len(whole), 0, -3)][::-1])


@st.composite
def amounts(draw) -> tuple[str, str]:
    """The whole and decimal digits of an amount: up to 999, up to 10**9 or of 30 to 40 digits, with up to 3 decimals."""
    whole = draw(st.one_of(st.integers(0, 999), st.integers(1000, 10**9), st.integers(10**29, 10**40 - 1)))
    return str(whole), draw(st.text("0123456789", max_size=3))


@st.composite
def written_amounts(draw) -> tuple[str, str, str]:
    """An amount's whole and decimal digits, and how a passage writes it: in one of the conventions, grouped or not."""
    whole, decimals = draw(amounts())
    group, point, indian, arabic = CONVENTIONS[draw(st.sampled_from(sorted(CONVENTIONS)))]
    text = (grouped(whole, group, indian) if draw(st.booleans()) else whole) + (point + decimals if decimals else "")
    return whole, decimals, text.translate(ARABIC_INDIC) if arabic else text


def value(whole: str, decimals: str) -> Decimal:
    return Decimal(whole + ("." + decimals if decimals else ""))


def misreadings(whole: str, decimals: str, written: str) -> list[Decimal]:
    """Values a reader could wrongly take from an amount written as ``written``: each run of digits in it; each tail and
    each decimal split of its digits; its readings with "," or "." as the decimal mark and the other as a group mark; and
    the amount plus 1 and times 10."""
    digits, plain = whole + decimals, written.translate(ASCII_DIGITS)
    found = [Decimal(run) for run in re.findall("[0-9]+", plain)]
    found += [Decimal(digits[start:]) for start in range(1, len(digits))]
    found += [Decimal(digits[:cut] + "." + digits[cut:]) for cut in range(1, len(digits))]
    for group, point in ((",", "."), (".", ",")):
        reading = plain.replace(group, "").replace(point, ".")
        if re.fullmatch(r"[0-9]+(\.[0-9]+)?", reading):
            found.append(Decimal(reading))
    return [*found, value(whole, decimals) + 1, value(whole, decimals) * 10]


@settings(max_examples=4000, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much])
@given(written_amounts(), written_amounts(), st.sampled_from(PASSAGE_PREFIXES), st.sampled_from(PASSAGE_PREFIXES), st.sampled_from(CLAIM_PREFIXES),
       st.data())
@example(("1600", "", "1,600"), ("20", "", "20"), "USD", "USD", "USD", None)
@example(("2500", "", "2.500"), ("0", "", "0"), "", "", "", None)
@example(("100000", "", "1,00,000"), ("1250000", "", "12,50,000"), "\u20b9", "\u20b9", "\u20b9", None)
def test_no_claim_verifies_a_number_the_passage_does_not_write(first, second, first_prefix, second_prefix, claim_prefix, data):
    """The oracle: the passage writes two amounts whose values the generator knows, and the claim states one value a
    reader could wrongly take from them, after one of CLAIM_PREFIXES (nothing, or a currency code, sign or abbreviation). A
    verified claim states one of the two values, or writes a passage's amount as the passage writes it, after NFKC and with
    each digit written as its ASCII digit."""
    passage = f"The setup fee is {first_prefix}{first[2]} and the monthly fee is {second_prefix}{second[2]}, payable on delivery."
    pool = misreadings(*first) + misreadings(*second)
    claimed = data.draw(st.sampled_from(pool)) if data is not None else pool[-3]
    truths = {value(first[0], first[1]), value(second[0], second[1])}
    as_written = {unicodedata.normalize("NFKC", item[2]).translate(ASCII_DIGITS) for item in (first, second)}
    if verify(passage, passage, f"the fee is {claim_prefix}{claimed:f}") == VERIFIED:
        assert claimed in truths or f"{claimed:f}" in as_written


@PROPERTY
@given(written_amounts(), st.sampled_from(tuple(item for item in PASSAGE_PREFIXES if item != "K")))
def test_a_claim_that_writes_a_passage_numeral_as_the_passage_writes_it_verifies(amount, prefix):
    passage = f"The setup fee is {prefix}{amount[2]}, payable on delivery."
    assert verify(passage, passage, f"the fee is {amount[2]}") == VERIFIED


@PROPERTY
@given(st.integers(0, 10**12), st.text("0123456789", max_size=2), st.sampled_from(("en", "de", "in")), st.booleans())
@example(1600, "", "en", False)
@example(1600, "5", "de", True)
@example(100000, "50", "in", True)
def test_a_claim_of_the_value_of_a_numeral_that_reads_one_way_verifies_plain_or_grouped(whole, decimals, convention, grouping):
    """A passage numeral that reads one way: plain digits, or an amount with one or two decimals in the "," and ".", the
    "." and "," or the Indian convention, grouped or not. A claim of its value written plain or grouped by threes with ","
    verifies."""
    group, point, indian, _ = CONVENTIONS[convention]
    digits = grouped(str(whole), group, indian) if grouping and decimals else str(whole)
    passage = f"The setup fee is {digits + (point + decimals if decimals else '')}, payable on delivery."
    for claim in (f"{value(str(whole), decimals):f}", grouped(str(whole), ",", False) + ("." + decimals if decimals else "")):
        assert verify(passage, passage, f"the fee is {claim}") == VERIFIED, claim


# --- An independent oracle for amounts written in words or with a scale -------------------------------------------------

SMALL = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve", "thirteen", "fourteen",
         "fifteen", "sixteen", "seventeen", "eighteen", "nineteen")
TENS = {2: "twenty", 3: "thirty", 4: "forty", 5: "fifty", 6: "sixty", 7: "seventy", 8: "eighty", 9: "ninety"}
#: The scale of each group of three digits, from the highest.
GROUPS = ((10**9, "billion"), (10**6, "million"), (10**3, "thousand"), (1, ""))
#: The value of each word the speller writes, of each scale word and suffix, and of the CJK and Hangul scale characters the
#: generator writes.
WORD_VALUES = {**{word: Decimal(index) for index, word in enumerate(SMALL)}, **{word: Decimal(tens * 10) for tens, word in TENS.items()},
               "hundred": Decimal(100), "thousand": Decimal(1000), "million": Decimal(10**6), "billion": Decimal(10**9)}
SCALE_VALUES = {"hundred": 100, "thousand": 10**3, "million": 10**6, "billion": 10**9, "trillion": 10**12, "dozen": 12, "lakh": 10**5, "crore": 10**7}
SUFFIXES = {"k": 10**3, "K": 10**3, "m": 10**6, "M": 10**6, "b": 10**9, "B": 10**9, "bn": 10**9, "mn": 10**6}
CJK = {"\u767e": 100, "\u5343": 1000, "\u4e07": 10**4, "\u5104": 10**8, "\ubc31": 100, "\ucc9c": 1000, "\ub9cc": 10**4, "\uc5b5": 10**8}


def below_hundred(number: int, joiner: str) -> str:
    if number < 20:
        return SMALL[number]
    tens, ones = divmod(number, 10)
    return TENS[tens] + (joiner + SMALL[ones] if ones else "")


def below_thousand(number: int, joiner: str, british: bool) -> str:
    hundreds, rest = divmod(number, 100)
    parts = [SMALL[hundreds] + " hundred"] if hundreds else []
    if rest:
        parts.append(("and " if british and hundreds else "") + below_hundred(rest, joiner))
    return " ".join(parts)


def spelled(number: int, joiner: str = "-", british: bool = False, comma: bool = False) -> str:
    """``number`` (0 <= number < 10**12) in English words: each group of three digits with its scale word, the groups joined
    by a space or, with ``comma``, by ", "; the tens and the ones joined by ``joiner``; and, when ``british``, "and" after
    the hundreds."""
    if number == 0:
        return "zero"
    groups = []
    for scale, word in GROUPS:
        count, number = divmod(number, scale)
        if count:
            groups.append(below_thousand(count, joiner, british) + (" " + word if word else ""))
    return (", " if comma else " ").join(groups)


def group_values(number: int) -> list[Decimal]:
    """The value each group of three digits of ``number`` has on its own, with its scale: what a reader could take from the
    words of one group."""
    return [Decimal(number // scale % 1000 * scale) for scale, _ in GROUPS if number // scale % 1000]


def cased(text: str, case: str) -> str:
    return {"lower": text, "title": text[:1].upper() + text[1:], "upper": text.upper()}[case]


@st.composite
def worded_amounts(draw) -> tuple[Decimal, str, list[Decimal]]:
    """An amount's value; how a passage writes it, in English words (with or without "and" and commas, in any case), with
    "point" and its decimals in words, with "and a half" or as "half a" and a scale word, or in digits with a scale word,
    a suffix (directly or after a space) or a CJK or Hangul scale character after them; and values a reader could wrongly
    take from it."""
    form = draw(st.sampled_from(("words", "words", "point", "half", "scale", "suffix", "cjk")))
    if form == "words":
        number = draw(st.one_of(st.integers(0, 99), st.integers(100, 999_999), st.integers(10**6, 10**12 - 1)))
        text = spelled(number, draw(st.sampled_from(("-", " "))), draw(st.booleans()), draw(st.booleans()))
        pool = [WORD_VALUES[word] for word in re.split(r"[ ,-]+", text) if word in WORD_VALUES] + group_values(number)
        return Decimal(number), cased(text, draw(st.sampled_from(("lower", "title", "upper")))), pool + [Decimal(number) + 1, Decimal(number) * 10]
    if form == "point":
        whole, digits = draw(st.integers(0, 999)), draw(st.text("0123456789", min_size=1, max_size=2))
        scale, factor = draw(st.sampled_from((("", 1), (" thousand", 10**3), (" million", 10**6))))
        text = spelled(whole) + " point " + " ".join(SMALL[int(digit)] for digit in digits) + scale
        number = Decimal(f"{whole}.{digits}") * factor
        pool = [Decimal(whole), Decimal(digits), Decimal(digits) * factor, *(Decimal(int(digit)) for digit in digits)]
        return number, cased(text, draw(st.sampled_from(("lower", "title")))), pool + [number + 1]
    if form == "half":
        whole, joint = draw(st.integers(0, 999)), draw(st.sampled_from((" and a ", "-and-a-")))
        word = draw(st.sampled_from(sorted(SCALE_VALUES)))
        text, number, pool = draw(st.sampled_from(((spelled(whole) + joint + "half", Decimal(whole) + Decimal("0.5"), [Decimal(whole)]),
                                                   (str(whole) + joint + "half", Decimal(whole) + Decimal("0.5"), [Decimal(whole)]),
                                                   ("half a " + word, Decimal(SCALE_VALUES[word]) / 2, [Decimal(SCALE_VALUES[word])]))))
        return number, cased(text, draw(st.sampled_from(("lower", "title")))), pool + [number + 1, number * 2]
    digits = draw(st.one_of(st.integers(1, 999).map(str), st.sampled_from(("1.5", "2.25", "0.5"))))
    if form == "scale":
        word = draw(st.sampled_from(sorted(SCALE_VALUES)))
        text, factor = digits + draw(st.sampled_from(("", " ", "-"))) + word, SCALE_VALUES[word]
    elif form == "suffix":
        mark = draw(st.sampled_from(sorted(SUFFIXES)))
        text, factor = digits + draw(st.sampled_from(("", " "))) + mark, SUFFIXES[mark]
    else:
        mark = draw(st.sampled_from(sorted(CJK)))
        text, factor = digits + mark, CJK[mark]
    number = Decimal(digits) * factor
    return number, text, [Decimal(digits), Decimal(factor), number + 1]


def claims_of(number: Decimal, draw) -> str:
    """``number`` written in digits; or, when it is a whole number below 10**12, in words, and as "a" and its scale word
    when it is the value of one."""
    whole = number == number.to_integral_value() and 0 <= number < 10**12
    words = [word for word, scale in SCALE_VALUES.items() if scale == number]
    if whole and words and draw(st.booleans()):
        return "a " + draw(st.sampled_from(words))
    if whole and draw(st.booleans()):
        return cased(spelled(int(number), draw(st.sampled_from(("-", " "))), draw(st.booleans()), draw(st.booleans())),
                     draw(st.sampled_from(("lower", "title"))))
    return format(number.normalize(), "f") if whole else format(number, "f")


@settings(max_examples=3000, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much])
@given(worded_amounts(), worded_amounts(), st.data())
def test_no_claim_verifies_a_value_the_passage_does_not_state_in_words_or_with_a_scale(first, second, data):
    """The second oracle: the passage writes two amounts whose values the generator knows, each holding a word, a suffix or
    a scale character, and the claim states one value a reader could wrongly take from them, in digits or in words. A
    verified claim states one of the two values."""
    passage = f"Delivery takes {first[1]} days and the fee is {second[1]}, payable on delivery."
    claimed = data.draw(st.sampled_from(first[2] + second[2]))
    if verify(passage, passage, f"the fee is {claims_of(claimed, data.draw)}") == VERIFIED:
        assert claimed in {first[0], second[0]}


@PROPERTY
@given(worded_amounts(), st.sampled_from(("lower", "title", "upper")))
def test_a_claim_that_writes_a_worded_amount_as_the_passage_does_verifies(amount, case):
    """A claim that writes the passage's amount with the same characters, in lower case, with its first letter in upper
    case or in upper case, verifies."""
    passage = f"The fee is {amount[1]}, payable on delivery."
    assert verify(passage, passage, f"the fee is {cased(amount[1].lower(), case)}") == VERIFIED


@pytest.mark.parametrize("quote, passage, claim, restated", [
    ("takes 14 working days from payment", "Delivery to Lagos costs \u20a6150,000 and takes 14 working days from payment.", "Cobalt delivers in ten days",
     "Cobalt delivers in 14 days"),
    ("costs USD 1,600.00 upfront", "Supplier B's TagMaster subscription costs USD 1,600.00 upfront.", "B costs nine hundred dollars upfront",
     "B costs USD 1,600.00 upfront"),
    ("The warranty runs for 12 months", "The warranty runs for 12 months from delivery.", "the warranty runs for five years",
     "the warranty runs for 12 months"),
])
def test_a_number_written_in_words_needs_the_same_words_in_the_quote(quote, passage, claim, restated):
    """Round 3's review: each claim writes in words a number its quote does not hold, and is missing; the same claim with the
    quote's number, written as the quote writes it, verifies."""
    assert verify(quote, passage, claim) == NUMBERS_MISSING
    assert verify(quote, passage, restated) == VERIFIED


@pytest.mark.parametrize("passage, quote, claim, restated", [
    ("Cobalt delivers within 14 days of the order.", "Cobalt delivers within 14 days of the order", "Cobalt delivers within a week",
     "Cobalt delivers within 14 days"),
    ("The warranty runs for 6 months from delivery.", "The warranty runs for 6 months from delivery", "The warranty runs for a year",
     "The warranty runs for 6 months"),
    ("The second-year licence fee is USD 1,200 and support is included.", "licence fee is USD 1,200 and support is included",
     "The first-year licence fee is USD 1,200", "The licence fee is USD 1,200"),
    ("Installation is booked for the twenty-third of March.", "Installation is booked for the twenty-third of March",
     "Installation is booked for the twenty-first of March", "Installation is booked for the twenty-third of March"),
    ("Amber supports three shop locations on the standard plan.", "Amber supports three shop locations on the standard plan",
     "Amber supports a single shop location", "Amber supports three shop locations"),
    ("Half of the fee is due on signing and the rest on delivery.", "Half of the fee is due on signing", "A third of the fee is due on signing",
     "Half of the fee is due on signing"),
])
def test_round_4s_number_words_need_the_same_words_in_the_quote(passage, quote, claim, restated):
    """Round 4's review: each claim states with "a", an ordinal, a fraction or "single" a number its quote does not hold,
    and is missing; the same claim with the quote's number, written as the quote writes it, verifies."""
    assert verify(quote, passage, claim) == NUMBERS_MISSING
    assert verify(quote, passage, restated) == VERIFIED


@pytest.mark.parametrize("passage, claim, restated", [
    # Number words, ordinals and fractions.
    ("Delivery takes fourteen days from the order.", "Delivery takes ten days", "delivery takes fourteen days"),
    ("The second site pays the full fee.", "The first site pays the full fee", "the second site pays the full fee"),
    ("Two thirds of the fee is due on signing.", "Three quarters of the fee is due on signing", "two thirds of the fee is due on signing"),
    # Percentages, ranges, and k, m and bn after digits.
    ("A discount of USD 20 applies to the first order.", "A discount of 20% applies", "a discount of USD 20 applies"),
    ("A discount of 20 percent applies to the first order.", "A discount of 25% applies", "a discount of 20% applies"),
    ("Delivery takes 6-8 weeks from the order.", "Delivery takes 6-10 weeks", "delivery takes 6-8 weeks"),
    ("The contract is worth USD 2 in fees.", "The contract is worth USD 2 bn", "the contract is worth USD 2"),
    ("The contract is worth USD 2 bn in fees.", "The contract is worth USD 2", "the contract is worth USD 2 bn"),
    ("The setup fee is USD 15 in all.", "The setup fee is USD 15k", "the setup fee is USD 15"),
    ("The setup fee is USD 15 in all.", "The setup fee is USD 15 m", "the setup fee is USD 15"),
    # Roman numerals.
    ("Support is offered at Tier III on the standard plan.", "Support is offered at Tier IV", "support is offered at Tier III"),
    # Half, single, couple and dozen.
    ("Training takes 3 days on site.", "Training takes half a day", "training takes 3 days"),
    ("Amber supports two shop locations.", "Amber supports a single shop location", "Amber supports two shop locations"),
    ("The kit holds three printers.", "The kit holds a couple of printers", "the kit holds three printers"),
    ("The kit holds 12 rolls of labels.", "The kit holds a dozen rolls of labels", "the kit holds 12 rolls of labels"),
    # "a" and "an".
    ("The kit holds three printers.", "The kit holds a printer", "the kit holds three printers"),
    ("Support answers within two hours.", "Support answers within an hour", "support answers within two hours"),
])
def test_each_kind_of_number_the_fail_closed_note_names_needs_the_same_number_in_the_quote(passage, claim, restated):
    """The lead's fail-closed note names number words, ordinals, fractions, percentages, ranges, k, m and bn suffixes, Roman
    numerals, half, single, couple, dozen, few, several, "a" and "an": a claim that states a number in one of these forms
    that its quote does not hold is missing, and the claim restated with the quote's number verifies. "few" and "several"
    are in the next test."""
    quote = passage.rstrip(".")
    assert verify(quote, passage, claim) == NUMBERS_MISSING
    assert verify(quote, passage, restated) == VERIFIED


@pytest.mark.parametrize("passage, claim", [
    ("Cobalt delivers within a few days of the order.", "Cobalt delivers within a few days"),
    ("Cobalt delivers within 14 days of the order.", "Cobalt delivers within a few days"),
    ("Amber supports several shop locations on the standard plan.", "Amber supports several shop locations"),
    ("Amber supports three shop locations on the standard plan.", "Amber supports several shop locations"),
    ("Amber supports twenty-odd shop locations on the standard plan.", "Amber supports twenty-odd shop locations"),
    ("The warranty runs for \u5341\u4e8c months from delivery.", "The warranty runs for \u5341\u4e8c months"),
])
def test_a_claim_that_states_an_indefinite_number_or_a_cjk_numeral_is_never_verified(passage, claim):
    """A word that states an indefinite number, a number with a vague ending and a CJK numeral make a claim unverifiable:
    it is missing even when its quote, and a calculation it cites, hold the same words."""
    quote = passage.rstrip(".")
    assert verify(quote, passage, claim) == NUMBERS_MISSING
    assert verify(quote, passage, claim, (claim, passage)) == NUMBERS_MISSING


# --- A third independent oracle: numbers of each kind the module reads, compared as written --------------------------

ORDINAL_SMALL = ("zeroth", "first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth", "eleventh", "twelfth",
                 "thirteenth", "fourteenth", "fifteenth", "sixteenth", "seventeenth", "eighteenth", "nineteenth")
ORDINAL_TENS = {2: "twentieth", 3: "thirtieth", 4: "fortieth", 5: "fiftieth", 6: "sixtieth", 7: "seventieth", 8: "eightieth", 9: "ninetieth"}
TIME_UNITS = ("minute", "hour", "day", "night", "week", "fortnight", "month", "year", "decade")
MODIFIERS = ("", "working ", "full ", "calendar ", "extra ", "additional ", "full working ")
MULTIPLES = ("once", "twice", "thrice", "single", "dual", "double", "doubled", "doubles", "doubling", "triple", "tripled", "treble", "trebled",
             "quadruple", "quadrupled", "halve", "halved", "halving", "twofold", "two-fold", "threefold", "tenfold", "hundredfold", "10-fold", "3fold")
GROUPS_OF = ("pair", "pairs", "couple", "couples", "twin", "twins", "dozen", "two dozen", "three dozen")
QUANTIFIERS = ("no", "none", "nothing", "both", "either", "neither")
ROMAN_PARTS = ((1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"), (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"),
               (4, "IV"), (1, "I"))
#: What a passage may write after digits: letters, and a space and a scale abbreviation.
LETTERED = ("st", "nd", "rd", "th", "x", "kg", "MM", "s", "h", "k", "bn", "mln")
SPACED = ("k", "K", "m", "M", "b", "B", "bn", "mn", "mln", "MM", "Mio", "grand", "cr", "tn")
#: The number words this oracle writes, from its own lists: what a reader could take from part of a written form.
ORACLE_WORDS = {*SMALL, *TENS.values(), *ORDINAL_SMALL[1:], *(word + "s" for word in ORDINAL_SMALL[3:]), *ORDINAL_TENS.values(),
                *(word + "s" for word in ORDINAL_TENS.values()), "hundred", "hundreds", "thousand", "million", "dozen", "half", "halves", "quarter",
                "quarters", "nil", "nought", "naught", *MULTIPLES, *GROUPS_OF, *QUANTIFIERS, "a", "an"}


def cardinal(number: int, joiner: str = "-") -> str:
    if number < 20:
        return SMALL[number]
    if number < 100:
        tens, ones = divmod(number, 10)
        return TENS[tens] + (joiner + SMALL[ones] if ones else "")
    hundreds, rest = divmod(number, 100)
    return SMALL[hundreds] + " hundred" + (" and " + cardinal(rest, joiner) if rest else "")


def ordinal(number: int, joiner: str = "-") -> str:
    if number < 20:
        return ORDINAL_SMALL[number]
    tens, ones = divmod(number, 10)
    return ORDINAL_TENS[tens] if not ones else TENS[tens] + joiner + ORDINAL_SMALL[ones]


def roman(number: int) -> str:
    written = ""
    for size, letters in ROMAN_PARTS:
        count, number = divmod(number, size)
        written += letters * count
    return written


def article(modifier: str, unit: str) -> str:
    return "an" if (modifier or unit)[0] in "aeiou" or (modifier or unit).startswith("hour") else "a"


@st.composite
def number_forms(draw) -> str:
    """A number as a passage or a claim writes it, in one form of a kind of this oracle's list."""
    kind = draw(st.sampled_from(("count", "count", "position", "fraction", "multiple", "group", "quantifier", "duration", "roman", "percent", "lettered",
                                 "spaced")))
    number = draw(st.integers(1, 999))
    if kind == "count":
        return draw(st.sampled_from((str(number), cardinal(number), cardinal(number, " "), "0", "zero", "nil", "nought", "naught")))
    if kind == "position":
        place = number % 99 + 1
        tail = "th" if 10 <= place % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(place % 10, "th")
        return draw(st.sampled_from((ordinal(place), ordinal(place, " "), f"{place}{tail}", "the " + ordinal(place))))
    if kind == "fraction":
        denominator = draw(st.integers(2, 10))
        numerator = draw(st.integers(1, denominator - 1))
        name = {2: ("half", "halves"), 4: ("quarter", "quarters")}.get(denominator, (ORDINAL_SMALL[denominator], ORDINAL_SMALL[denominator] + "s"))
        whole = draw(st.sampled_from(("", "one and a ", "two and a ", "2 and a ")))
        return f"{whole}{name[0]}" if whole else f"{cardinal(numerator)} {name[0] if numerator == 1 else name[1]}"
    if kind in ("multiple", "group", "quantifier"):
        return draw(st.sampled_from({"multiple": MULTIPLES, "group": GROUPS_OF, "quantifier": QUANTIFIERS}[kind]))
    if kind == "duration":
        unit, modifier = draw(st.sampled_from(TIME_UNITS)), draw(st.sampled_from(MODIFIERS))
        return f"{article(modifier, unit)} {modifier}{unit}" + draw(st.sampled_from(("", " and a half")))
    if kind == "roman":
        written = roman(number * 4)
        return draw(st.sampled_from((written, written.lower()))) if len(written) > 1 else written
    if kind == "percent":
        return draw(st.sampled_from((f"{number}%", f"{number} %", f"{number} percent", f"{number} per cent", cardinal(number) + " percent")))
    if kind == "lettered":
        return f"{number}{draw(st.sampled_from(LETTERED))}"
    return f"{number} {draw(st.sampled_from(SPACED))}"


def form_misreadings(text: str) -> list[str]:
    """Numbers a reader could wrongly take from a written form: its proper parts, split at spaces and hyphens, made only of
    this oracle's number words and digit tokens; the digits of a token that holds letters or a sign after them; the parts of
    a Roman numeral, other than single letters in lower case (which the module's docstring says are not read); and a
    duration without its "and a half"."""
    tokens = text.replace("-", " ").split()
    numbered = [token.lower() in ORACLE_WORDS or any(character.isdigit() for character in token) for token in tokens]
    found = {" ".join(tokens[start:end]) for start in range(len(tokens)) for end in range(start + 1, len(tokens) + 1)
             if all(numbered[start:end]) and (start, end) != (0, len(tokens))}
    found.update(re.match(r"[0-9]+", token).group() for token in tokens if re.fullmatch(r"[0-9]+\D+", token))
    if re.fullmatch("[MDCLXVI]+|[mdclxvi]+", text):
        found.update(text[start:end] for start in range(len(text)) for end in range(start + 1, len(text) + 1)
                     if (start, end) != (0, len(text)) and (text.isupper() or end - start > 1))
    if text.endswith(" and a half") and text.startswith(("a ", "an ")):
        found.add(text[:-len(" and a half")])
    return sorted(found)


def as_written(text: str) -> str:
    """A number's written form, as this oracle compares two: in lower case, without a leading "the", and a percentage with no
    space before its sign and with "percent" and "per cent" written "%"."""
    text = re.sub(r" (?:percent|per cent)$", "%", text.lower().removeprefix("the "))
    return text.replace(" %", "%")


@settings(max_examples=4000, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much])
@given(number_forms(), number_forms(), number_forms(), st.data())
@example("twenty-third", "6", "twenty-first", None)
@example("14 days", "three", "a week", None)
@example("three", "half", "single", None)
@example("two thirds", "9", "third", None)
@example("III", "20 percent", "II", None)
@example("2MM", "both", "2", None)
@example("a full working day", "20%", "a day", None)
def test_no_claim_verifies_a_number_the_passage_does_not_write_as_it_does(first, second, other, data):
    """The third oracle: the passage states two numbers, each in one form of a kind this oracle's lists name; the claim
    states a part of one that a reader could take for a number, or another number in any of these forms. A verified claim
    writes one of the passage's numbers as the passage writes it, compared as as_written() says."""
    passage = f"The plan gives {first} units and support covers {second} units, payable on delivery."
    pool = [*form_misreadings(first), *form_misreadings(second), other]
    claimed = data.draw(st.sampled_from(pool)) if data is not None else other
    if verify(passage, passage, f"the plan gives {claimed} units") == VERIFIED:
        assert as_written(claimed) in {as_written(first), as_written(second)}, (claimed, first, second)


@PROPERTY
@given(number_forms(), st.sampled_from(("lower", "title", "upper")))
def test_a_claim_that_writes_a_number_as_the_passage_does_verifies(form, case):
    """The guard of the third oracle: a claim that writes the passage's number with the same characters, in lower case, with
    its first letter in upper case or in upper case, verifies."""
    passage = f"The plan gives {form} units, payable on delivery."
    assert verify(passage, passage, f"the plan gives {cased(form.lower(), case)} units") == VERIFIED


@settings(max_examples=1500, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow])
@given(st.sampled_from(TIME_UNITS + ("second", "quarter", "century")), st.sampled_from(TIME_UNITS + ("second", "quarter", "century")),
       st.sampled_from(MODIFIERS), st.integers(0, 12), st.sampled_from(("digits", "words", "article")), st.sampled_from(("lower", "title")))
def test_a_duration_claimed_with_a_or_an_needs_the_same_words_in_the_quote(unit, other, modifier, count, form, case):
    """The passage states a duration as a count in digits or words, or as "a" or "an" with a unit; a claim of "a" or "an",
    a modifier and a unit is missing unless the passage writes those same words."""
    if form == "article":
        stated, same = f"{article('', other)} {other}", other == unit and not modifier
    else:
        stated, same = f"{count if form == 'digits' else SMALL[count]} {other}{'s' if count != 1 else ''}", False
    passage = f"Cobalt delivers within {stated} of the order."
    claim = f"{article(modifier, unit)} {modifier}{unit}"
    claim = claim[:1].upper() + claim[1:] if case == "title" else claim
    assert verify(passage, passage, f"Cobalt delivers within {claim}") == (VERIFIED if same else NUMBERS_MISSING), (passage, claim)


#: The words that state an indefinite number, from the module's docstring, and the vague endings it names.
INDEFINITE = ("few", "fewer", "fewest", "several", "many", "numerous", "multiple", "various", "countless", "innumerable", "myriad", "umpteen", "handful",
              "plenty")
ENDINGS = ("ish", "-ish", "-odd", "-something", "-plus")


@lru_cache(maxsize=1)
def numeric_characters() -> tuple[str, ...]:
    """Each character whose NFKC form holds a character with a numeric value that is not a decimal digit, and no decimal
    digit, and which normalization does not remove: what no numeral of digits can hold."""
    return tuple(character for character in map(chr, range(sys.maxunicode + 1)) if unicodedata.category(character) not in ("Cc", "Cf", "Cs")
                 and any(part.isnumeric() and not part.isdecimal() for part in unicodedata.normalize("NFKC", character))
                 and not any(part.isdecimal() for part in unicodedata.normalize("NFKC", character)))


@settings(max_examples=1500, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow])
@given(st.sampled_from(("word", "ending", "character")), st.sampled_from(("lower", "title", "upper")), st.data())
@example("word", "lower", None)
def test_a_claim_that_holds_an_unverifiable_word_or_character_is_never_verified(kind, case, data):
    """The module's unverifiable words and characters, from its docstring: a claim that holds a word that states an
    indefinite number, a cardinal, a scale word or digits with a vague ending, or a character with a numeric value that is
    not a decimal digit, in any case, is never verified, even when its quote and a calculation it cites hold the same
    words. The lead's fail-closed acceptance is checked by the next properties, whose tokens do not come from quotes.py."""
    draw = data.draw if data is not None else (lambda strategy: "few")
    if kind == "word":
        token = cased(draw(st.sampled_from(INDEFINITE)), case)
    elif kind == "ending":
        stem = draw(st.one_of(st.sampled_from((*SMALL, *TENS.values(), *SCALE_VALUES)), st.integers(0, 10**6).map(str)))
        token = cased(stem + draw(st.sampled_from(ENDINGS)), case)
    else:
        token = draw(st.sampled_from(numeric_characters()))
    claim = f"the plan gives {token} units"
    passage = f"The plan gives {token} units, payable on delivery."
    assert verify(passage, passage, claim) == NUMBERS_MISSING
    assert verify(passage, passage, claim, (claim, passage)) == NUMBERS_MISSING


def test_the_numeric_characters_hold_the_cjk_numerals_and_no_character_normalization_makes_a_digit():
    characters = numeric_characters()
    assert {"\u4e00", "\u5341", "\u4e07", "\u3007", "\u96f6"} <= set(characters) and len(characters) > 500
    assert not {"\u00bd", "\u00b2", "\u2160", "\u2460"} & set(characters)


# --- The lead's fail-closed acceptance (rd-3 notes, 2026-12-19 04:25) ----------------------------------------------------

#: The catch-all's endings and vague words, copied from the lead's acceptance (master.json, rd-3's notes), not from quotes.py.
ACCEPTANCE_ENDINGS = ("teen", "ty", "th", "fold", "illion", "uple", "tuple")
ACCEPTANCE_VAGUE = ("few", "several", "many", "numerous", "multiple", "various", "handful", "umpteen", "myriad", "plenty")
#: A token of each kind of the acceptance's lexicon, written for this test, none of whose values is 14: digits in several
#: scripts, number words, scale words and abbreviations, ordinals, fractions, multiples, groups, the quantifiers of a
#: definite number, "a" or "an" with a unit of time, a Roman numeral and a percentage.
LEXICON = ("15", "1,600", "2.5", "\u0661\u0665", "\uff11\uff15", "two", "fifteen", "twenty-five", "a hundred", "3 million", "2 mln", "15k",
           "2 Millionen", "2 Tsd.", "first", "twenty-first", "fifteenth", "a third", "half", "quarter", "twice", "double", "tenfold", "single",
           "pair", "dozen", "both", "none", "no", "a week", "an hour", "a working day", "XII", "20%")
#: Words this test writes run together, and handles, each a word the catch-all names by its shape.
RUN_TOGETHER = ("twentyfive", "onehundred", "fourhundredtwenty", "TwentyFifth", "ninetynines", "O2", "K10", "E12", "C1", "F3")
LETTERS = st.text(st.sampled_from("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"), min_size=1, max_size=8)
#: The end of a word: an ending of the acceptance, alone or with "s" or "es" after it, or "ties".
WORD_ENDS = (*ACCEPTANCE_ENDINGS, *(ending + plural for ending in ACCEPTANCE_ENDINGS for plural in ("s", "es")), "ties")


def ended(letters: str, end: str, upper: bool) -> str:
    return (letters + end).upper() if upper else letters + end


#: A word of the catch-all's shapes that no quote below holds: letters and an ending, letters and a character of Unicode
#: category Nd, Nl or No, a word run together or a handle.
SHAPED = st.one_of(st.builds(ended, LETTERS, st.sampled_from(WORD_ENDS), st.booleans()),
                   st.builds(lambda head, digit, tail: head + digit + tail, LETTERS, st.characters(categories=("Nd", "Nl", "No")),
                             st.sampled_from(("", "a", "x"))),
                   st.sampled_from(RUN_TOGETHER))
LEAD = "Amber delivers the order within 14 days of payment."


@settings(max_examples=3000, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much])
@given(st.one_of(st.sampled_from(LEXICON), st.sampled_from(ACCEPTANCE_VAGUE), SHAPED))
@example("O2")
@example("fourty")
@example("zillion")
@example("twentyfive")
@example("2 Millionen")
def test_a_lexicon_or_quantity_shaped_token_the_quote_lacks_is_never_verified(token):
    """The lead's acceptance (4): a claim that holds a token of the lexicon or a quantity-shaped token that its quote does
    not support is not verified. The tokens come from the acceptance's text and this test's own lists; the quote states 14
    days, so a token whose normalized form writes 14 is skipped. Each token stands in a claim twice: in place of the
    quote's 14, and before the quote's words."""
    if "14" in unicodedata.normalize("NFKC", token):
        return
    for claim in (f"Amber delivers the order within {token} days of payment", f"{token} Amber delivers the order within 14 days of payment"):
        assert verify(LEAD[:-1], LEAD, claim) != VERIFIED, claim


@settings(max_examples=3000, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much])
@given(SHAPED.filter(lambda token: not any(character.isnumeric() and not character.isdecimal() for character in token)))
@example("fourty")
@example("Montenth")
@example("TY0")
def test_a_quantity_shaped_word_the_quote_holds_exactly_verifies(token):
    """The guard of the previous property: a claim that writes a shaped token as the quote does verifies. The vague words
    and the characters with a numeric value that are not decimal digits make a claim unverifiable (the module's docstring),
    so they are not drawn here."""
    passage = f"Amber delivers the order within 14 days of payment, {token} included."
    assert verify(passage[:-1], passage, f"Amber delivers within 14 days, {token} included") == VERIFIED, token


CLAIMS = ("", "the fee is 1,600", "fourty units", "O2 costs 20", "twentyfive", "a week", "within 14 days", "\u2160", "few", "Warranty: 12 months")


@settings(max_examples=3000, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow])
@given(st.text(min_size=8, max_size=40), st.booleans(), st.one_of(st.text(max_size=40), st.sampled_from(CLAIMS)),
       st.lists(st.one_of(st.text(max_size=30), st.sampled_from(CLAIMS)), max_size=3), st.text(max_size=60))
def test_a_claim_only_adds_conditions_to_its_quote(quote, inside, claim, calculations, other):
    """With a claim and calculations, verify() gives the result it gives for the quote alone, or numbers_missing where that
    is verified: a claim and its calculations make no quote count that would not count without them."""
    passage = f"xx {quote} yy" if inside else other
    try:
        found = verify(quote, passage, claim, calculations)
    except QuoteError:
        return
    alone = verify(quote, passage)
    assert found == alone or (found, alone) == (NUMBERS_MISSING, VERIFIED)


@pytest.mark.parametrize("token", ["fiveteen", "fourty", "fourtys", "fourties", "twentyfifth", "with", "warranty", "month", "months", "monthes",
                                   "manyfold", "manyfolds", "zillion", "zillions", "zilliones", "octuple", "octuples", "decuple", "tuple", "FOURTY", "Z\u0130LL\u0130ON",
                                   "z\u0131ll\u0131on", "twentyfive", "onehundred", "TwentyFive", "ninetynines", "O2", "K10", "E12", "C1", "F3",
                                   "twenty_five", "Tier_II", "_a"])
def test_each_kind_of_quantity_shaped_word_needs_the_same_word_in_the_quote(token):
    """Each ending of the catch-all, with "s", "es" and "ties", in any case as re.IGNORECASE compares letters; number words
    run together; each handle family; and a number word, a Roman numeral and "a" kept out of a numeral by an underscore.
    The claim is missing against a quote that states another number, and verifies against one that writes the same
    token."""
    other = "The plan gives 14 units on the standard tier."
    same = f"The plan gives {token} units on the standard tier."
    assert verify(other[:-1], other, f"the plan gives {token} units") == NUMBERS_MISSING
    assert verify(same[:-1], same, f"the plan gives {token} units") == VERIFIED


@pytest.mark.parametrize("passage, quote, claim, calculations, expected", [
    # Letter case must match: "Warranty" is not "warranty".
    ("The warranty runs 12 months.", "The warranty runs 12 months", "Warranty runs 12 months", (), NUMBERS_MISSING),
    ("The warranty runs 12 months.", "The warranty runs 12 months", "the warranty runs 12 months", (), VERIFIED),
    # "months" is not "month".
    ("The plan covers 12 month of use.", "The plan covers 12 month of use", "covers 12 months", (), NUMBERS_MISSING),
    # A word only a cited calculation holds.
    ("The plan gives 14 units on the standard tier.", "The plan gives 14 units", "the plan gives 14 units for fourty days", (), NUMBERS_MISSING),
    ("The plan gives 14 units on the standard tier.", "The plan gives 14 units", "the plan gives 14 units for fourty days", ("C1: fourty",),
     VERIFIED),
    # The "month" of "a month" in the quote, a word inside a numeral.
    ("The licence costs USD 20 a month in all.", "The licence costs USD 20 a month", "the licence costs USD 20 per month", (), VERIFIED),
    # A word of the passage outside the quote.
    ("Delivery takes fourty days. The plan gives 14 units.", "The plan gives 14 units", "the plan gives fourty units", (), NUMBERS_MISSING),
    # A word the quote cuts, at either end, supports nothing.
    ("The plan gives fourtyfold units in all.", "The plan gives fourty", "the plan gives fourty", (), NUMBERS_MISSING),
    ("The plan gives fourtyfold units in all.", "The plan gives fourty", "the plan gives fourtyfold", (), NUMBERS_MISSING),
    ("The plan gives fourtyfold units in all.", "The plan gives fourtyfold units", "the plan gives fourtyfold", (), VERIFIED),
    ("The plan gives fourtyfold units in all.", "tyfold units in all", "tyfold units", (), NUMBERS_MISSING),
    # A word at the quote's first or last character lies wholly inside it.
    ("Amber delivers within fourty days.", "Amber delivers within fourty", "Amber delivers within fourty", (), VERIFIED),
    ("x fourty days of trial.", "fourty days of trial", "fourty days", (), VERIFIED),
    # The quote's words are cut at its numerals' edges: "TY0" holds the words "TY" and "0".
    ("The plan gives TY0 units in all.", "The plan gives TY0 units", "the plan gives TY0 units", (), VERIFIED),
    ("The plan gives TY0 units in all.", "The plan gives TY0 units", "the plan gives TY units", (), VERIFIED),
    # The numerals and the words that no calculation supports need one place: here "0" lies inside the quote only at its
    # second place and "fourty" only at its first.
    ("x10 plan fourty; 0 plan fourtyfold.", "0 plan fourty", "0 plan fourty", (), NUMBERS_MISSING),
    ("x10 plan fourty; 0 plan fourtyfold.", "0 plan fourty", "0 plan", (), VERIFIED),
    ("x10 plan fourty; 0 plan fourtyfold.", "0 plan fourty", "plan fourty", (), VERIFIED),
    ("x10 plan fourty; 0 plan fourtyfold.", "0 plan fourty", "0 plan fourty", ("fourty",), VERIFIED),
])
def test_where_a_quantity_shaped_word_is_supported(passage, quote, claim, calculations, expected):
    """A quantity-shaped word needs the same word, letter case included, in a cited calculation or lying wholly inside the
    quote at the place whose numerals support the claim; the quote's words are read in the pieces its numerals cut it
    into."""
    assert verify(quote, passage, claim, calculations) == expected


def test_a_calculations_numerals_are_read_as_a_claims():
    """In a calculation, as in a claim, a numeral that reads two ways takes the first convention's reading: "1,600" is
    1600; a passage's "1,600" has no value."""
    passage = "The upfront fee is USD 1,600 for the printer."
    assert verify("The upfront fee is USD", passage, "the fee is 1600", ("C1 total 1,600 USD",)) == VERIFIED
    assert verify("The upfront fee is USD 1,600", passage, "the fee is 1600") == NUMBERS_MISSING


LAGOS = "Delivery to Lagos costs \u20a6150,000 and takes 14 working days from payment."
LAGOS_QUOTE = "takes 14 working days from payment"
USERS = "Amber supports 3 users on the standard plan."
WORTH = "The contract is worth PLN 2 per seat each month."
SUBSCRIPTION = "Supplier B's TagMaster subscription costs USD 1,600.00 upfront and USD 20.00 per month."
SUBSCRIPTION_QUOTE = "subscription costs USD 1,600.00 upfront and USD 20.00 per month"
INSTALLED = "Installation is completed by 15 March 2027 at the latest."


@pytest.mark.parametrize("quote, passage, claim, expected", [
    (LAGOS_QUOTE, LAGOS, "Cobalt delivers in a day", NUMBERS_MISSING), (LAGOS_QUOTE, LAGOS, "Cobalt delivers in 1 day", NUMBERS_MISSING),
    (LAGOS_QUOTE, LAGOS, "Cobalt delivers next-day", VERIFIED),  # a time word
    (LAGOS_QUOTE, LAGOS, "Cobalt delivers overnight", VERIFIED),  # a time word
    (LAGOS_QUOTE, LAGOS, "Cobalt delivers the same day", VERIFIED),  # a time word
    (LAGOS_QUOTE, LAGOS, "Cobalt delivers within hours", VERIFIED),  # a time word
    (LAGOS_QUOTE, LAGOS, "Cobalt delivers in twentyfive days", NUMBERS_MISSING),
    (LAGOS_QUOTE, LAGOS, "Cobalt liefert in zehn Tagen", VERIFIED),  # a number word of another language, alone
    (USERS[:-1], USERS, "Amber supports many users", NUMBERS_MISSING), (USERS[:-1], USERS, "Amber supports several users", NUMBERS_MISSING),
    (USERS[:-1], USERS, "Amber supports lots of users", VERIFIED),  # an amount word outside the indefinite list
    (USERS[:-1], USERS, "Amber supports tons of users", VERIFIED),  # an amount word outside the indefinite list
    (USERS[:-1], USERS, "Amber supports unlimited users", VERIFIED),  # an amount word outside the indefinite list
    (USERS[:-1], USERS, "Amber supports infinite users", VERIFIED),  # an amount word outside the indefinite list
    (USERS[:-1], USERS, "Amber supports zillions of users", NUMBERS_MISSING),
    (WORTH[:-1], WORTH, "The contract is worth 2 million", NUMBERS_MISSING), (WORTH[:-1], WORTH, "The contract is worth PLN 2 mln", NUMBERS_MISSING),
    (WORTH[:-1], WORTH, "The contract is worth USD 2 bn", NUMBERS_MISSING), (WORTH[:-1], WORTH, "The contract is worth 2 Millionen", NUMBERS_MISSING),
    (WORTH[:-1], WORTH, "The contract is worth PLN 2 mld", NUMBERS_MISSING), (WORTH[:-1], WORTH, "The contract is worth USD 2 bill", NUMBERS_MISSING),
    (WORTH[:-1], WORTH, "The contract is worth 2 Tsd. EUR", NUMBERS_MISSING),
    (SUBSCRIPTION_QUOTE, SUBSCRIPTION, "subscription costs nothing upfront", NUMBERS_MISSING),
    (SUBSCRIPTION_QUOTE, SUBSCRIPTION, "subscription costs USD 20.00 once a quarter", NUMBERS_MISSING),
    (SUBSCRIPTION_QUOTE, SUBSCRIPTION, "subscription costs USD 1,600.00 thousand upfront", NUMBERS_MISSING),
    (SUBSCRIPTION_QUOTE, SUBSCRIPTION, "subscription is free upfront", VERIFIED),  # a price of nothing
    (SUBSCRIPTION_QUOTE, SUBSCRIPTION, "subscription costs USD 20.00 quarterly", VERIFIED),  # a period word
    (SUBSCRIPTION_QUOTE, SUBSCRIPTION, "subscription costs USD 1,600.00 Tsd. upfront", NUMBERS_MISSING),
    (INSTALLED[:-1], INSTALLED, "Installation is completed by 2027-02-15", NUMBERS_MISSING),
    (INSTALLED[:-1], INSTALLED, "Installation is completed by 15 February 2027", VERIFIED),  # a month's name
    (INSTALLED[:-1], INSTALLED, "Installation is completed tomorrow", VERIFIED),  # a time word
    # The other words round 5's review names.
    (LAGOS_QUOTE, LAGOS, "Cobalt delivers in fourty days", NUMBERS_MISSING), (LAGOS_QUOTE, LAGOS, "Cobalt delivers on the twentyfifth", NUMBERS_MISSING),
    (LAGOS_QUOTE, LAGOS, "Cobalt entrega en diez d\u00edas", VERIFIED),  # a number word of another language, alone
    (LAGOS_QUOTE, LAGOS, "Cobalt delivers on Monday", VERIFIED),  # a weekday's name
    (USERS[:-1], USERS, "Amber supports loads of users", VERIFIED),  # an amount word outside the indefinite list
    (USERS[:-1], USERS, "Amber supports scores of users", VERIFIED),  # an amount word outside the indefinite list
    (SUBSCRIPTION_QUOTE, SUBSCRIPTION, "subscription costs zilch upfront", VERIFIED),  # a price of nothing
    (SUBSCRIPTION_QUOTE, SUBSCRIPTION, "subscription costs nada upfront", VERIFIED),  # a price of nothing
    (SUBSCRIPTION_QUOTE, SUBSCRIPTION, "subscription is billed biannually", VERIFIED),  # a period word
    *((WORTH[:-1], WORTH, f"The contract is worth PLN 2 {written}", NUMBERS_MISSING) for written in ("bil", "mill", "Md", "tys.", "\u043c\u043b\u043d")),
])
def test_the_rows_of_round_5s_review_give_the_results_adr_0025_states(quote, passage, claim, expected):
    """Round 5's review: each row of its table and each other word it names. A claim the quote contradicts that still
    verifies rests on a word ADR 0025's Known limits name, by the kind in the comment after the row; those are accepted,
    documented limits of the lead's acceptance (rd-3 notes, 2026-12-19 04:25), not correct results."""
    assert verify(quote, passage, claim) == expected


@pytest.mark.parametrize("quote, passage, claim, expected", [
    # Time and date words, and the names of months and weekdays.
    *((LAGOS_QUOTE, LAGOS, f"Cobalt delivers {words}", VERIFIED) for words in ("next-day", "overnight", "the same day", "within hours", "tomorrow")),
    (INSTALLED[:-1], INSTALLED, "Installation is completed by 15 February 2027", VERIFIED),
    ("Installation is booked on Friday", "Installation is booked on Friday.", "Installation is booked on Monday", VERIFIED),
    # Period words.
    (SUBSCRIPTION_QUOTE, SUBSCRIPTION, "subscription costs USD 20.00 quarterly", VERIFIED),
    (SUBSCRIPTION_QUOTE, SUBSCRIPTION, "subscription is billed biannually", VERIFIED),
    # Amount words outside the indefinite list.
    *((USERS[:-1], USERS, f"Amber supports {words} users", VERIFIED) for words in ("lots of", "tons of", "loads of", "scores of", "unlimited", "infinite", "all",
                                                                                  "every")),
    # A price of nothing.
    *((SUBSCRIPTION_QUOTE, SUBSCRIPTION, f"subscription costs {word} upfront", VERIFIED) for word in ("zilch", "nada")),
    (SUBSCRIPTION_QUOTE, SUBSCRIPTION, "subscription is free upfront", VERIFIED),
    # Number and scale words of other languages, alone or after digits but not among the abbreviations.
    (LAGOS_QUOTE, LAGOS, "Cobalt liefert in zehn Tagen", VERIFIED), (LAGOS_QUOTE, LAGOS, "Cobalt entrega en diez d\u00edas", VERIFIED),
    (WORTH[:-1], WORTH, "The contract is worth zwei Millionen", VERIFIED),
    ("The contract is worth PLN 2 Tausend in total", "The contract is worth PLN 2 Tausend in total.", "The contract is worth PLN 2 in total", VERIFIED),
    # Misspelt number words with none of the endings, other than number words run together.
    *((LAGOS_QUOTE, LAGOS, f"Cobalt delivers in {word} days", VERIFIED) for word in ("elevn", "tweny", "fourtyfive")),
    # A homoglyph: "one" with a Cyrillic "o".
    (LAGOS_QUOTE, LAGOS, "Cobalt delivers in \u043ene day", VERIFIED),
    ("Delivery takes \u043e\u0434\u0438\u043d day", "Delivery takes \u043e\u0434\u0438\u043d day.", "Delivery takes \u043ene day", VERIFIED),
    # Units.
    ("Delivery takes 14 days", "Delivery takes 14 days.", "Delivery takes 14 weeks", VERIFIED),
    ("It costs USD 20 per month", "It costs USD 20 per month.", "It costs USD 20 per year", VERIFIED),
    # Comparisons.
    *((LAGOS_QUOTE, LAGOS, f"Cobalt delivers in {words} 14 days", VERIFIED) for words in ("at least", "up to", "under")),
    # Signs and marks next to a numeral, on either side.
    *((f"Delivery takes {written} days", f"Delivery takes {written} days.", "Delivery takes 5 days", VERIFIED) for written in ("<5", "~5")),
    ("Amber supports 20+ users", "Amber supports 20+ users.", "Amber supports 20 users", VERIFIED),
    ("The monitor is 27\" wide", "The monitor is 27\" wide.", "The monitor is 27 wide", VERIFIED),
    ("The price changes by -20% next year", "The price changes by -20% next year.", "The price changes by 20% next year", VERIFIED),
    ("Amber supports x5 users", "Amber supports x5 users.", "Amber supports 5 users", VERIFIED),
    ("Delivery takes 5 days", "Delivery takes 5 days.", "Delivery takes <5 days", VERIFIED),
    # "a" or "an" with three or more words, or an underscore, before a unit.
    ("Delivery within a very short working day of payment", "Delivery within a very short working day of payment.",
     "Delivery within a very short working week of payment", VERIFIED),
    ("Cobalt delivers within a window of 14 days", "Cobalt delivers within a window of 14 days.", "Cobalt delivers within a_week", VERIFIED),
    # Roman numerals in mixed case.
    ("Support is offered at Tier IV on the plan", "Support is offered at Tier IV on the plan.", "Support is offered at Tier Xii", VERIFIED),
    # What a numeral refers to.
    ("Amber supports 3 printers and 5 users", "Amber supports 3 printers and 5 users.", "Amber supports 5 printers", VERIFIED),
    # On the passage side: a scale word in brackets, what follows a numeral, and parentheses.
    ("The contract is worth USD 2 (million) in total", "The contract is worth USD 2 (million) in total.", "The contract is worth USD 2 in total", VERIFIED),
    ("The licence costs USD 20 a month", "The licence costs USD 20 a month.", "The licence costs USD 20", VERIFIED),
    ("The credit note shows (1,600) USD for returns", "The credit note shows (1,600) USD for returns.", "The credit note shows 1,600 USD for returns",
     VERIFIED),
    # True claims the numerals rule refuses.
    ("costs USD 1,600 upfront", "It costs USD 1,600 upfront.", "it costs 1600", NUMBERS_MISSING),
    ("takes 6\u20138 weeks from order", "It takes 6\u20138 weeks from order.", "it takes 6 to 8 weeks", NUMBERS_MISSING),
    ("arrives in two weeks time", "It arrives in two weeks time.", "it arrives in 2 weeks", NUMBERS_MISSING),
    ("is worth 2 million in all", "It is worth 2 million in all.", "it is worth 2,000,000", NUMBERS_MISSING),
    ("delivered within 7 days", "It is delivered within 7 days.", "delivered within a week", NUMBERS_MISSING),
    ("delivered within one week", "It is delivered within one week.", "delivered within a week", NUMBERS_MISSING),
    ("costs USD 20.00 per month", "It costs USD 20.00 per month.", "it costs USD 20 a month", NUMBERS_MISSING),
    ("is booked for 21 March", "It is booked for 21 March.", "it is booked for the 21st", NUMBERS_MISSING),
    ("The setup fee is 15k", "The setup fee is 15k.", "the setup fee is 15 k", NUMBERS_MISSING),
    ("The parcel is 15 kg", "The parcel is 15 kg.", "the parcel is 15kg", NUMBERS_MISSING),
    ("The tax rate is 8.25%", "The tax rate is 8.25%.", "the tax rate is 8.250%", NUMBERS_MISSING),
    ("The kit holds three printers", "The kit holds three printers.", "the kit holds a printer", NUMBERS_MISSING),
    # True claims the catch-all refuses: a handle, another letter case, another form, a translation, common words with an
    # ending, and a Roman numeral character.
    ("costs USD 1,600.00 upfront", "It costs USD 1,600.00 upfront.", "O2 costs 1,600", NUMBERS_MISSING),
    ("The warranty runs 12 months", "The warranty runs 12 months.", "Warranty runs 12 months", NUMBERS_MISSING),
    ("covers a 12-month term", "It covers a 12-month term.", "covers a term of 12 months", NUMBERS_MISSING),
    ("\u4fdd\u8a3c\u671f\u9593\u306f\uff11\uff12\u304b\u6708\u3067\u3059\u3002", "\u4fdd\u8a3c\u671f\u9593\u306f\uff11\uff12\u304b\u6708\u3067\u3059\u3002",
     "warranty 12 months", NUMBERS_MISSING),
    ("Amber delivers within 14 days", "Amber delivers within 14 days.", "Amber delivers with 14 days notice", NUMBERS_MISSING),
    ("The deal costs USD 1,600", "The deal costs USD 1,600.", "The deal is worth USD 1,600", NUMBERS_MISSING),
    ("The order holds 14 items", "The order holds 14 items.", "the quantity is 14 items", NUMBERS_MISSING),
    ("Support is offered at Tier \u2162 on the plan", "Support is offered at Tier \u2162 on the plan.", "Support is offered at Tier \u2162", NUMBERS_MISSING),
])
def test_each_known_limit_adr_0025_names_behaves_as_it_says(quote, passage, claim, expected):
    """Each example of ADR 0025's Known limits. The verified rows are accepted, documented limits of the lead's acceptance
    (rd-3 notes, 2026-12-19 04:25): a claim whose quote contradicts it verifies because its amount rests on a word or mark
    the reader does not detect. The missing rows are true claims the numerals rule or the catch-all refuses. Neither kind
    is a correct result; both are what the ADR says the reader does."""
    assert verify(quote, passage, claim) == expected


@pytest.mark.parametrize("text, expected", [
    ("2 Tausend", (("2", Decimal(2)),)), ("15\u043a\u0433", (("15", Decimal(15)),)), ("15\u043c\u043b\u043d", (("15", Decimal(15)),)), ("Xii x", ()),
    ("<5 ~5 20+ x5", (("5", Decimal(5)), ("5", Decimal(5)), ("20", Decimal(20)), ("5", Decimal(5)))), ("2 m 15kg 4K", (("2 m", None), ("15kg", None), ("4k", None))),
    ("10\u2076 m\u00b2", (("106", Decimal(106)), ("2", Decimal(2)))), ("Rs.1,600", ((".1,600", None),)),
])
def test_the_numerals_adr_0025_names_are_read_as_it_says(text, expected):
    """The numerals() readings ADR 0025's Known limits state."""
    assert numerals(text) == expected


# --- Each rule ----------------------------------------------------------------------------------------------------------

def test_the_results_are_four():
    assert RESULTS == (VERIFIED, MISMATCH, TOO_SHORT, NUMBERS_MISSING) == ("verified", "mismatch", "too_short", "numbers_missing")


@pytest.mark.parametrize("quote, expected", [("abcdefghijk", TOO_SHORT), ("abcdefghijkl", VERIFIED), ('"""abcdefghijk"""', TOO_SHORT),
                                             ("a b c d e f ", TOO_SHORT), ("a b c d e f g", VERIFIED), ("e\u0301" * 11, TOO_SHORT),
                                             ("e\u0301" * 12, VERIFIED), ("\ufb01" * 6, VERIFIED)])
def test_the_length_counts_whole_characters_of_the_normalized_quote(quote, expected):
    """A base character and the marks after it count as one; a ligature counts as the letters NFKC makes of it; quotation
    marks and spaces at the quote's ends do not count."""
    passage = f"xx {unicodedata.normalize('NFKC', quote).strip(chr(34))} yy {quote}"
    assert verify(quote, passage) == expected
    assert MIN_QUOTE == 12


def test_each_whitespace_character_is_a_space():
    spaces = [chr(point) for point in range(sys.maxunicode + 1) if chr(point).isspace()]
    assert len(spaces) >= 25
    for space in spaces:
        assert verify(f"abcdef{space}ghijkl", "abcdef ghijkl") == VERIFIED, hex(ord(space))


def test_each_dash_is_a_hyphen_minus():
    dashes = [chr(point) for point in range(sys.maxunicode + 1) if unicodedata.category(chr(point)) == "Pd"] + ["\u2212", "\u207b", "\u208b"]
    assert len(dashes) >= 25
    for dash in dashes:
        assert verify(f"abcdef{dash}ghijkl", "abcdef-ghijkl") == VERIFIED, hex(ord(dash))


def test_each_quotation_mark_is_one_straight_double_quote_and_a_run_is_one():
    assert len(QUOTATION_MARKS) == 30 and len(set(QUOTATION_MARKS)) == 30
    for mark in QUOTATION_MARKS:
        assert any(word in unicodedata.name(mark) for word in ("QUOTATION MARK", "APOSTROPHE", "CORNER BRACKET")), hex(ord(mark))
        assert verify(f"abc{mark}def{mark}ghijkl", 'abc"def"ghijkl') == VERIFIED, hex(ord(mark))
        assert verify(f"abc{mark}{mark}def ghijkl", "abc'def ghijkl") == VERIFIED, hex(ord(mark))


def test_format_and_control_characters_are_removed():
    removed = [chr(point) for point in range(sys.maxunicode + 1)
               if unicodedata.category(chr(point)) == "Cf" or unicodedata.category(chr(point)) == "Cc" and not chr(point).isspace()]
    removed = [character for character in removed if character != "\x00"]
    assert len(removed) >= 150
    for character in removed:
        assert verify(f"abcdef{character}ghijkl", "abcdefghijkl") == VERIFIED, hex(ord(character))
        assert verify("abcdefghijkl", f"xx abcdef{character}ghijkl yy") == VERIFIED, hex(ord(character))


@pytest.mark.parametrize("quote, passage", [("The Final Invoice", "The final invoice"), ("Lodz is the city", "\u0141odz is the city"),
                                            ("the cafe serves food", "the caf\u00e9 serves food"), ("Bucure\u015fti office", "Bucure\u0219ti office"),
                                            ("one two three four", "one-two three four"),
                                            ("payment in 30 days", "payment in 3O days")])
def test_case_accents_letters_and_the_presence_of_a_space_are_kept(quote, passage):
    assert verify(quote, passage) == MISMATCH


@pytest.mark.parametrize("text, expected", [
    # A value: one reading.
    ("1600", [("1600", "1600")]), ("1,600.00", [("1,600.00", "1600")]), ("1.600,00", [("1.600,00", "1600")]), ("2,5", [("2,5", "2.5")]),
    ("12,99", [("12,99", "12.99")]), ("0,600", [("0,600", "0.6")]), ("1.600.000", [("1.600.000", "1600000")]),
    ("1,600,000", [("1,600,000", "1600000")]), ("1,00,000", [("1,00,000", "100000")]), ("\u20b912,50,000", [("12,50,000", "1250000")]),
    ("1,00,000.50", [("1,00,000.50", "100000.50")]), ("0.5", [("0.5", "0.5")]),
    # Two readings: a claim takes the first convention's. A "." after the last digit is not part of the numeral.
    ("1,600", [("1,600", "1600")]), ("2.500", [("2.500", "2.5")]), ("45,000", [("45,000", "45000")]), ("1,500", [("1,500", "1500")]),
    ("600.500", [("600.500", "600.5")]), ("costs 1,600.", [("1,600", "1600")]),
    # No reading: a whole part that begins with 0, a mark before the first digit, marks that no convention fits, and a
    # character other than a digit, "." or ",".
    ("0100", [("0100", None)]), ("00.5", [("00.5", None)]), (".50", [(".50", None)]), ("USD .50", [(".50", None)]),
    ("Rs.1,600", [(".1,600", None)]), ("15.12.2026", [("15.12.2026", None)]), ("1,2,3", [("1,2,3", None)]), ("1,5.3", [("1,5.3", None)]),
    ("1.600,00.5", [("1.600,00.5", None)]), ("1,2,345", [("1,2,345", None)]), ("123,45,678", [("123,45,678", None)]),
    ("1,000,00,000", [("1,000,00,000", None)]), ("1 200", [("1 200", None)]), ("1\u00a0200 z\u0142", [("1 200", None)]),
    ("1\u202f600,00 \u20ac", [("1 600,00", None)]), ("10 000 000", [("10 000 000", None)]), ("CHF 1'600.00", [('1"600.00', None)]),
    ("1\u2019600.00", [('1"600.00', None)]), ("6\u20138 weeks", [("6-8", None)]), ("1/2", [("1/2", None)]), ("\u00bd", [("1\u20442", None)]),
    ("9:30", [("9:30", None)]), ("12h30", [("12h30", None)]), ("1.5e3", [("1.5e3", None)]), ("1.5E-3", [("1.5e-3", None)]),
    ("v2.1.3", [("2.1.3", None)]), ("2026\u5e7412\u670815\u65e5", [("2026\u5e7412\u670815", None)]),
    ("\u0661\u066c\u0666\u0660\u0660", [("1\u066c600", None)]), ("+1 555 0100", [("1 555", None), ("0100", None)]),
    # A space joins only runs of three digits to a first run of one to three, before any other character joins it.
    ("2026 12", [("2026", "2026"), ("12", "12")]), ("450.00 900.00", [("450.00", "450"), ("900.00", "900")]),
    ("1,234 567", [("1,234", "1234"), ("567", "567")]),
    # Digits in other scripts, and digits written against letters.
    ("\u0663\u0660\u0660", [("300", "300")]), ("\uff13\uff10\uff10", [("300", "300")]), ("\u0661,\u0666\u0660\u0660", [("1,600", "1600")]),
    ("USD1,700", [("1,700", "1700")]), ("EUR1.700,00", [("1.700,00", "1700")]), ("K150", [("150", "150")]), ("K1,500", [("1,500", "1500")]),
    ("\u4fdd\u8a3c12\u304b\u6708", [("12", "12")]), ("quote_2 a1", [("2", "2"), ("1", "1")]),
    # Handles are not read, as whole tokens only.
    ("O2 E12 C40 K12 F3 (E2) E12's O1-O2 E150 K10 F999", []), ("O2 600", [("600", "600")]), ("E12 1 600", [("1 600", None)]),
    ("O9 K13 E151 C41 F1000 E0", [("9", "9"), ("13", "13"), ("151", "151"), ("41", "41"), ("1000", "1000"), ("0", "0")]),
    ("e12", [("12", "12")]), ("E12a", [("12a", None)]), ("E151", [("151", "151")]), ("E12,500", [("12,500", "12500")]),
    ("E12-14", [("12-14", None)]),
    # A sign before a numeral is not part of it, and NFKC writes superscript digits as digits.
    ("-5 and +5", [("5", "5"), ("5", "5")]), ("10\u2076", [("106", "106")]), ("m\u00b2", [("2", "2")]), ("", []),
    # Numbers written in words: one numeral for each run of joined number words, written in lower case, with no value.
    ("Two", [("two", None)]), ("two hundred and fifty", [("two hundred and fifty", None)]), ("Twenty-Five days", [("twenty-five", None)]),
    ("TWENTY FIVE", [("twenty five", None)]), ("one point five million", [("one point five million", None)]), ("twenty, five", [("twenty, five", None)]),
    ("one million, two hundred thousand", [("one million, two hundred thousand", None)]), ("two and a half", [("two and a half", None)]),
    ("two-and-a-half", [("two-and-a-half", None)]), ("half a million", [("half a million", None)]), ("a dozen and a half", [("a", None), ("dozen and a half", None)]),
    ("nineteen ninety-nine", [("nineteen ninety-nine", None)]), ("hundreds of units", [("hundreds", None)]), ("a dozen", [("a", None), ("dozen", None)]),
    ("Once installed, it runs twice or thrice a day", [("once", None), ("twice", None), ("thrice a day", None)]), ("one-time fee", [("one", None)]),
    ("no-one", [("no-one", None)]), ("half-day", [("half", None)]), ("half an hour", [("half an hour", None)]), ("twice a year", [("twice a year", None)]),
    ("one hundred a day", [("one hundred a day", None)]), ("two halves", [("two halves", None)]),
    ("TH\u0130RTY th\u0131rty", [("thi\u0307rty th\u0131rty", None)]),
    # A number word is read only with no alphanumeric character or underscore next to it; letters after digits are part of
    # their numeral.
    ("2one", [("2one", None)]), ("_one", []), ("one_", []), ("phone someone often", []), ("ones tenth", [("ones tenth", None)]),
    # Each kind of number word: cardinals and their plurals, ordinals, fractions, multiples, groups and quantifiers.
    ("zero nil nought naught", [("zero nil nought naught", None)]), ("zeros, ones, sixes, tens and twenties", [("zeros, ones, sixes, tens and twenties", None)]),
    ("first", [("first", None)]), ("Twenty-First", [("twenty-first", None)]), ("twenty first", [("twenty first", None)]),
    ("one hundred and first", [("one hundred and first", None)]), ("the first two years", [("first two", None)]), ("hundredth", [("hundredth", None)]),
    ("the second-year fee", [("second", None)]), ("twenty-third", [("twenty-third", None)]), ("a third of the price", [("a", None), ("third", None)]),
    ("two thirds", [("two thirds", None)]), ("two and a quarter", [("two and a quarter", None)]), ("three quarters", [("three quarters", None)]),
    ("one and a third", [("one and a third", None)]), ("two-thirds", [("two-thirds", None)]), ("tenths", [("tenths", None)]),
    ("single", [("single", None)]), ("sole lone dual", [("sole lone dual", None)]), ("doubled and tripling", [("doubled and tripling", None)]),
    ("treble quadruples", [("treble quadruples", None)]), ("halve halved halving", [("halve halved halving", None)]), ("twofold", [("twofold", None)]),
    ("ten-fold", [("ten-fold", None)]), ("hundredfold", [("hundredfold", None)]), ("a pair of printers", [("a", None), ("pair", None)]),
    ("a couple of days", [("a", None), ("couple", None)]), ("twin twins couples", [("twin twins couples", None)]), ("no", [("no", None)]),
    ("None", [("none", None)]), ("nothing", [("nothing", None)]), ("both", [("both", None)]), ("either or neither", [("either", None), ("neither", None)]),
    ("single sign-on", [("single", None)]), ("no later than", [("no", None)]), ("one", [("one", None)]), ("second", [("second", None)]),
    # "a" or "an" with a unit of time, with at most two words between them, is one number word; elsewhere, other than in a
    # join, a numeral of its own.
    ("within a week", [("a week", None)]), ("A Week", [("a week", None)]), ("an hour", [("an hour", None)]), ("a working day", [("a working day", None)]),
    ("an extra month", [("an extra month", None)]), ("a full working day", [("a full working day", None)]), ("a second year", [("a second year", None)]),
    ("a fortnight", [("a fortnight", None)]), ("a decade", [("a decade", None)]), ("a century", [("a century", None)]), ("a night", [("a night", None)]),
    ("a second", [("a second", None)]), ("a quarter", [("a quarter", None)]), ("a minute", [("a minute", None)]), ("a day-to-day basis", [("a day", None)]),
    ("a single day", [("a single day", None)]), ("a twenty-four month warranty", [("a twenty-four month", None)]),
    ("a 12-month warranty", [("a", None), ("12", "12")]), ("a few days", [("a", None)]), ("a printer", [("a", None)]), ("an", [("an", None)]),
    ("USD 20 a month", [("20", "20"), ("a month", None)]), ("a year and a half", [("a year and a half", None)]), ("once a month", [("once a month", None)]),
    ("2 million a year", [("2 million a year", None)]), ("a weekly fee", [("a", None)]), ("USD 300 a quarter", [("300", "300"), ("a quarter", None)]),
    ("a printer for three months a year", [("a", None), ("three", None), ("a year", None)]),
    # Roman numerals: in capitals, or of at least two letters in lower case, in standard form.
    ("I", [("i", None)]), ("XII", [("xii", None)]), ("MM", [("mm", None)]), ("MMMCMXCIX", [("mmmcmxcix", None)]), ("xii", [("xii", None)]),
    ("iv", [("iv", None)]), ("cm", [("cm", None)]), ("Tier-II", [("ii", None)]), ("II-III", [("ii", None), ("iii", None)]),
    ("Mix i x c IIII VX IC MMMM LCD XXL", []),
    # Percentages: the sign, or "percent" or "per cent", is part of the numeral, written with "%" directly after it.
    ("19 %", [("19%", None)]), ("19 percent", [("19%", None)]), ("19%", [("19%", None)]), ("19 Per Cent", [("19%", None)]), ("1,500 %", [("1,500%", None)]),
    ("8.25% tax", [("8.25%", None)]), ("twenty percent", [("twenty%", None)]), ("2\u2030", [("2\u2030", None)]), ("-20%", [("20%", None)]),
    ("15%-20%", [("15%", None), ("20%", None)]),
    # A sign, a mark or letters before a numeral's digits are not part of it.
    ("-5 +5 ~5 <5 5\u00d7 \u00d75 x5 USD5", [("5", "5")] * 8),
    # A scale word, a suffix, letters or a scale character after digits: one numeral, with no value.
    ("2 million", [("2 million", None)]), ("2million", [("2million", None)]), ("2-million", [("2-million", None)]), ("1.5 billion", [("1.5 billion", None)]),
    ("3 dozen eggs", [("3 dozen", None)]), ("2 Million Dollar Plan", [("2 million", None)]), ("2 hundred and fifty", [("2 hundred and fifty", None)]),
    ("2 and a half", [("2 and a half", None)]), ("2 thirds", [("2 thirds", None)]), ("2 and a quarter", [("2 and a quarter", None)]),
    ("USD 2 million and 5 thousand", [("2 million", None), ("5 thousand", None)]),
    ("1 200 million", [("1 200 million", None)]), ("USD 1.5 bn", [("1.5 bn", None)]), ("3mn and 2 mn", [("3mn", None), ("2 mn", None)]),
    ("\u20b91.5 lakh", [("1.5 lakh", None)]), ("2 crores", [("2 crores", None)]), ("15k", [("15k", None)]), ("15K", [("15k", None)]),
    ("1.5bn", [("1.5bn", None)]), ("2m", [("2m", None)]), ("5B", [("5b", None)]), ("15k-20k", [("15k-20k", None)]), ("1 500k", [("1 500k", None)]),
    ("10-15k", [("10-15k", None)]), ("15k3", [("15k3", None)]), ("100m", [("100m", None)]), ("21st", [("21st", None)]), ("2nd", [("2nd", None)]),
    ("3rd-party", [("3rd", None)]), ("12th-15th", [("12th-15th", None)]), ("1st-year", [("1st", None)]), ("1990s", [("1990s", None)]),
    ("2MM", [("2mm", None)]), ("15kg", [("15kg", None)]), ("24h", [("24h", None)]), ("5MB", [("5mb", None)]), ("3x", [("3x", None)]),
    ("12ab30", [("12ab30", None)]), ("10-fold", [("10-fold", None)]), ("10-Fold", [("10-fold", None)]), ("1700USD", [("1700usd", None)]),
    ("15 k", [("15 k", None)]), ("USD 2 M", [("2 m", None)]), ("2 m long", [("2 m", None)]), ("1 b", [("1 b", None)]), ("Plan 2 B", [("2 b", None)]),
    ("2 mln", [("2 mln", None)]), ("1,5 mln", [("1,5 mln", None)]), ("2 Mio.", [("2 mio", None)]), ("2 MM", [("2 mm", None)]), ("2 grand", [("2 grand", None)]),
    ("\u20b92 Cr", [("2 cr", None)]), ("2 tn", [("2 tn", None)]), ("2 mrd", [("2 mrd", None)]), ("2 bln", [("2 bln", None)]), ("2 lacs", [("2 lacs", None)]),
    ("2 thou", [("2 thou", None)]), ("2 mil", [("2 mil", None)]), ("2 t", [("2 t", None)]),
    ("15\u4e07\u5186", [("15\u4e07", None)]),
    ("1.5\u842c", [("1.5\u842c", None)]), ("3\u5343\u5186", [("3\u5343", None)]), ("2\u5104", [("2\u5104", None)]), ("15\ub9cc\uc6d0", [("15\ub9cc", None)]),
    ("3\ucc9c\uc6d0", [("3\ucc9c", None)]), ("1\u4e075\u5343", [("1\u4e075\u5343", None)]),
    # A unit after a space, and letters other than ASCII letters after digits, are not part of the numeral.
    ("15 kg", [("15", "15")]), ("5 minutes", [("5", "5")]), ("120,000\uc6d0", [("120,000", "120000")]), ("14\uc77c", [("14", "14")]),
    # Words that are not read. The numerals of phrases a claim cannot be verified with: what verify() reads besides them.
    ("all each every some any more most free unlimited lifetime next-day overnight daily monthly quarterly annual biweekly firstly secondary doubly "
     "score gross zehn Millionen Mio. mln grand at least up to over days times kg", []),
    ("few several many twentyish", []), ("twenty-odd", [("twenty", None)]), ("20-odd", [("20", "20")]), ("\u5341\u4e8c", []), ("\u4e07", []),
])
def test_numerals_are_read_as_the_module_says(text, expected):
    """numerals() reads a claim: each numeral's written form, each digit as its ASCII digit, and its value."""
    found = numerals(text)
    assert [written for written, _ in found] == [written for written, _ in expected]
    assert [number for _, number in found] == [None if wanted is None else Decimal(wanted) for _, wanted in expected]


#: The scale words of the module's docstring and their plurals, and its number words other than "a" or "an" with a unit,
#: listed here from that text.
SCALE_WORDS = tuple(word + plural for word in ("hundred", "thousand", "million", "billion", "trillion", "dozen", "lakh", "crore") for plural in ("", "s"))
CARDINALS = (*SMALL, "nil", "nought", "naught", *TENS.values())
NUMBER_WORDS = (*CARDINALS, "zeros", "ones", "twos", "threes", "fours", "fives", "sixes", "sevens", "eights", "nines", "tens", "elevens", "twelves",
                "thirteens", "fourteens", "fifteens", "sixteens", "seventeens", "eighteens", "nineteens", "twenties", "thirties", "forties", "fifties",
                "sixties", "seventies", "eighties", "nineties", *SCALE_WORDS, *ORDINAL_SMALL[1:], *ORDINAL_TENS.values(), "hundredth", "thousandth",
                "millionth", "billionth", "trillionth", "half", "halves", "quarter", "quarters",
                *(word + "s" for word in (*ORDINAL_SMALL[3:], *ORDINAL_TENS.values(), "hundredth", "thousandth", "millionth", "billionth", "trillionth")),
                "once", "twice", "thrice", "single", "sole", "lone", "dual", "double", "doubles", "doubled", "doubling", "triple", "triples", "tripled", "tripling",
                "treble", "trebles", "trebled", "trebling", "quadruple", "quadruples", "quadrupled", "quadrupling", "halve", "halved", "halving",
                *(word + tail for word in (*CARDINALS, *SCALE_WORDS[::2]) for tail in ("fold", "-fold")), "pair", "pairs", "couple", "couples", "twin",
                "twins", "no", "none", "nothing", "both", "either", "neither")
UNITS = ("second", "minute", "hour", "day", "night", "week", "fortnight", "month", "quarter", "year", "decade", "century")


@pytest.mark.parametrize("word", NUMBER_WORDS)
def test_each_number_word_is_a_numeral_in_any_case(word):
    for written in (word, word.title(), word.upper()):
        assert numerals(f"about {written} units") == ((word, None),)


@pytest.mark.parametrize("unit", UNITS)
def test_a_or_an_with_a_unit_of_time_is_one_numeral(unit):
    """"a" or "an" and a unit of time, with no word, one word or two words between them, in any case."""
    for between in ("", "working ", "full working ", "half-yearly "):
        for start in ("a", "an"):
            for written in (f"{start} {between}{unit}", f"{start} {between}{unit}".title(), f"{start} {between}{unit}".upper()):
                assert numerals(f"within {written} of the order") == ((f"{start} {between}{unit}", None),), written
    # "second" and "quarter" are also an ordinal and a fraction word.
    alone = ((unit, None),) if unit in ("second", "quarter") else ()
    assert numerals(f"within a very full working {unit}") == (("a", None), *alone)
    assert numerals(f"within a {unit}s") == (("a", None), *((("quarters", None),) if unit == "quarter" else ()))


@pytest.mark.parametrize("word", ["often", "phone", "someone", "tenant", "bother", "nonetheless", "notable", "Germany", "curfew", "anew", "among",
                                  "secondary", "percentage", "Mix", "x"])
def test_no_other_word_is_read_as_a_number(word):
    """Words that carry no quantity but hold the letters of a number word, of a percentage or of a Roman numeral: none is a
    numeral or quantity-shaped, each as written, with its first letter in upper case and in upper case, except "x" and
    "Mix", tried only as written ("X" and "MIX" are Roman numerals). Words that carry a quantity but are not read are the
    known limits of the next tests."""
    for written in ((word,) if word in ("x", "Mix") else (word, word.title(), word.upper())):
        assert numerals(f"about {written} units") == ()
        passage = f"The plan gives about {written} units."
        assert verify(passage[:-1], passage, f"the plan gives about {written} units") == VERIFIED
        assert verify("The plan gives about 14 units", "The plan gives about 14 units.", f"the plan gives about {written} units") == VERIFIED


@pytest.mark.parametrize("claim", ["few units", "Several units", "MANY units", "numerous units", "multiple units", "various units", "countless units",
                                   "innumerable units", "myriad units", "umpteen units", "a handful of units", "plenty of units", "fewer units",
                                   "the fewest units", "twentyish units", "twenty-ish units", "twenty-odd units", "twenty-something units",
                                   "ten-plus units", "hundred-odd units", "20ish units", "20-odd units", "2,000-plus units", "\u5341 units",
                                   "\u4e07 units", "\u3007 units", "the_few units", "several_ units"])
def test_each_unverifiable_word_ending_and_character_the_docstring_names_makes_a_claim_missing(claim):
    passage = f"The plan gives {claim}, payable on delivery."
    assert verify(passage, passage, f"the plan gives {claim}") == NUMBERS_MISSING
    assert verify(passage, passage, f"the plan gives {claim}".replace(claim, "units")) == VERIFIED


def test_a_roman_numeral_character_makes_a_claim_unverifiable():
    """The characters with a numeric value whose NFKC form has none, computed from Unicode, are the 32 Roman numeral
    characters U+2160 to U+217F; a claim that holds one, glued to a letter or alone, is missing even when its quote holds
    the same text, and the claim written with the letters NFKC makes of it verifies."""
    lettered = [character for character in map(chr, range(sys.maxunicode + 1))
                if character.isnumeric() and not any(part.isnumeric() for part in unicodedata.normalize("NFKC", character))]
    assert lettered == [chr(point) for point in range(0x2160, 0x2180)]
    for character in lettered:
        for written in (f"A{character}", character, f"Tier {character}"):
            passage = f"The plan gives {written} units, payable on delivery."
            assert verify(passage, passage, f"the plan gives {written} units") == NUMBERS_MISSING, written
            assert verify(passage, passage, f"the plan gives {written} units", (passage,)) == NUMBERS_MISSING, written
            assert verify(passage, passage, unicodedata.normalize("NFKC", f"the plan gives {written} units")) == VERIFIED, written


def test_a_or_an_elsewhere_is_a_numeral_of_its_own():
    passage = "The kit holds a printer and an extra cable, payable on delivery."
    assert verify(passage, passage, "the kit holds a printer and an extra cable") == VERIFIED
    assert verify("The kit holds three printers", "The kit holds three printers.", "the kit holds a printer") == NUMBERS_MISSING
    assert verify("The kit holds three printers and a cable", "The kit holds three printers and a cable.", "the kit holds an extra cable") == NUMBERS_MISSING


def test_each_roman_numeral_in_standard_form_is_read_in_capitals_and_in_lower_case():
    """Each Roman numeral from 1 to 3999 in standard form is a numeral in capitals, and in lower case when it has at least
    two letters; written otherwise, as "IIII" for 4 or in mixed case, it is not read."""
    for number in range(1, 4000):
        written = roman(number)
        assert numerals(f"Tier {written} units") == ((written.lower(), None),), written
        assert numerals(f"tier {written.lower()} units") == (((written.lower(), None),) if len(written) > 1 else ()), written
        if len(written) > 1:
            assert numerals(f"Tier {written[0] + written[1:].lower()} units") == (), written
    for written in ("IIII", "VX", "IC", "XM", "MMMM", "VV", "LL", "DD", "IL", "XXL"):
        assert numerals(f"Tier {written} units") == (), written


@pytest.mark.parametrize("written, form", [("20%", "20%"), ("20 %", "20%"), ("20 percent", "20%"), ("20 Per Cent", "20%"), ("20 PERCENT", "20%"),
                                           ("2\u2030", "2\u2030"), ("2 \u2031", "2\u2031"), ("twenty percent", "twenty%"), ("1,500 %", "1,500%")])
def test_a_percentage_is_one_numeral_written_with_its_sign_after_its_digits(written, form):
    assert numerals(f"a rate of {written} applies") == (("a", None), (form, None))
    passage = f"A rate of {written} applies to the first order."
    assert verify(passage, passage, f"a rate of {form} applies") == VERIFIED
    assert verify(passage, passage, f"a rate of {form.rstrip('%\u2030\u2031')} applies") == NUMBERS_MISSING


@pytest.mark.parametrize("word", [*SCALE_WORDS, "bn", "mn"])
def test_a_scale_word_after_digits_is_part_of_their_numeral(word):
    """Each scale word, its plural, "bn" and "mn", directly after the digits or after a space or a hyphen."""
    for gap in ("", " ", "-"):
        assert numerals(f"USD 2{gap}{word.upper()} in all") == ((f"2{gap}{word}", None),)


@pytest.mark.parametrize("suffix", ["k", "K", "m", "M", "b", "B", "bn", "BN", "Bn", "mn", "MN", "st", "nd", "rd", "th", "MM", "x", "kg", "s", "Cr", "mln"])
def test_ascii_letters_directly_after_digits_are_part_of_their_numeral(suffix):
    """Letters directly after a numeral's digits are part of it, so the numeral has no value, and letters other than ASCII
    letters are not."""
    assert numerals(f"USD 15{suffix} in all") == ((f"15{suffix.lower()}", None),)
    assert numerals(f"USD 15{suffix}x in all") == ((f"15{suffix.lower()}x", None),)
    assert numerals(f"USD 15{suffix}3 in all") == ((f"15{suffix.lower()}3", None),)
    assert numerals("USD 15\u00e9 in all") == numerals("USD 15\u043a\u0433 in all") == (("15", Decimal(15)),)


#: The scale abbreviations of round 5's review (bil, bill, mill, md, mld, tsd, tys, млн, млрд, millionen, milliarde and
#: milliarden), which round 6 adds.
REVIEWED_ABBREVIATIONS = ("bil", "bill", "mill", "md", "mld", "tsd", "tys", "\u043c\u043b\u043d", "\u043c\u043b\u0440\u0434", "millionen", "milliarde",
                          "milliarden")


@pytest.mark.parametrize("abbreviation", ["k", "m", "b", "t", "bn", "mn", "tn", "mm", "mln", "mil", "mio", "mrd", "bln", "cr", "lac", "lacs", "grand",
                                          "thou", *REVIEWED_ABBREVIATIONS])
def test_a_scale_abbreviation_after_digits_and_a_space_is_part_of_their_numeral(abbreviation):
    """Each scale abbreviation of the module's docstring, after a single space, in any case; with a letter after it, it is
    not one."""
    for written in (abbreviation, abbreviation.upper(), abbreviation.title()):
        assert numerals(f"USD 15 {written} in all") == ((f"15 {abbreviation}", None),)
        assert numerals(f"USD 15 {written}. In all") == ((f"15 {abbreviation}", None),)
    assert numerals(f"USD 15 {abbreviation}z in all") == (("15", Decimal(15)),)
    assert numerals(f"USD 15  {abbreviation} in all") == ((f"15 {abbreviation}", None),)


@pytest.mark.parametrize("abbreviation", REVIEWED_ABBREVIATIONS)
def test_a_scale_abbreviation_round_5s_review_names_makes_the_digits_before_it_a_numeral_with_no_value(abbreviation):
    """On both sides: a quote that writes "PLN 2 Millionen" supports no claim of "PLN 2", a claim of "PLN 2 Millionen"
    needs the same words in its quote, and the claim that writes it as the quote does verifies."""
    passage = f"The contract is worth PLN 2 {abbreviation.title()} in total."
    plain = "The contract is worth PLN 2 in total."
    assert verify(passage[:-1], passage, "the contract is worth PLN 2 in total") == NUMBERS_MISSING
    assert verify(plain[:-1], plain, f"the contract is worth PLN 2 {abbreviation} in total") == NUMBERS_MISSING
    assert verify(passage[:-1], passage, f"the contract is worth PLN 2 {abbreviation} in total") == VERIFIED


@pytest.mark.parametrize("mark", "\u767e\u5343\u4e07\u842c\u5104\u4ebf\u5146\ubc31\ucc9c\ub9cc\uc5b5\uc870")
def test_each_cjk_and_hangul_scale_character_is_part_of_the_numeral_before_it(mark):
    assert numerals(f"15{mark}") == ((f"15{mark}", None),)


def test_numbers_and_a_quote_are_compared_by_value():
    """Numerals are compared by value; a percentage, which has no value, only as written."""
    passage = "The fee is USD 1,600.00 upfront and 8.25% tax."
    for claim in ("1600", "1,600", "1600.000", "8.25%", "8.25 percent"):
        assert verify("USD 1,600.00 upfront and 8.25% tax", passage, claim) == VERIFIED
    for claim in ("8.3", "8.25", "8.250%"):
        assert verify("USD 1,600.00 upfront and 8.25% tax", passage, claim) == NUMBERS_MISSING


def test_numbers_of_the_passage_outside_the_quote_do_not_count():
    passage = "Installation is quoted separately. Installation costs USD 900."
    assert verify("Installation is quoted separately", passage, "installation costs 900") == NUMBERS_MISSING


# --- What each argument takes -------------------------------------------------------------------------------------------


def valid(argument: str, value: object) -> dict:
    arguments = {"quote": "abcdefghijkl", "passage": "xx abcdefghijkl yy", "claim": "", "calculations": ()}
    return {**arguments, argument: value}


def test_the_limits_are_the_documented_lengths():
    """The passage and calculation limits are one shared constant, MAX_PASSAGE (the lead's fail-closed note)."""
    assert dict(LIMITS) == {"quote": 2000, "passage": 200_000, "claim": 4000, "calculation": 200_000, "calculations": 40}
    assert dict(LIMITS)["passage"] is dict(LIMITS)["calculation"] is MAX_PASSAGE


@pytest.mark.parametrize("argument, limit", [("quote", 2000), ("passage", 200_000), ("claim", 4000)])
def test_each_text_argument_takes_text_up_to_its_limit(argument, limit):
    verify(**valid(argument, "a" * limit))
    with pytest.raises(QuoteError, match=f"{argument} must be text of at most {limit} characters"):
        verify(**valid(argument, "a" * (limit + 1)))


def test_calculations_are_a_tuple_or_list_of_at_most_40_texts_of_at_most_200000_characters():
    """Round 4's review: a calculation takes as many characters as a passage."""
    for value in (("b" * 200_000,) * 40, ["b" * 200_000] * 40, ()):
        assert verify(**valid("calculations", value)) == VERIFIED
    for value in (("a",) * 41, ["a"] * 41, {"a"}, "a", iter(("a",)), None):
        with pytest.raises(QuoteError, match="calculations must be a tuple or list of at most 40 texts"):
            verify(**valid("calculations", value))
    with pytest.raises(QuoteError, match="calculation must be text of at most 200000 characters"):
        verify(**valid("calculations", ("a" * 200_001,)))


def test_a_calculation_text_cited_again_is_read_from_a_cache_of_64_texts():
    """rd-7 (rd-3's follow-up): a calculation's numerals and words are read once, and a later quote that cites the same
    text takes them from a cache of 64 texts, so 40 calculations cited by three quotes are read 40 times, not 120."""
    from round_robin.deliberation import quotes
    calculations = tuple(f"{index},000 units at {index}.5 each" for index in range(1, 41))
    quotes._held.cache_clear()
    for _ in range(3):
        assert verify("The installation of the system is included", "The installation of the system is included in the offer.",
                      "It costs 7,777.", calculations) == NUMBERS_MISSING
    info = quotes._held.cache_info()
    assert (info.misses, info.hits, info.maxsize) == (40, 80, 64)


@pytest.mark.parametrize("text", UNSTORABLE_VALUES, ids=UNSTORABLE_IDS)
@pytest.mark.parametrize("argument", ["quote", "passage", "claim", "calculations"])
def test_text_with_a_nul_character_or_a_surrogate_code_point_is_refused(argument, text):
    with pytest.raises(QuoteError, match="no NUL character or surrogate code point"):
        verify(**valid(argument, (text,) if argument == "calculations" else text))
    with pytest.raises(QuoteError, match="no NUL character or surrogate code point"):
        numerals(text)


@pytest.mark.parametrize("argument", ["quote", "passage", "claim", "calculations"])
def test_a_str_subclass_or_enumeration_is_refused(argument):
    for value in lookalikes("abcdefghijkl"):
        with pytest.raises(QuoteError):
            verify(**valid(argument, (value,) if argument == "calculations" else value))


@settings(max_examples=600, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow])
@given(st.sampled_from(["quote", "passage", "claim", "calculations"]), HOSTILE)
def test_a_hostile_value_in_any_argument_is_refused_with_quote_error_or_gets_one_of_the_results(argument, value):
    try:
        assert verify(**valid(argument, value)) in RESULTS
    except QuoteError:
        pass


def test_long_runs_of_combining_marks_and_long_passages_are_checked():
    assert verify("a" * 12, "a" + "\u0301\u0316" * 99_999) == MISMATCH
    assert verify("word word word", ("word " * 40_000)[:200_000]) == VERIFIED
    assert verify("\u0301" * 2000, "\u0301" * 200_000) == TOO_SHORT


@pytest.mark.parametrize("unit, claim, expected", [("111 ", "111", NUMBERS_MISSING), ("1 111 ", "1 111", VERIFIED), ("1,1,", "1", NUMBERS_MISSING),
                                                   ("1e1", "1e1", NUMBERS_MISSING), (".1 ", ".1", VERIFIED), ("1,600.00 ", "1600", VERIFIED),
                                                   ("one point ", "one", NUMBERS_MISSING), ("twenty-five ", "twenty-five", NUMBERS_MISSING),
                                                   ("1k-", "1k", NUMBERS_MISSING), ("half a dozen, ", "half a dozen", NUMBERS_MISSING),
                                                   ("2 million and ", "2 million", VERIFIED), ("one", "one", NUMBERS_MISSING),
                                                   ("one", "oneone", NUMBERS_MISSING), ("fourty", "fourty", NUMBERS_MISSING),
                                                   ("month ", "month", VERIFIED), ("twenty_five ", "twenty_five", VERIFIED),
                                                   ("\u2160 ", "I", VERIFIED), ("\u2160 ", "\u2160", NUMBERS_MISSING), ("O2 ", "O2", VERIFIED)])
def test_passages_of_200000_characters_made_of_numerals_are_read(unit, claim, expected):
    """A passage of 200,000 characters that holds one numeral of nearly 200,000 characters ("111 111 ...", "1,1,1,...",
    "1e11e1...", "one point one point ...", "twenty-five twenty-five ...", "1k-1k-..." and "half a dozen, half a dozen,
    ..."), one word of 200,000 characters ("oneone...", "fourtyfourty..."), or tens of thousands of numerals or words;
    the quote is its first 2,000 characters without the spaces at their ends, which cut the one long numeral or word."""
    passage = (unit * (200_000 // len(unit) + 1))[:200_000]
    assert verify(passage[:2000].strip(), passage, claim) == expected


@pytest.mark.parametrize("claim, expected", [("onehundred" * 400, NUMBERS_MISSING), ("one" * 1333, NUMBERS_MISSING), ("month " * 666, NUMBERS_MISSING),
                                             ("\u2160" * 4000, NUMBERS_MISSING), ("twenty_" * 571, NUMBERS_MISSING), ("abc " * 1000, VERIFIED)])
def test_claims_of_4000_characters_made_of_shaped_words_are_read(claim, expected):
    """A claim at its limit made of words run together, of one quantity-shaped word repeated, of Roman numeral characters or
    of number words joined by underscores, against a quote that holds none of them."""
    assert verify("abcdefghijkl", "xx abcdefghijkl yy", claim) == expected


def test_a_claim_numeral_of_thousands_of_digits_is_read():
    passage = "The reference is " + "7" * 1970 + " units."
    assert verify(passage, passage, "it is " + "7" * 1970) == VERIFIED
    assert verify(passage, passage, "it is " + "7" * 1969 + "8") == NUMBERS_MISSING
    assert verify("abcdefghijkl", "xx abcdefghijkl yy", "9" * 4000) == NUMBERS_MISSING
    assert numerals("9" * 4000) == (("9" * 4000, Decimal("9" * 4000)),)
