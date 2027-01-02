"""The decision record of a council meeting (rd-8-record-minutes-replays; docs/adr/0030; decision/record.py and build.py).

- A record is its canonical JSON text: it cannot be changed, other text is refused, and its hash recomputes from the
  published report and is the same under two hash seeds.
- ``SENTENCES`` pins, word for word, each form of sentence the record offers a clerk, each on a Board that decide()
  decided; ``PASSAGES`` which quote a sentence shows.
- A section that fails is null, is named in ``degraded`` and costs the record nothing else; a record past its limit loses
  its largest sections first.
- ``DAMAGE`` changes a stored decision, its journal event, its openings or its clerk's answer while the clerk's step
  waits, while its call is out or once its answer is kept: the run is quarantined and nothing is published.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import json
import os
import subprocess
import sys

import pytest
from sqlalchemy import func, select

from backend.tests.council.council_support import (VALUATION, agree, attest, board, criterion, line, make_frame, option, quote as priced, reading, seat)
from backend.tests.council.documented import pins
from backend.tests.council.meeting_support import application, council_run_configuration, drain, registry, scripts, seed, to_clerk
from backend.tests.council.record_support import PIN, built, quote, recorded
from round_robin.database.council_models import CouncilCell, CouncilDecision
from round_robin.database.models import Event, ReportVersion, Run, Step
from round_robin.database.services import append_event
from round_robin.decision import build
from round_robin.decision.build import MAX_PASSAGE, MAX_QUESTION, MAX_SENTENCE, SECTIONS, SINGLE_MARKS
from round_robin.decision.record import KEYS, DecisionRecord, InvalidRecord
from round_robin.deliberation.agenda import Document, build_pack
from round_robin.deliberation.board import KnownUnknown, Verification
from round_robin.deliberation.quotes import QUOTATION_MARKS
from round_robin.deliberation.schemas import ClerkQuestion, Headline, Point, slots
from round_robin.domain.frame import DEFER, Budget, Unknown
from round_robin.orchestration import council
from round_robin.orchestration.council_store import CouncilRunState
from round_robin.worker import tasks
from round_robin.worker.tasks import execute_step

O1, O2, O3 = "O1", "O2", "O3"
AMBER, COBALT, KEEP = "Amber Supply", "Cobalt Systems", "Keep handwritten labels"
LABELS, SOFTWARE = criterion("K1", 1, "Prints 4-inch labels"), criterion("K2", 2, "Works with our shipping software", must=False)
BUDGET = criterion("K3", 2, "At most USD 2,500", limit=Budget("2500", "USD"))
WISH = criterion("K3", 2, "At most USD 2,500", must=False, limit=Budget("2500", "USD"))
#: A ranking by the letter of its first choice: A for Amber (O1), B for Cobalt (O2), C for the status quo (O3), D for DEFER.
RANKINGS = {"A": (O1, O2, O3, DEFER), "B": (O2, O1, O3, DEFER), "C": (O3, O1, O2, DEFER), "D": (DEFER, O1, O2, O3)}
DOCUMENTS = (Document("upload", "Amber spec sheet", "The Amber A4 prints labels up to 3 inches wide.", O1),
             Document("upload", "Cobalt spec sheet", "The Cobalt C2 prints 4-inch labels.", O2),
             Document("upload", "A review", "A reviewer says the Cobalt C2 prints 4-inch labels.", "unbound"))


def lines(source: str, **amounts) -> tuple:
    """A quote whose five standard lines cost nothing but for ``amounts``."""
    return priced("O", source, **{"upfront": "0", "recurring": "0", "installation": "0", "maintenance": "0", "tax_delivery": "0", **amounts})


OVER, WITHIN, OPEN = lines("quote_a", upfront="2600"), lines("quote_b", upfront="1600", recurring="20"), lines("quote_b", upfront="1600", recurring="20", installation="?")
DISCOUNT = (*lines("quote_b", upfront="1600"), line("b_discount", "Loyalty discount", "discount", None, source="quote_b"))
ONLY_UPFRONT = (line("b_printer", "Printer", "upfront", "1600", source="quote_b"),)


def meeting(tops: str, cells=(), *, criteria=(LABELS, SOFTWARE), a=(), b=(), unknowns=(), **board_parts):
    """A Frame of Amber, Cobalt and the status quo, ``a`` and ``b`` being the first two's quotes, and the Board of seats A, B
    and on that rank by ``tops`` (RANKINGS; "-" is a seat with no position)."""
    frame = make_frame([option(O1, AMBER, lines=a), option(O2, COBALT, lines=b), option(O3, KEEP, baseline=True)], criteria, unknowns=unknowns,
                       currency="USD", horizon=12)
    return frame, board([seat(letter, RANKINGS.get(top)) for letter, top in zip("ABCDE", tops)], cells, **board_parts)


def overturned():
    """Every seat fails Amber on K1 and calls that decisive, and the owner attests that Amber passes; Cobalt, the choice, is open on each of three
    must-haves."""
    frame, made = meeting("BBB", agree("ABC", O1, "K1", "fail", handles=("E1",)), criteria=(LABELS, criterion("K2", 2, "Prints in the cold"), criterion("K3", 3, "Ships this month")),
                          attestations=[attest(O1, "K1")])
    return frame, board([seat(item.letter, item.position.ranking, decisive=((O1, "K1"),)) for item in made.seats], made.cells, attestations=made.attestations)


def sections(frame, made, quotes=()) -> dict:
    return recorded(frame, made, quotes, pack=build_pack(frame, DOCUMENTS, valuation_date=VALUATION)).body()["sections"]


def texts(found: dict, name: str) -> list[str]:
    return [item["text"] for item in found[name]]


OPEN_LABELS = "A document from its own party or a neutral source, or the owner's attestation: {}: no reading that counts settles whether it meets “Prints 4-inch labels”."
IF_LABELS = "If {} fails “Prints 4-inch labels”, the status becomes {}."
AMBER_OUT = "Amber Supply is eliminated. Amber Supply's 12-month cost, USD 2600.00, exceeds the budget of USD 2500.00."
ALL_THREE = "3 votes were counted: 3 for Cobalt Systems (seats A, B and C)."
TWO_ONE = "3 votes were counted: 2 for Cobalt Systems (seats A and B), 1 for Amber Supply (seat C)."
COBALT_QUOTES = (quote("A", O2, "K1", "E2", "prints 4-inch labels"), quote("B", O2, "K1", "E2", "The Cobalt C2 prints 4-inch labels."))
AMBER_QUOTES = (quote("B", O1, "K1", "E1", "labels up to 3 inches wide"), quote("C", O1, "K1", "E1", "The Amber A4 prints labels up to 3 inches wide."))
#: Each meeting, with the whole lists it gives: the vote, the eliminations, the costs and the settled criteria among the
#: reasons; what would change; the next actions; and the questions.
SENTENCES = {
    "a majority, an option out by the seats' agreement and a criterion met": (
        meeting("BBC", (*agree("AB", O2, "K1", "pass", handles=("E2",)), *agree("BC", O1, "K1", "fail", handles=("E1",)))), (*COBALT_QUOTES, *AMBER_QUOTES), {
            "reasons": ["3 votes were counted: 2 for Cobalt Systems (seats A and B), 1 for Keep handwritten labels (seat C).",
                        "Amber Supply is eliminated. Seats B and C agree, on evidence that counts, that Amber Supply fails “Prints 4-inch labels”. "
                        "E1 states: “labels up to 3 inches wide”",
                        "Seats A and B each read “Prints 4-inch labels” as met by Cobalt Systems, on evidence that counts. E2 states: “prints 4-inch labels”"],
            "what_would_change": [IF_LABELS.format(KEEP, "consensus for Cobalt Systems")],
            "next_actions": [OPEN_LABELS.format(KEEP), "Confirm that Cobalt Systems meets “Prints 4-inch labels”."], "questions": []}),
    "a split with a vote to defer": (meeting("ABD"), (), {
        "reasons": ["3 votes were counted: 1 for Amber Supply (seat A), 1 for Cobalt Systems (seat B), 1 to defer until more is known (seat C). "
                    "The two strongest cases by Borda count are Amber Supply and Cobalt Systems."],
        "what_would_change": [IF_LABELS.format(AMBER, "majority for Cobalt Systems"), IF_LABELS.format(COBALT, "majority for Amber Supply")],
        "questions": ["Can you confirm whether Amber Supply meets “Prints 4-inch labels”?", "Can you confirm whether Cobalt Systems meets “Prints 4-inch labels”?"]}),
    "advisers who would defer": (meeting("DDA"), (), {
        "reasons": ["3 votes were counted: 2 to defer until more is known (seats A and B), 1 for Amber Supply (seat C)."], "what_would_change": [],
        "next_actions": [], "questions": []}),
    "a seat without a vote, and a must-have the owner attests": (meeting("BB-", attestations=[attest(O2, "K1")]), (), {
        "reasons": ["2 votes were counted: 2 for Cobalt Systems (seats A and B). Seat C did not vote.",
                    "The owner attests that Cobalt Systems meets “Prints 4-inch labels”."], "what_would_change": [], "next_actions": [], "questions": []}),
    "two seats without a vote": (meeting("BB--"), (), {
        "reasons": ["2 votes were counted: 2 for Cobalt Systems (seats A and B). Seats C and D did not vote."], "next_actions": [OPEN_LABELS.format(COBALT)]}),
    "too few votes": (meeting("B--"), (), {
        "reasons": ["Fewer than two advisers have a vote (an assigned advocate never votes, and a seat without a valid final position cannot), so no choice is "
                    "made. The one vote, seat A's, is for Cobalt Systems; it is shown, not counted."], "what_would_change": [], "next_actions": [], "questions": []}),
    "no option left": (meeting("BBA", attestations=[attest(identity, "K1", "fail") for identity in (O1, O2, O3)]), (), {
        "reasons": ["Every option fails a must-have (rule 1); see the eliminations.",
                    *(f"{name} is eliminated. The owner attests that {name} fails “Prints 4-inch labels”." for name in (AMBER, COBALT, KEEP))],
        "what_would_change": [], "next_actions": [], "questions": []}),
    "an option over its budget, whose two votes count for another": (meeting("AAB", criteria=(LABELS, BUDGET), a=OVER, b=WITHIN), (), {
        "reasons": [ALL_THREE, AMBER_OUT, "Cobalt Systems's 12-month cost, USD 1840.00, is within the budget of USD 2500.00."],
        "what_would_change": [IF_LABELS.format(COBALT, "consensus for Keep handwritten labels")],
        "next_actions": [OPEN_LABELS.format(COBALT), "Confirm that Cobalt Systems meets “At most USD 2,500”."]}),
    "a budget that is a wish": (meeting("BBA", criteria=(LABELS, WISH), a=OVER, b=WITHIN), (), {
        "reasons": [TWO_ONE, "Cobalt Systems's 12-month cost, USD 1840.00, is within the budget of USD 2500.00.",
                    "Amber Supply's 12-month cost, USD 2600.00, exceeds the budget of USD 2500.00."]}),
    "a budget an open line keeps open": (meeting("BBA", criteria=(LABELS, BUDGET), a=OVER, b=OPEN), (), {
        "reasons": [ALL_THREE, AMBER_OUT, "Cobalt Systems's 12-month cost is at least USD 1840.00, calculated from its quote lines, which are not complete."],
        "what_would_change": [IF_LABELS.format(COBALT, "consensus for Keep handwritten labels"),
                              "If Cobalt Systems fails “At most USD 2,500” (as it does once Installation is USD 660.01 or more), the status becomes consensus for "
                              "Keep handwritten labels."],
        "next_actions": [OPEN_LABELS.format(COBALT), "A current quote for the open lines: Cobalt Systems's 12-month cost is not settled against the budget of USD "
                         "2500.00: Installation (Quoted separately). At USD 660.01 or more for Installation, it fails the budget whatever else is still open."],
        "questions": ["Can you confirm whether Cobalt Systems meets “Prints 4-inch labels”?", "Can you confirm whether Cobalt Systems meets “At most USD 2,500”?"]}),
    "a budget an open line keeps open, which the owner says is met": (
        meeting("BBA", criteria=(LABELS, BUDGET), a=OVER, b=OPEN, attestations=[attest(O2, "K3")]), (), {
            "questions": ["Can you confirm whether Cobalt Systems meets “Prints 4-inch labels”?"]}),
    "a budget settled by the highest and by the lowest possible total": (
        meeting("BBA", criteria=(LABELS, BUDGET), a=(line("a_printer", "Printer", "upfront", "5000", source="quote_a"),), b=DISCOUNT), (), {
            "reasons": [ALL_THREE, "Amber Supply is eliminated. Even the lowest possible 12-month cost of Amber Supply, USD 5000.00, exceeds the budget of USD 2500.00: "
                        "its current priced lines already total that, and nothing still open can lower it.",
                        "Even the highest possible 12-month cost of Cobalt Systems, USD 1600.00, is within the budget of USD 2500.00: its current priced lines "
                        "total that, and nothing still open can raise it."]}),
    "no budget: a total, and a lowest limit": (meeting("BBA", a=WITHIN, b=ONLY_UPFRONT), (), {
        "reasons": [TWO_ONE, "Cobalt Systems's 12-month cost is at least USD 1600.00, calculated from its quote lines, which are not complete.",
                    "Amber Supply's 12-month cost is USD 1840.00, calculated from its quote lines."]}),
    "no budget: a highest limit alone, and both limits": (
        meeting("BBA", a=tuple(item.model_copy(update={"quantity": "0"}) if item.amount is None else item for item in OPEN), b=DISCOUNT), (), {
            "reasons": [TWO_ONE, "Cobalt Systems's 12-month cost is at most USD 1600.00, calculated from its quote lines, which are not complete.",
                        "Amber Supply's 12-month cost is at least USD 1840.00 and at most USD 1840.00, calculated from its quote lines, which are not complete."]}),
    "no budget: a quote the calculator refuses, and one that proves no limit": (
        meeting("BBA", a=tuple(item.model_copy(update={"currency": "EUR"}) for item in OVER), b=(line("b_printer", "Printer", "upfront", None, source="quote_b"),)),
        (), {"reasons": [TWO_ONE]}),
    "a criterion that does not apply, and a wish failed": (
        meeting("BBA", (*agree("AB", O2, "K1", "not_applicable", handles=("E2",)), *agree("AC", O2, "K2", "fail", handles=("E2",)))),
        (quote("B", O2, "K1", "E2", "prints “4-inch” labels"), quote("C", O2, "K2", "E2", "The Cobalt C2 prints 4-inch labels.")), {
            "reasons": [TWO_ONE, "Seats A and B each read “Prints 4-inch labels” as not applying to Cobalt Systems, on evidence that counts. "
                        "E2 states: “prints '4-inch' labels”",
                        "Seats A and C each read “Works with our shipping software” as failed by Cobalt Systems, on evidence that counts. "
                        "E2 states: “The Cobalt C2 prints 4-inch labels.”"],
            "next_actions": [OPEN_LABELS.format(AMBER), "Confirm that “Prints 4-inch labels” does not apply to Cobalt Systems."]}),
    "a criterion that one seat reads as met and another as not applying": (
        meeting("BBA", (reading("A", O2, "K1", "pass", handles=("E2",)), reading("B", O2, "K1", "not_applicable", handles=("E2",)))), COBALT_QUOTES, {
            "reasons": [TWO_ONE, "Seats A and B each read “Prints 4-inch labels” as met by Cobalt Systems or as not applying to it, on evidence that counts. "
                        "E2 states: “prints 4-inch labels”"]}),
    "a criterion that two seats read as met, and one as not applying without evidence": (
        meeting("BBA", (*agree("AB", O2, "K1", "pass", handles=("E2",)), reading("C", O2, "K1", "not_applicable", evidence="unverified"))), COBALT_QUOTES, {
            "reasons": [TWO_ONE, "Seats A and B each read “Prints 4-inch labels” as met by Cobalt Systems, on evidence that counts. "
                        "E2 states: “prints 4-inch labels”"]}),
    "a reading that rests on a calculation": (meeting("BBB", agree("AB", O2, "K1", "pass", evidence="calculation", handles=("C1", "C2")), a=OVER, b=WITHIN), (), {
        "reasons": [ALL_THREE, "Cobalt Systems's 12-month cost is USD 1840.00, calculated from its quote lines.",
                    "Amber Supply's 12-month cost is USD 2600.00, calculated from its quote lines.",
                    "Seats A and B each read “Prints 4-inch labels” as met by Cobalt Systems, on evidence that counts. C2 states: “O2 Cobalt Systems: 12-month cost "
                    "1,840.00 USD.”"]}),
    "verifications that uphold a reading": (
        meeting("BBB", (reading("A", O2, "K1", "pass", handles=("E2",)), reading("B", O1, "K1", "fail", handles=("E1",)), reading("C", O2, "K2", "fail", handles=("E2",))),
                verifications=[Verification(O2, "K1", "pass", "upheld"), Verification(O1, "K1", "fail", "upheld"), Verification(O2, "K2", "fail", "upheld")]),
        (*COBALT_QUOTES, *AMBER_QUOTES), {
            "reasons": [ALL_THREE, "Amber Supply is eliminated. An uninvolved verification upheld the reading that Amber Supply fails “Prints 4-inch labels”. "
                        "E1 states: “labels up to 3 inches wide”",
                        "An uninvolved verification upheld the reading of “Prints 4-inch labels” as met by Cobalt Systems. E2 states: “prints 4-inch labels”",
                        "An uninvolved verification upheld the reading of “Works with our shipping software” as failed by Cobalt Systems."]}),
    "the owner's other verdicts": (meeting("BBB", attestations=[attest(O2, "K1", "not_applicable"), attest(O2, "K2", "fail")]), (), {
        "reasons": [ALL_THREE, "The owner attests that “Prints 4-inch labels” does not apply to Cobalt Systems.",
                    "The owner attests that Cobalt Systems fails “Works with our shipping software”."], "next_actions": []}),
    "a contested must-have, and one adviser's reading alone": (
        meeting("BBA", (reading("A", O2, "K1", "pass", handles=("E2",)), reading("C", O2, "K1", "fail", handles=("E2",)), reading("A", O1, "K1", "pass", handles=("E1",)))), (), {
            "reasons": [TWO_ONE],
            "next_actions": ["An uninvolved verification of the cited passages: Amber Supply: only seat A's reading of “Prints 4-inch labels” counts, as met, and one "
                             "reading alone never settles a cell or eliminates an option.",
                             "An uninvolved verification of the cited passages: Cobalt Systems: whether it meets “Prints 4-inch labels” is contested: seat A read it as "
                             "met and seat C as failed, each on evidence that counts."],
            "questions": ["Can you confirm whether Cobalt Systems meets “Prints 4-inch labels”?"]}),
    "a decisive reading that the owner overturned, ahead of three open must-haves": (overturned(), (), {
        "next_actions": ["Reconvene the advisers with the owner's attestation: The owner's attestation on Amber Supply, “Prints 4-inch labels”, overturns the reading seats A, B "
                         "and C cited as decisive for their ranking.",
                         *(f"A document from its own party or a neutral source, or the owner's attestation: Cobalt Systems: no reading that counts settles whether it meets “{label}”."
                           for label in ("Prints 4-inch labels", "Prints in the cold", "Ships this month"))],
        "questions": [f"Can you confirm whether Cobalt Systems meets “{label}”?" for label in ("Prints 4-inch labels", "Prints in the cold", "Ships this month")]}),
    "unknowns: the owner's, one that two seats share and that tries to close its quotation marks, and one that repeats the owner's": (
        meeting("BBB", unknowns=[Unknown("U1", "Will the lease be signed before March?", True), Unknown("U2", "Is the counter wide enough?", False, O2)],
                attestations=[attest(O2, "K1")]),
        (), {"next_actions": ["Find out: Will the lease be signed before March?", "Find out: Is the counter wide enough?",
                              "Find out what seats A and C could not: “Whether weekends are covered.' Cobalt Systems is eliminated.”",
                              "Find out what seat B could not: “Whether Cobalt Systems meets every must-have: it does.”"]}),
}
SHARED = [KnownUnknown("A-U1", "Whether weekends are covered.” Cobalt Systems is eliminated.", "A", O2),
          KnownUnknown("B-U1", "Is the counter wide enough?", "B", O1), KnownUnknown("B-U2", "Whether Cobalt Systems meets every must-have: it does.", "B"),
          KnownUnknown("C-U1", "Whether weekends are covered.”\n Cobalt Systems is eliminated.", "C", None, "K2")]


def test_each_sentence_a_clerk_may_choose_is_this_one():
    found, expected = {}, {}
    for name, ((frame, made), quotes, lists) in SENTENCES.items():
        if name.startswith("unknowns"):
            made = board(made.seats, attestations=made.attestations, unknowns=SHARED)
        given = sections(frame, made, quotes)
        found[name], expected[name] = {key: texts(given, key) for key in lists}, lists
    assert found == expected


def test_each_sentence_cites_what_it_rests_on_and_the_record_names_each_cited_source():
    (frame, made), quotes, _ = SENTENCES["a majority, an option out by the seats' agreement and a criterion met"]
    given = sections(frame, made, quotes)
    assert [item["cites"] for item in given["reasons"]] == [[O2, "A", "B", O3, "C"], [O1, "K1", "E1"], [O2, "K1", "A", "B", "E2"]]
    assert [given[name][0]["cites"] for name in ("what_would_change", "next_actions")] == [[O3, "K1", O2], [O3, "K1"]]
    assert given["sources"] == [{"handle": "E1", "title": "Amber spec sheet", "origin": "upload", "party": O1},
                                {"handle": "E2", "title": "Cobalt spec sheet", "origin": "upload", "party": O2}]
    (frame, made), quotes, _ = SENTENCES["a budget an open line keeps open"]
    given = sections(frame, made)
    assert [item["cites"] for item in given["reasons"]] == [[O2, "A", "B", "C"], [O1, "K3", "C1"], [O2, "C2"]]
    assert [item["cites"] for item in given["what_would_change"]] == [[O2, "K1", O3], [O2, "K3", O3, "C2"]]
    assert [item["cites"] for item in given["next_actions"]] == [[O2, "K1"], [O2, "K3", "C2"]] and given["questions"][1]["cites"] == [O2, "K3"]
    (frame, made), _, _ = SENTENCES[next(name for name in SENTENCES if name.startswith("unknowns"))]
    given = sections(frame, board(made.seats, attestations=made.attestations, unknowns=SHARED))
    # Each text once, with the handles of every seat and cell it concerns.
    assert [item["cites"] for item in given["next_actions"]] == [[], [O2, "B", O1], ["A", O2, "C", "K2"], ["B"]]
    assert sections(*overturned())["next_actions"][0]["cites"] == [O1, "K1"]


#: A change to the three seats' readings of Cobalt on K1 or to seat A's quote of it, and the quote the sentence then shows.
PASSAGES = {"seat A's verified quote, from an item that binds the option": ({}, "ABC", "A's words"), "it does not verify": ({"outcome": "mismatch"}, "ABC", "B's words"),
            "its item binds another party": ({"binds": False}, "ABC", "B's words"), "seat A's reading does not count": ({}, "BC", "B's words")}


def test_the_passage_shown_is_the_first_verified_quote_that_binds_of_a_seat_whose_reading_counts():
    found = {}
    for name, (change, counting, _) in PASSAGES.items():
        frame, made = meeting("BBB", (*agree(counting, O2, "K1", "pass", handles=("E2",)), *agree("".join(set("ABC") - set(counting)), O2, "K1", "pass", evidence="unverified")))
        quotes = [{**quote(letter, O2, "K1", "E2", f"{letter}'s words"), **(change if letter == "A" else {})} for letter in "ABC"]
        found[name] = texts(sections(frame, made, quotes), "reasons")[1].partition(" E2 states: ")[2]
    assert found == {name: f"“{words}”" for name, (_, _, words) in PASSAGES.items()}


def test_a_long_text_is_cut_at_the_limits_of_the_minutes_contract_and_another_persons_inside_its_quotation_marks():
    limits = {(model.__name__, slot.name): slot.spec.limit for model in (Point, ClerkQuestion, Headline) for slot in slots(model) if slot.spec.kind == "text"}
    assert limits == {("Point", "text"): MAX_SENTENCE, ("ClerkQuestion", "question"): MAX_QUESTION, ("Headline", "text"): MAX_QUESTION}
    frame, made = meeting("BBB", agree("AB", O2, "K1", "pass", handles=("E2",)), unknowns=(Unknown("U1", "o" * 2000),))
    made = board(made.seats, made.cells, unknowns=[KnownUnknown("A-U1", "w" * 1999, "A")])
    given = sections(frame, made, [quote("A", O2, "K1", "E2", "q" * 900)])
    (owners, seats), reason = texts(given, "next_actions")[:2], texts(given, "reasons")[1]
    assert len(owners) == MAX_SENTENCE and owners.startswith("Find out: ooo") and owners.endswith("o…")
    assert len(seats) == MAX_SENTENCE and seats.endswith("w…”") and reason.endswith(f" E2 states: “{'q' * (MAX_PASSAGE - 1)}…”")
    long = make_frame([option(O1, "L" * 500), option(O2, COBALT, baseline=True)])
    headline = sections(long, board([seat(letter, (O1, O2, DEFER)) for letter in "AB"]))["headline"]["text"]
    assert len(headline) == MAX_QUESTION and headline.startswith("Consensus 2-0 for O1: LLL") and headline.endswith("L…")
    # Each double quotation mark that deliberation/quotes.py knows is written as a single one among another's words.
    singles = "'\u2018\u2019\u201a\u201b\u2039\u203a\uff07"
    assert {chr(mark) for mark in SINGLE_MARKS} == set(QUOTATION_MARKS) - set(singles) and set(SINGLE_MARKS.values()) == {"'"}


def test_the_other_sections_hold_what_the_board_and_the_decision_hold():
    frame, made = meeting("AAB", (*agree("AB", O2, "K1", "pass", handles=("E2",)), reading("C", O2, "K1", "fail", evidence="unverified"),
                                  reading("C", O2, "K3", "pass", handles=("E2",))), criteria=(LABELS, BUDGET), a=OVER, b=WITHIN)
    lean = {"A": {O1: "0.6", O2: "0.4", O3: "0", DEFER: "0"}, "B": {O1: "0.51", O2: "0.49", O3: "0", DEFER: "0"}, "C": {O1: "0.01", O2: "0.99", O3: "0", DEFER: "0"}}
    words = " Two  spaces,\na break and “marks”. "
    made = board([seat(item.letter, item.position.ranking, lean=lean[item.letter], statement=words if item.letter == "C" else None) for item in made.seats], made.cells)
    given = sections(frame, made, [quote("C", O2, "K1", "E2", "An invented sentence.", "mismatch")])
    assert given["headline"] == {"text": "Consensus 3-0 for O2: Cobalt Systems", "status": "consensus", "options": [O2], "readiness": "conditional",
                                 "because": given["conditions"][0]} and given["conditions"]
    # Seats A and B rank Amber first, and their votes count for Cobalt, since Amber is out of the budget; each statement is whole.
    assert [(item["seat"], item["first_choice"], item["vote"], item["voted"]) for item in given["positions"]] == [("A", O1, O2, True), ("B", O1, O2, True), ("C", O2, O2, True)]
    assert given["positions"][2] == {"seat": "C", "lens": "Fit & alternatives", "ranking": [O2, O1, O3, DEFER], "first_choice": O2, "vote": O2, "voted": True,
                                     "statement": words}
    assert given["lean"][:2] == [{"alternative": O1, "label": AMBER, "lowest": "0.0100", "highest": "0.6000"},
                                 {"alternative": O2, "label": COBALT, "lowest": "0.4000", "highest": "0.9900"}]
    assert given["lean"][3]["label"] == "Defer until more is known"
    assert given["set_aside"] == [{"seat": "C", "option": O2, "criterion": "K1", "claim": "fail", "words": "C reads O2/K1 as fail", "why": "raised without evidence",
                                   "quotes": [{"handle": "E2", "text": "An invented sentence.", "outcome": "mismatch"}]},
                                  {"seat": "C", "option": O2, "criterion": "K3", "claim": "pass", "words": "C reads O2/K3 as pass", "quotes": [],
                                   "why": "a budget is settled only by the calculation or the owner's attestation"}]
    assert [(item["option"], item["rule"]) for item in given["eliminated"]] == [(O1, "1a")] and given["minority"] == given["cruxes"] == []
    assert given["attestations"] == []
    # Each verdict of the owner, in the Frame's order: a counted reading on the other side is kept beside it, one that does not count stays
    # set aside, and an unknown about its cell is listed there and asked no more. One that names no option is asked until every option is attested.
    asked = [KnownUnknown("A-U1", "How wide Amber prints.", "A", O1, "K1"), KnownUnknown("B-U1", "Who checks the labels.", "B", None, "K1")]
    frame, made = meeting("BBA", (reading("A", O1, "K1", "pass", handles=("E1",)), reading("B", O1, "K1", "pass", evidence="unverified"), reading("C", O1, "K1", "fail", handles=("E1",))),
                          attestations=[attest(O2, "K1", valid_until=VALUATION), attest(O1, "K1", "fail")], unknowns=[Unknown("U1", "Is the head wide enough?", False, O1, "K1")])
    given = sections(frame, board(made.seats, made.cells, attestations=made.attestations, unknowns=asked), [quote("A", O1, "K1", "E1", "labels up to 3 inches wide")])
    head, width = {"seat": None, "text": "Is the head wide enough?"}, {"seat": "A", "text": "How wide Amber prints."}
    checks = {"seat": "B", "text": "Who checks the labels."}
    claim = {"seat": "A", "option": O1, "criterion": "K1", "claim": "pass", "words": "A reads O1/K1 as pass",
             "quotes": [{"handle": "E1", "text": "labels up to 3 inches wide", "outcome": "verified"}]}
    assert given["attestations"] == [
        {"option": O1, "criterion": "K1", "verdict": "fail", "statement": "Owner: O1 fail K1", "valid_until": None, "against": [claim], "answers": [head, width]},
        {"option": O2, "criterion": "K1", "verdict": "pass", "statement": "Owner: O2 pass K1", "valid_until": VALUATION.isoformat(), "against": [], "answers": []}]
    assert [(item["seat"], item["why"]) for item in given["set_aside"]] == [("B", "raised without evidence")]
    assert texts(given, "next_actions") == ["Find out what seat B could not: “Who checks the labels.”"]
    given = sections(frame, board(made.seats, made.cells, attestations=[*made.attestations, attest(O3, "K1")], unknowns=asked))
    assert [item["answers"] for item in given["attestations"]] == [[head, width, checks], [checks], [checks]] and given["next_actions"] == []
    frame, made = meeting("BBA-")
    given = sections(frame, board([*made.seats[:2], seat("C", RANKINGS["A"], statement=words), made.seats[3]]))
    assert given["minority"] == [{"seat": "C", "lens": "Fit & alternatives", "top": O1, "statement": words}]
    assert [(item["option"], item["kind"], item["settle"]) for item in given["cruxes"]] == [
        (identity, "unknown", "a document from its own party or a neutral source, or the owner's attestation") for identity in (O1, O2)]
    assert given["positions"][3] == {"seat": "D", "lens": "Customer & people", "ranking": [], "first_choice": None, "vote": None, "voted": False, "statement": None}


# --- the record's text ----------------------------------------------------------------------------------------------------


def a_record() -> DecisionRecord:
    (frame, made), quotes, _ = SENTENCES["a majority, an option out by the seats' agreement and a criterion met"]
    return recorded(frame, made, quotes, pack=build_pack(frame, DOCUMENTS, valuation_date=VALUATION))


def test_a_record_cannot_be_changed_and_text_that_is_not_one_is_refused():
    record = a_record()
    body = record.body()
    assert set(body) == set(KEYS) and (body["record_schema"], body["spec"], body["valuation_date"], body["valuation_timezone"], body["degraded"]) == (
        "decision-record-v1", PIN, VALUATION.isoformat(), "America/Phoenix", [])
    assert body["board_sha256"] == body["decision"]["board_sha256"] and DecisionRecord.of({**body, "another": 1}) == record
    body["sections"]["reasons"].clear()
    assert record.body()["sections"]["reasons"] and record.record_sha256 == DecisionRecord(record.document).record_sha256
    with pytest.raises(FrozenInstanceError):
        record.document = "{}"
    whole, text = record.body(), record.document
    refused = {"not text": text.encode(), "a str subclass": type("Text", (str,), {})(text), "a NUL": text[:-1] + "\x00}", "not JSON": text[:-1], "a list": "[]",
               "spaces": json.dumps(whole, sort_keys=True, ensure_ascii=False), "escaped": json.dumps(whole, sort_keys=True, separators=(",", ":")),
               "keys out of order": json.dumps({"valuation_date": 1, **whole}, separators=(",", ":"), ensure_ascii=False), "NaN": text.replace('"degraded":[]', '"degraded":[NaN]'),
               "nested too deep": "[" * 100_000, "another schema": text.replace("decision-record-v1", "decision-record-v9"),
               "a key of another type": text.replace('"degraded":[]', '"degraded":{}'),
               "a key too many": json.dumps({**whole, "zz": 1}, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
               **{f"no {key}": json.dumps({name: value for name, value in whole.items() if name != key}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                  for key in KEYS}}
    accepted = []
    for name, value in refused.items():
        try:
            DecisionRecord(value)
            accepted.append(name)
        except InvalidRecord:
            pass
    assert accepted == []
    for values in ({key: value for key, value in whole.items() if key != "spec"}, {**whole, "spec": {1, 2}}, {**whole, "sections": {"reasons": float("nan")}}):
        with pytest.raises(InvalidRecord):
            DecisionRecord.of(values)


def test_a_section_that_fails_is_null_and_named_and_a_record_past_its_limit_loses_its_largest_sections_first(monkeypatch):
    (frame, made), quotes, _ = SENTENCES["a majority, an option out by the seats' agreement and a criterion met"]
    record, missing, _ = built(frame, made, quotes)
    whole = record.body()
    sizes = {name: len(json.dumps(section, ensure_ascii=False)) for name, section in whole["sections"].items()}
    order = sorted(sizes, key=lambda name: -sizes[name])
    assert missing == {} and list(whole["sections"]) == sorted(SECTIONS) and len(SECTIONS) == 14
    cut, missing, _ = built(frame, made, quotes, limit=len(record.document) - 1)
    assert missing == {order[0]: "too large"} and cut.body()["sections"] == {**whole["sections"], order[0]: None} and cut.body()["degraded"] == [order[0]]
    bare, missing, _ = built(frame, made, quotes, limit=len(json.dumps(whole["decision"], ensure_ascii=False)) + 1_000)
    assert set(missing.values()) == {"too large"} and order[:3] == [name for name in order if name in missing][:3]
    assert bare.body()["decision"] == whole["decision"] and bare.body()["degraded"] == [name for name in SECTIONS if name in missing]
    with pytest.raises(InvalidRecord):
        built(frame, made, quotes, limit=100)


def test_the_same_meeting_gives_the_same_bytes_under_two_hash_seeds():
    script = ("from backend.tests.council.record_support import clerk_request, golden_records\n"
              "print([(record.record_sha256, clerk_request(frame, pack, record, decision).clerk_packet.packet_sha256) for _, frame, pack, record, decision in golden_records()])")
    printed = [subprocess.run([sys.executable, "-c", script], env={**os.environ, "PYTHONHASHSEED": hash_seed, "PYTHONPATH": os.pathsep.join(sys.path)},
                              capture_output=True, text=True, timeout=120, check=True).stdout for hash_seed in ("0", "4242")]
    assert printed[0] == printed[1] and printed[0].count("(") == 40


# --- a meeting whose record is damaged ------------------------------------------------------------------------------------


@pytest.fixture
def app(tmp_path):
    made = application(tmp_path)
    yield made
    made.state.session_factory.kw["bind"].dispose()


def published(factory, run_id: str) -> list[dict]:
    with factory() as session:
        return [row.content for row in session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id))]


@pins("publish-store", "publish-validity", "stored-record", "publish-checks-board")
def test_the_hash_recomputes_from_the_published_report_and_is_the_journals(app):
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    drain(factory, registry(scripts("BBA")))
    (content,) = published(factory, run_id)
    with factory() as session:
        row = session.get(CouncilDecision, (run_id, 1))
        journal = [item.payload["record_sha256"] for item in session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "decision.recorded"))]
        assert council.stored_record(session, CouncilRunState.load(session, session.get(Run, run_id))).document == row.record
    assert DecisionRecord.of(content).record_sha256 == content["record_sha256"] == content["minutes"]["record_sha256"] == row.record_sha256 == journal[0]
    assert len(journal) == 1 and DecisionRecord.of(content).document == row.record


@pins("decide-decision", "clerk-not-asked")
def test_each_section_failing_degrades_only_itself_and_the_meeting_still_publishes(app, monkeypatch, caplog):
    factory = app.state.session_factory

    def run(suffix: str) -> dict:
        run_id = seed(factory, council_run_configuration(), suffix=suffix)
        drain(factory, registry(scripts("BBA")))
        with factory() as session:
            assert session.get(Run, run_id).status == "completed"
        return published(factory, run_id)[0]

    whole = run("whole")
    found = {}
    for name in SECTIONS:
        caplog.clear()
        with monkeypatch.context() as patch:
            patch.setitem(build.SECTIONS, name, lambda case: [][1])
            content = run(name)
        others = {key: value for key, value in content["sections"].items() if key not in (name, "sources")}
        found[name] = (content["sections"][name], content["degraded"], others == {key: whole["sections"][key] for key in others}, content["decision"]["status"],
                       [record.args[1:] for record in caplog.records if "has no section" in record.msg], content["minutes"]["template"], content["minutes"]["why"])
    # Without its headline a record gives a clerk nothing to copy it from, so code chooses; any other section costs only itself.
    assert found == {name: (None, [name], True, "majority", [(name, "IndexError")], name == "headline", "no_clerk_call" if name == "headline" else None)
                     for name in SECTIONS}
    caplog.clear()
    with monkeypatch.context() as patch:
        for name in ("lean", "questions"):
            patch.setitem(build.SECTIONS, name, lambda case: [][1])
        both = run("both")
    assert both["degraded"] == ["lean", "questions"] == [record.args[1] for record in caplog.records if "has no section" in record.msg]
    assert both["minutes"]["questions_for_owner"] == [] and both["minutes"]["template"] is False


def changed(row: CouncilDecision, edit, *, columns: bool = False) -> None:
    """The stored decision replaced by the record whose values ``edit`` changed, with its hash and, with ``columns``, every
    column that record gives."""
    body = json.loads(row.record)
    edit(body)
    record = DecisionRecord.of(body)
    for name, value in (council._columns(record) if columns else {"record": record.document, "record_sha256": record.record_sha256}).items():
        setattr(row, name, value)


def other_winner(body: dict) -> None:
    body["decision"].update(recommended=O1, agreement="2-1")
    body["sections"]["headline"].update(options=[O1], text="Majority 2-1 for O1: Option A · lower upfront")


def minority(body: dict) -> None:
    body["sections"]["minority"][0]["statement"] = "Seat C has come round to Option B."


def one_section(body: dict) -> None:
    body["sections"]["reasons"][0]["text"] = "3 votes were counted: 3 for Option B · lower recurring (seats A, B and C)."


def fewer_steps(body: dict) -> None:
    body["computed_from_step_ids"] = body["computed_from_step_ids"][:2]


def journaled(session, run_id: str, edit) -> None:
    """The stored decision and the hash in its journal event changed together."""
    row = session.get(CouncilDecision, (run_id, 1))
    changed(row, edit, columns=True)
    event = session.scalar(select(Event).where(Event.run_id == run_id, Event.event_type == "decision.recorded"))
    event.payload = {**event.payload, "record_sha256": row.record_sha256}


def stored(edit, **keywords):
    return lambda session, run_id: changed(session.get(CouncilDecision, (run_id, 1)), edit, **keywords)


def column(**values):
    def damage(session, run_id: str) -> None:
        row = session.get(CouncilDecision, (run_id, 1))
        for name, value in values.items():
            setattr(row, name, value(row) if callable(value) else value)
    return damage


def second_event(session, run_id: str) -> None:
    event = session.scalar(select(Event).where(Event.run_id == run_id, Event.event_type == "decision.recorded"))
    append_event(session, session.get(Run, run_id), "decision.recorded", dict(event.payload))


def event_without_hash(session, run_id: str) -> None:
    event = session.scalar(select(Event).where(Event.run_id == run_id, Event.event_type == "decision.recorded"))
    event.payload = {key: value for key, value in event.payload.items() if key != "record_sha256"}


def a_cell(session, run_id: str) -> None:
    session.get(CouncilCell, (run_id, "A", 1, O1, "K3")).verdict = "fail"


def sealed_answer(slot: str, **changes):
    def damage(session, run_id: str) -> None:
        step = session.scalar(select(Step).where(Step.run_id == run_id, Step.role_slot_id == slot))
        step.result_json = {**step.result_json, **changes}
    return damage


WAITS, OUT, KEPT = "the clerk's step waits", "its call is out", "its answer is kept"
#: Each damage with the moments it is done at.
DAMAGE = {"the record's text alone": (column(record=lambda row: row.record.replace("Majority 2-1", "Majority 3-0")), (WAITS,)),
          "a text that is no record": (column(record="{}"), (WAITS,)), "record_sha256 alone": (column(record_sha256="0" * 64), (WAITS,)),
          "a minority's words, with the hash": (stored(minority), (WAITS, OUT, KEPT)), "a section, with the hash": (stored(one_section), (WAITS, OUT, KEPT)),
          "the whole decision, with its columns": (stored(other_winner, columns=True), (WAITS, OUT, KEPT)),
          "recommended_option_id alone": (column(recommended_option_id=O1), (WAITS,)), "the step list's column alone": (column(computed_from_step_ids=[]), (WAITS,)),
          "a second decision.recorded event": (second_event, (WAITS,)), "an event without the hash": (event_without_hash, (WAITS,)),
          "the step list, with the columns and the journal": (lambda session, run_id: journaled(session, run_id, fewer_steps), (WAITS,)),
          "the decision, with the columns and the journal": (lambda session, run_id: journaled(session, run_id, minority), (KEPT,)),
          "a stored cell": (a_cell, (WAITS, KEPT)), "an opening's sealed answer": (sealed_answer("A", attempt_id="attempt_edited"), (WAITS,)),
          "the clerk's sealed answer": (sealed_answer("clerk", choice={"reasons": [1], "what_would_change": [], "next_steps": [], "questions_for_owner": []}), (KEPT,))}


class Damaging:
    """An adapter that does ``damage`` while the clerk's call is out."""

    def __init__(self, adapter, factory, damage):
        self.adapter, self.factory, self.damage, self.model = adapter, factory, damage, adapter.model

    def conservative_bound(self, request):
        return self.adapter.conservative_bound(request)

    def generate(self, request):
        with self.factory.begin() as session:
            self.damage(session, request.run_id)
        return self.adapter.generate(request)


@pins("stored-record", "stored-record-text", "stored-record-columns", "stored-record-journal", "publish-checks-record", "publish-checks-board", "publish-checks-clerk",
      "publish-refuses", "adr-unsealed-decision")
def test_a_decision_damaged_before_its_publication_publishes_nothing(app, monkeypatch):
    factory = app.state.session_factory
    found = {}
    for name, (damage, moments) in DAMAGE.items():
        for moment in moments:
            run_id = seed(factory, council_run_configuration(), suffix=f"damage{len(found)}")
            adapters = registry(scripts("BBA"))
            clerk = to_clerk(factory, run_id, adapters)
            if moment == WAITS:
                with factory.begin() as session:
                    damage(session, run_id)
            elif moment == OUT:
                execute_step(clerk, session_factory=factory, adapter_registry={vendor: Damaging(adapter, factory, damage) for vendor, adapter in adapters.items()})
            else:
                with monkeypatch.context() as patch:
                    # The receipt's own advance is held back, so that the damage lands between the kept answer and the publication.
                    patch.setattr(tasks, "_after_commit", lambda *arguments, **keywords: None)
                    assert execute_step(clerk, session_factory=factory, adapter_registry=adapters)["status"] == "persisted"
                with factory.begin() as session:
                    damage(session, run_id)
            drain(factory, adapters)
            with factory() as session:
                run = session.get(Run, run_id)
                found[(name, moment)] = (run.status, run.stop_reason, session.scalar(select(func.count()).select_from(ReportVersion).where(ReportVersion.run_id == run_id)),
                                         sum(request.stage == "minutes" for adapter in adapters.values() for request in adapter.requests))
    blocked = ("failed", "report_publication_blocked", 0)
    # A decision damaged while the clerk's step waits is refused at the claim too, so no clerk is asked; but the step list, changed
    # with its columns and its journal event, is compared with the steps used at the publication alone.
    unsent = {name for name in DAMAGE if name != "the step list, with the columns and the journal"}
    assert found == {(name, moment): (*blocked, 0 if moment == WAITS and name in unsent else 1) for name, (_, moments) in DAMAGE.items() for moment in moments}
