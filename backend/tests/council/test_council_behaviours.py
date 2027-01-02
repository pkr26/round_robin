"""The documented behaviour of database/council_models.py, database/columns.py, deliberation/spec.py and migration
b2bdcb365cfd, as data, and the tests that hold it to those modules' texts and code.

- ``BEHAVIOURS`` holds each behaviour that the docstrings and ``#:`` comments of the four modules state, by name: where
  it is stated, its exact words and the code that does it. A test names the behaviours it checks with ``pins``.
  test_each_behaviour_is_quoted_from_its_text_and_pinned_and_each_word_of_those_texts_is_in_a_behaviour_or_a_title checks
  the table by the rules of backend/tests/council/documented.py ``problems`` over the tests of TEST_MODULES, and that a
  test of MAIN_TEST_MODULES pins each behaviour.
- ``RULES`` holds rules that those behaviours state, each under the exact words of its behaviour that state it (its
  phrase), with a probe: a function that gives "refused" when the rule refuses a value, "passes" when it takes it, and
  otherwise what happened. A probe that builds a spec from a changed body or document counts only a SpecError whose
  message is the rule's, so a value another rule refuses first passes; the probe of a rule that takes no values, such as
  a hash or a comparison, gives what it finds (as "same" or "differs"). A rule's cases (``cases``) are: for a range, its
  edges, where each edge passes, one step past its high edge is refused, and so is one step below its low edge unless
  ``below`` is False because no value lies there, and a rule of whole numbers also refuses True and False; for a list,
  each of its words, which pass, and each value of ``outside``, which is refused, and where ``held`` names a module's
  tuple, that tuple must hold exactly those words in that order; the further values of ``cases``, each with what it must
  give; and for a rule with a ``domain``, each value the domain generates (see backend/tests/council/domains.py), with
  what its ``oracle``, written from the rule's sentence, gives for it.
  test_each_rule_of_the_documented_texts_passes_its_edges_and_refuses_one_step_past_them checks each rule's phrase,
  tuple and cases, and test_each_whole_number_range_takes_exactly_its_range draws whole numbers for the rules whose
  range is of whole-number values.
- ``CASES_ARE_THE_DOMAIN`` names the rules whose cases are their whole domain, ``ONE_SIDED`` those whose cases expect one
  outcome, and ``ROWS_HELD_ELSEWHERE`` the rows of BEHAVIOURS that no rule holds, each with why, and the latter with the
  tests that check it. test_each_documented_rule_is_checked_over_a_generated_domain_or_has_its_whole_domain_as_cases
  checks the ledgers against RULES and BEHAVIOURS (see its docstring).
- ``LITERAL_VALUES`` and test_each_constant_of_a_documented_rule_holds_exactly_its_literal_words hold each word list of
  database/council_models.py and of the migration, and the patterns and bounds of the rules of the three product
  modules, to literals.
- ``NAMED`` holds phrases of those behaviours that hold a number but state no rule of RULES, each with what pins it or
  why it states none. test_each_number_of_the_documented_texts_lies_in_a_rule_or_is_named fails on a number of a
  behaviour's words that lies in no phrase of a rule or of NAMED, and on a tuple of text of deliberation/spec.py that no
  rule holds.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Mapping
import copy
import dataclasses
from dataclasses import FrozenInstanceError, dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import functools
import hashlib
import inspect
import itertools
import json
from pathlib import Path
import re
import sys
from types import MappingProxyType, SimpleNamespace

from hypothesis import HealthCheck, given, settings, strategies as st
from sqlalchemy import false, func, select, text, update
from sqlalchemy.exc import StatementError

from backend.tests.council import domains as D
from backend.tests.council.documented import Behaviour, pinned, pins, problems
from backend.tests.council.schema_support import check_declaration_problems, classes, factory, mapped, migration, new_columns, seed
from backend.tests.council.simulator_support import Text, hostile_values
from round_robin.database import columns, council_models
from round_robin.database.council_models import (COUNCIL_MODELS, CouncilCell, CouncilDecision, CouncilFrame, CouncilFrameCriterion, CouncilFrameOption,
                                                 CouncilPosition, CouncilQuote, ProtocolSpecRow, one_of, purge_council_rows, record_spec, stored_spec)
from round_robin.deliberation import board, quotes, spec
from round_robin.deliberation.decide import RULE_VERSION
from round_robin.deliberation.packets import NEUTRAL, SeatCard
from round_robin.deliberation.schemas import SCHEMA_SHA256
from round_robin.deliberation.spec import SPECS, ProtocolSpec, SpecError, card_sha256, current_spec, pinned_spec, registry_with, spec_document, verify_spec
from round_robin.deliberation.vote import QUORUM
from round_robin.domain import frame

HERE = Path(__file__).resolve().parent

B = Behaviour
#: Each behaviour that the docstrings and ``#:`` comments of the four modules state, by name: where it is stated, its
#: words and the code that does it. A test names the behaviours it checks with ``pins``.
BEHAVIOURS = {
    # database/council_models.py
    "frame-root": B("council_models", "A council run's rows hang off its frame: ``frames`` holds at most one row for a run, and each other table but "
                                      "``protocol_specs`` reaches that row through foreign keys.", "council_models.CouncilFrame"),
    "database-refuses": B("council_models", "On PostgreSQL, and on SQLite with its foreign keys on (as database/session.py configure_database turns them on), "
                                            "the database itself refuses:", "council_models.CouncilCell"),
    "outside-frame": B("council_models", "a cell for an option or a criterion that is not one of its run's frame (composite foreign keys to "
                                         "``frame_options`` and ``frame_criteria``), and likewise a position's option, a decision's recommended option and "
                                         "a quote's cell;", "council_models.CouncilCell"),
    "own-step": B("council_models", "a cell, position or quote whose step is not a step of the same run, seat and round (a composite foreign key to "
                                    "``steps`` (id, run_id, role_slot_id, round)), or whose seat is not a seat of the run;", "council_models._to_step"),
    "lean-and-words": B("council_models", "a lean ``p`` outside 0 to 1, and a value outside its list in each of the 19 columns that a CHECK constraint keeps "
                                          "in a list of words, such as ``cells.verdict``;", "council_models.one_of"),
    "decision-rules": B("council_models", "a decision that recommends an option without a consensus or a majority, or the reverse, and one whose spec id and "
                                          "hash are not a stored spec's.", "council_models.CouncilDecision"),
    "check-names": B("council_models", "Each CHECK constraint is named ``ck_<table>_<rule>``.", "council_models._check"),
    "types-first": B("council_models", "Before the database sees a value, each column's type (database/columns.py) refuses one it does not take, when the "
                                       "value is bound and when it is assigned.", "council_models.check_assignments"),
    "values-tuples": B("council_models", "The ``*_VALUES`` tuples hold the words of those lists, and the migration keeps its own copy.",
                       "council_models.VERDICT_VALUES"),
    "purge-order": B("council_models", "``purge_council_rows`` deletes a set of runs' rows in an order the foreign keys allow,", "council_models.purge_council_rows"),
    "spec-rows": B("council_models", "and ``record_spec`` and ``stored_spec`` keep each spec's document under its id.", "council_models.record_spec"),
    "one-of": B("council_models.one_of", "The SQL condition that ``column`` holds one of ``values``; InvalidRow unless ``values`` is of exactly the type "
                                         "tuple and holds at least one value, and ``column`` and each value are of exactly the type str and hold 1 to 64 "
                                         "ASCII letters, digits, hyphens and underscores.", "council_models.one_of"),
    "spec-row": B("council_models.ProtocolSpecRow", "A spec's document, stored once under its id (deliberation/spec.py).", "council_models.ProtocolSpecRow"),
    "cell-row": B("council_models.CouncilCell", "One seat's verdict on one option and criterion in one round, from the step that wrote it.",
                  "council_models.CouncilCell"),
    "position-row": B("council_models.CouncilPosition", "One alternative of one seat's ranking in one round: its rank and the seat's lean ``p`` (None "
                                                        "without a lean).", "council_models.CouncilPosition"),
    "position-option": B("council_models.CouncilPosition", "``option_id`` is the alternative, or None for DEFER, which is not an option of the frame.",
                         "council_models.CouncilPosition"),
    "quote-row": B("council_models.CouncilQuote", "A quote a step's contribution gave from one evidence item, with the verifier's outcome "
                                                  "(deliberation/quotes.py); ``option_id`` and ``criterion_id`` name the cell it backs, or are both None for "
                                                  "a finding's quote.", "council_models.CouncilQuote"),
    "decision-row": B("council_models.CouncilDecision", "A computed decision of a run (one for each ``version``), the spec it was computed under, and its "
                                                        "record.", "council_models.CouncilDecision"),
    "purge": B("council_models.purge_council_rows", "Delete every council row of the runs ``run_ids`` names, a list of run ids; the stored specs stay, as "
                                                    "no run owns one.", "council_models.purge_council_rows"),
    "purge-refuses": B("council_models.purge_council_rows", "InvalidRow when ``run_ids`` is not a list of str, of exactly those types.",
                       "council_models.purge_council_rows"),
    "record-spec": B("council_models.record_spec", "Store a spec's document under its id, once: the row stored for its id when it holds the same hash, "
                                                   "document and protocol version; SpecError when the stored row holds others, or when ``spec`` is not of "
                                                   "exactly the type ProtocolSpec or does not hold a spec's document.", "council_models.record_spec"),
    "record-race": B("council_models.record_spec", "The insert runs in a savepoint, so a row another transaction stored first is read and compared "
                                                   "instead.", "council_models.record_spec"),
    "stored-spec": B("council_models.stored_spec", "The spec stored under ``spec_id``, built again from its stored document; SpecError when none is "
                                                   "stored, or the stored document does not hash to the stored hash or is not a valid spec of that id and "
                                                   "protocol version.", "council_models.stored_spec"),
    "row-limits": B("council_models.MAX_SPEC_DOCUMENT", "The longest spec document (deliberation/spec.py MAX_DOCUMENT) and the longest decision record a "
                                                        "row holds.", "council_models.MAX_RECORD"),
    "seat-letter": B("council_models.seat_id", "The seat's letter, which its cells', positions' and quotes' steps have as their role_slot_id.",
                     "council_models.CouncilSeat"),
    "purge-tables": B("council_models.COUNCIL_MODELS", "The council tables of a run, in an order the foreign keys allow rows to be deleted.",
                      "council_models.COUNCIL_MODELS"),
    # database/columns.py
    "bind-check": B("columns", "Each type checks a value when a statement binds it, before the database sees it, and raises InvalidRow for a value it does "
                               "not take; SQLAlchemy raises that as a ``sqlalchemy.exc.StatementError`` whose ``orig`` is the InvalidRow.", "columns._checking"),
    "assignment-check": B("columns", "After ``check_assignments(model)``, each such column of ``model`` also checks a value when it is assigned to an "
                                     "instance or given to its constructor, and raises InvalidRow there.", "columns.check_assignments"),
    "exact-types": B("columns", "Each type takes values of exactly the types below, not of a subclass, and each type but Json passes None on:",
                     "columns._Checked"),
    "text": B("columns", "Code(length, minimum=1) and Words(limit, minimum=1): a str of ``minimum`` to ``length`` (or ``limit``) characters, with no NUL "
                         "character and no surrogate code point;", "columns._text"),
    "text-bounds": B("columns", "their bounds are of exactly the type int, with 0 <= minimum <= limit <= 1,000,000;", "columns._bounds"),
    "whole": B("columns", "Whole and BigWhole: an int, not a bool, within a 32-bit or a 64-bit signed integer;", "columns._whole"),
    "lean": B("columns", "Lean: a Decimal, an int that is not a bool, or a str that Decimal reads, whose value is finite, has at most four decimal places "
                         "and is less than 10 in absolute value, so that NUMERIC(5, 4) holds it unrounded;", "columns.Lean"),
    "flag": B("columns", "Flag: a bool;", "columns.Flag"),
    "json": B("columns", "Json(kind): a list or a dict, as ``kind`` says, holding only None, bools, ints within a 64-bit signed integer, text with no NUL "
                         "character or surrogate code point, and lists and dicts with text keys, nested at most 32 deep, with at most 100,000 values in "
                         "all and at most 1,000,000 characters of compact JSON;", "columns.Json"),
    "instant": B("columns", "Instant: an aware datetime (its utcoffset() is not None) whose time in UTC falls within the years 1 to 9999, or a str of at "
                            "most 64 characters with no NUL character and no surrogate code point that datetime.fromisoformat reads as such a datetime; "
                            "it stores the value in UTC and gives it back with the UTC timezone.", "columns.Instant"),
    "type-fails-closed": B("columns", "Any other exception raised while a type checks a value is raised as InvalidRow.", "columns._checking"),
    "plain-types": B("columns", "With SQLAlchemy's own types instead, SQLite stores a NaN as NULL, and a float or over-long text as given, PostgreSQL "
                                "rounds a float bound to an integer column, and a lone surrogate in text raises UnicodeEncodeError on both.",
                     "columns._Checked"),
    "invalid-row": B("columns.InvalidRow", "A value a column of the Council's tables refuses before the database sees it, or an argument that a call of "
                                           "this module, or one_of or purge_council_rows (database/council_models.py), refuses.", "columns.InvalidRow"),
    "compare": B("columns._Checked", "The base of the types below: a value of another type than the stored one counts as a change, so it is bound and "
                                     "checked, and the comparison raises nothing.", "columns._Checked.compare_values"),
    "check-assignments": B("columns.check_assignments", "Make each column of ``model`` whose type is one of this module's check each value assigned to "
                                                        "it (see above);", "columns.check_assignments"),
    "check-assignments-refuses": B("columns.check_assignments", "InvalidRow when ``model`` is not a mapped class of database/models.py's Base.",
                                   "columns.check_assignments"),
    "unstorable": B("columns.UNSTORABLE", "A NUL character or a surrogate code point: the characters domain/frame.py ``storable`` refuses.",
                    "columns.UNSTORABLE"),
    # deliberation/spec.py
    "spec-identity": B("spec", "each Council protocol as immutable data, identified by the SHA-256 of its document.", "spec.ProtocolSpec"),
    "document": B("spec", "A ProtocolSpec is built from its document alone: the canonical JSON of a dict (``spec_document``: keys sorted, no spaces, "
                          "ASCII), at most 16,384 characters.", "spec._parsed"),
    "hash": B("spec", "``spec_hash`` is the SHA-256 of the document's bytes.", "spec.ProtocolSpec"),
    "keys": B("spec", "Its keys, each required and none other allowed:", "spec._keys"),
    "spec-id": B("spec", "``spec_id``: at most 64 characters: words of lower-case ASCII letters and digits joined by hyphens, the first beginning with a "
                         "letter, followed by ``-v`` and a version from 1 to 9999 with no leading zero, as in ``council-quick-v1``;", "spec.SPEC_ID"),
    "words": B("spec", "``protocol_version``: ``council-v1``; ``depth``: ``quick``; ``decision_rule``: deliberation/decide.py RULE_VERSION;",
               "spec.PROTOCOL_VERSIONS"),
    "seats": B("spec", "``seats``: one to five, lettered A, B and so on in order, each with a lens card that ``CARDS`` holds, named by its lens and "
                       "version, with the card's SHA-256 (``card_sha256``);", "spec.SpecSeat"),
    "gates": B("spec", "``gates``: the ``quorum``, which is deliberation/vote.py QUORUM and at most the number of seats, and ``owner_pauses``, 0 or 1;",
               "spec.Gates"),
    "stages": B("spec", "``stages``: ``opening``, then optionally ``minutes``, each with its contract (deliberation/schemas.py) and the contract's "
                        "pinned SHA-256, its ``calls`` (one for each seat at the opening, one at the minutes), its ``effort`` (low, medium or high), "
                        "``max_output_tokens`` (1 to 1,000,000), ``ceiling_seconds`` (1 to 3,600), and its ``repairs`` and ``failovers`` for each "
                        "contribution (0 or 1);", "spec.Stage"),
    "active": B("spec", "``active_seconds``: 1 to 86,400, and at least each stage's ceiling.", "spec._check"),
    "numbers": B("spec", "Every number is a JSON whole number checked by one function, ``_whole``.", "spec._whole"),
    "spec-fails-closed": B("spec", "ProtocolSpec, its parts (SpecSeat, Gates and Stage), card_sha256, spec_document, registry_with, current_spec, "
                                   "pinned_spec and ProtocolSpec.stage raise SpecError for an argument's value they refuse, and in place of any other "
                                   "Exception raised inside them;", "spec._refusing"),
    "arity": B("spec", "ProtocolSpec, its parts and verify_spec raise TypeError when their arguments do not match their parameters;", "spec.ProtocolSpec"),
    "verify": B("spec", "verify_spec returns False where pinned_spec raises SpecError.", "spec.verify_spec"),
    "pin": B("spec", "A council run is to pin ``ProtocolSpec.pin`` (its protocol version, id and hash), and ``pinned_spec`` gives the released spec a "
                     "run's configuration pins.", "spec.pinned_spec"),
    "released": B("spec", "``SPECS`` holds the released specs by id, and ``registry_with`` refuses an id it already holds, so a change to a spec is "
                          "released as a new spec with a new id.", "spec.registry_with"),
    "spec-error": B("spec.SpecError", "A protocol spec, or a part of one, that breaks a rule of this module, or a call of it given an argument it "
                                      "refuses.", "spec.SpecError"),
    "card-hash": B("spec.card_sha256", "The SHA-256 of a lens card's lens, version, text and findings, as canonical JSON.", "spec.card_sha256"),
    "spec-seat": B("spec.SpecSeat", "A seat of a spec: its letter and its lens card.", "spec.SpecSeat"),
    "spec-stage": B("spec.Stage", "A stage of a spec: its contract, its calls, its effort and output cap, its time ceiling, and the repairs and failovers "
                                  "each of its contributions may take.", "spec.Stage"),
    "spec-type": B("spec.ProtocolSpec", "A protocol spec: its document, exactly as given, and the values read from it (see the module's docstring).",
                   "spec.ProtocolSpec"),
    "spec-equal": B("spec.ProtocolSpec", "Two specs are equal when their documents are.", "spec.ProtocolSpec"),
    "pin-keys": B("spec.ProtocolSpec.pin", "What a council run is to pin: its protocol version, its id and its hash.", "spec.ProtocolSpec.pin"),
    "stage-of": B("spec.ProtocolSpec.stage", "The stage of that name; SpecError when the spec has none.", "spec.ProtocolSpec.stage"),
    "canonical": B("spec.spec_document", "The canonical JSON of a dict (keys sorted, no spaces, ASCII), the form a spec's document takes.",
                   "spec.spec_document"),
    "registry-with": B("spec.registry_with", "``registry`` with ``specs`` added, as a new immutable mapping; SpecError for an id it already holds or that "
                                             "``specs`` repeats, so it never replaces a spec.", "spec.registry_with"),
    "current": B("spec.current_spec", "The released spec a council run of ``depth`` started now is to pin; SpecError for a depth with none.",
                 "spec.current_spec"),
    "pinned": B("spec.pinned_spec", "The released spec a run's configuration pins: the spec of ``registry`` (by default ``SPECS``) whose pin equals the "
                                    "configuration's protocol_version, spec_id and spec_hash.", "spec.pinned_spec"),
    "pinned-fails-closed": B("spec.pinned_spec", "SpecError when the configuration pins none of them, or pins an id with another hash or protocol version, "
                                                 "so an unknown or altered pin fails closed.", "spec.pinned_spec"),
    "verify-spec": B("spec.verify_spec", "Whether the configuration pins a released spec exactly (``pinned_spec``).", "spec.verify_spec"),
    "depths": B("spec.DEPTHS", "The depths whose stages have contracts: Standard and Deep's exchange stages have none yet.", "spec.DEPTHS"),
    "stage-order": B("spec.STAGES", "Each stage, in the order a spec lists them, with the contract its contributions answer.", "spec.STAGES"),
    "maxima": B("spec.MAX_OUTPUT_TOKENS", "The largest output cap, time ceiling and active time a spec may state.", "spec.MAX_OUTPUT_TOKENS"),
    "pin-keys-tuple": B("spec.PIN_KEYS", "What a run's configuration pins of its spec.", "spec.PIN_KEYS"),
    "cards": B("spec.CARDS", "The lens cards a seat may hold, by lens and version.", "spec.CARDS"),
    "quick-v1": B("spec._COUNCIL_QUICK_V1", "council-quick-v1's document: three seats with the neutral card (deliberation/packets.py NEUTRAL) and one "
                                            "opening stage, with Quick's effort and output cap for an opening (IMPROVEMENT_PLAN 4.3: low, 16,000), its "
                                            "ceiling (4.5: the least of 240 s and 20 s + 16,000 / 50 s), Quick's active time (2.9: 5 minutes) and "
                                            "board-decision-v2's quorum (2.8, rule 2); it has no minutes stage, and no repair, failover or owner pause.",
                  "spec._COUNCIL_QUICK_V1"),
    "quick-v2": B("spec._COUNCIL_QUICK_V2", "council-quick-v2's document (docs/adr/0030): council-quick-v1's with a minutes stage, one call of the clerk with one "
                                            "repair and no failover, at the clerk's effort and output cap (IMPROVEMENT_PLAN 4.3: low, 8,000) and ceiling (4.5: "
                                            "180 s).", "spec._COUNCIL_QUICK_V2"),
    "specs": B("spec.SPECS", "The released specs, by id.", "spec.SPECS"),
    "never-edit": B("spec.SPECS", "Never edit or remove one: a council run is to execute the spec it pinned.", "spec.SPECS"),
    "current-specs": B("spec.CURRENT_SPECS", "The spec a new council run of each depth is to pin.", "spec.CURRENT_SPECS"),
    # migration b2bdcb365cfd
    "revision": B("council_tables_migration", "Revision ID: b2bdcb365cfd Revises: 6682d49e23b1", "council_tables_migration.revision"),
    "creates": B("council_tables_migration", "Creates protocol_specs, frames, frame_options, frame_criteria, seats, cells, positions, quotes and decisions "
                                             "(IMPROVEMENT_PLAN 3.3; database/council_models.py), adds the nullable columns contract_version, packet_sha256 "
                                             "and peer_order_seed to steps, each with its CHECK constraint, and the unique index uq_step_contribution on "
                                             "steps (id, run_id, role_slot_id, round) that the council tables' composite foreign keys to their steps name.",
                 "council_tables_migration.upgrade"),
    "no-row-changed": B("council_tables_migration", "It changes no existing row.", "council_tables_migration.upgrade"),
    "downgrade": B("council_tables_migration", "The downgrade drops them all.", "council_tables_migration.downgrade"),
    "own-copies": B("council_tables_migration", "The word lists below are this revision's own copies, so a later change to the product modules cannot "
                                                "change what it creates;", "council_tables_migration.VERDICT_VALUES"),
    "copies-checked": B("council_tables_migration", "backend/tests/council/test_council_schema.py checks that they equal database/council_models.py's.",
                        "council_tables_migration.VERDICT_VALUES"),
    "drop-order": B("council_tables_migration.TABLES", "The tables this revision creates, in the order the downgrade drops them.",
                    "council_tables_migration.TABLES"),
}
#: The headings of those texts, which state no behaviour.
TITLES = [("council_models", "The Council's typed tables (IMPROVEMENT_PLAN 3.3; migration b2bdcb365cfd)."),
          ("columns", "Column types for the Council's tables (database/council_models.py) and the three council columns of ``steps``."),
          ("spec", "Protocol specs (IMPROVEMENT_PLAN 3.5):"),
          ("council_tables_migration", "Add the Council's tables and the three council columns of steps.")]
MODULES = {"council_models": council_models, "columns": columns, "spec": spec, "council_tables_migration": migration()}
#: The test modules whose tests pin behaviours: those of the main suite, then the PostgreSQL module, which runs in the
#: integration profile.
MAIN_TEST_MODULES = (HERE / "test_council_schema.py", HERE / "test_council_migration.py", HERE / "test_spec_registry.py", HERE / "test_council_behaviours.py")
TEST_MODULES = (*MAIN_TEST_MODULES, HERE.parent / "integration" / "test_council_tables_postgres.py")


def test_each_behaviour_is_quoted_from_its_text_and_pinned_and_each_word_of_those_texts_is_in_a_behaviour_or_a_title():
    """The rules of backend/tests/council/documented.py ``problems`` on BEHAVIOURS, over the four modules and the tests of
    TEST_MODULES; and each behaviour is pinned by a test of MAIN_TEST_MODULES, not only by the PostgreSQL module."""
    assert problems(BEHAVIOURS, TITLES, MODULES, TEST_MODULES) == []
    main, _ = pinned(MAIN_TEST_MODULES)
    assert set(BEHAVIOURS) - {name for names in main.values() for name in names} == set()


# --- RULES: rules the behaviours state, each over its edges, its words or a generated domain ------------------------


@dataclass(frozen=True)
class Rule:
    """A rule that a behaviour states (see the module's docstring). ``numeric`` marks a range of whole-number values, not of
    lengths, so that any int may be probed; ``whole`` adds True and False as refused values. ``domain`` gives generated
    (label, value) pairs and ``oracle`` what the rule must give for each value, as the rule's sentence says."""

    behaviour: str
    phrase: str
    probe: Callable[[object], str]
    low: object = None
    high: object = None
    step: object = 1
    below: bool = True
    whole: bool = False
    numeric: bool = False
    words: tuple = ()
    held: str | None = None
    outside: tuple = ()
    cases: tuple = ()
    domain: Callable[[], list] | None = None
    oracle: Callable[[object], str] | None = None


V1 = SPECS["council-quick-v1"]
BODY = json.loads(V1.document)
#: A minutes stage that fits after council-quick-v1's opening: the meeting's 300 s hold its 60 s ceiling and the opening's 240 s.
MINUTES = {"calls": 1, "ceiling_seconds": 60, "contract": "rr_minutes_v1", "contract_sha256": SCHEMA_SHA256["rr_minutes_v1"], "effort": "low",
           "failovers": 0, "max_output_tokens": 8000, "repairs": 0, "stage": "minutes"}
#: Two specs of these tests alone: no release takes an id from council-quick-v901 on.
V902 = ProtocolSpec(spec_document({**BODY, "spec_id": "council-quick-v902", "stages": [BODY["stages"][0], MINUTES]}))
V903 = ProtocolSpec(spec_document({**BODY, "spec_id": "council-quick-v903"}))
#: council-quick-v1's body with 301 s of active time: a valid spec of council-quick-v1's id with another document.
EDITED = ProtocolSpec(spec_document({**BODY, "active_seconds": 301}))
#: A value for a key of a spec's body (see ``keyed``) that removes the key.
DROP = "<the key removed>"
verdict = D.verdict


def _outcome(attempt: Callable[[], object], refusal: type, pattern: str | None = None) -> str:
    """"refused" when ``attempt`` raises ``refusal`` (with a message ``pattern`` matches, if given), "passes" when it returns
    or raises another ``refusal``, and what else it raised."""
    try:
        attempt()
    except refusal as error:
        return "refused" if pattern is None or re.search(pattern, str(error)) else "passes"
    except Exception as error:  # noqa: BLE001 - reported to the test
        return f"raised {type(error).__name__}"
    return "passes"


def spec_probe(pattern: str, change: Callable[[dict, object], None]) -> Callable[[object], str]:
    """A probe that builds a spec from council-quick-v1's body with ``change(body, value)`` made: "refused" for a SpecError
    whose message ``pattern`` matches; "passes" when the spec is built or another rule refuses it."""
    def probe(value) -> str:
        body = copy.deepcopy(BODY)
        change(body, value)
        return _outcome(lambda: ProtocolSpec(spec_document(body)), SpecError, pattern)
    return probe


def document_probe(pattern: str) -> Callable[[object], str]:
    """A probe of ProtocolSpec(value) like spec_probe's; an int is a length: of the canonical JSON of a dict that is no spec
    from 8 characters, and of that many "{" below."""
    def probe(value) -> str:
        if type(value) is int:
            value = '{"x":"' + "a" * (value - 8) + '"}' if value >= 8 else "{" * value
        return _outcome(lambda: ProtocolSpec(value), SpecError, pattern)
    return probe


def _at(body, path):
    for key in path:
        body = body[key]
    return body


def at(*path) -> Callable[[dict, object], None]:
    """A change that sets the value at ``path`` of a spec's body."""
    def change(body, value):
        _at(body, path[:-1])[path[-1]] = value
    return change


def keyed(body, value):
    """value: a path of keys in a spec's body, then the value for the last of them, or DROP to remove it; or (a path, a tuple
    of (key, the key whose value it takes)), the object at the path's keys."""
    if len(value) == 2 and type(value[1]) is tuple:
        path, pairs = value
        holder = _at(body, path)
        replaced = {key: holder[source] for key, source in pairs}
        holder.clear()
        holder.update(replaced)
        return
    *path, what = value
    holder = _at(body, path[:-1])
    if what == DROP:
        del holder[path[-1]]
    else:
        holder[path[-1]] = what


def seats_of(body, value):
    """value: a number of seats (lettered A to E, then from A again), their letters, or another value for the seats; with one
    opening call for each seat."""
    if type(value) is int:
        value = tuple((spec.LETTERS * 2)[:value])
    if type(value) is tuple:
        body["seats"] = [{**BODY["seats"][0], "seat": letter} for letter in value]
        body["stages"][0]["calls"] = max(len(value), 1)
    else:
        body["seats"] = value


def calls_for(body, value):
    """value: the opening's calls for council-quick-v1's three seats, or (a number of seats, the opening's calls)."""
    count, calls = value if type(value) is tuple else (3, value)
    body["seats"] = [{**BODY["seats"][0], "seat": letter} for letter in spec.LETTERS[:count]]
    body["stages"][0]["calls"] = calls


def stages_of(body, value):
    """value: a number of stages (the opening, then minutes stages), their names (a name of no stage as the opening under
    that name), or another value for the stages; with 3,600 s of active time."""
    if type(value) is int:
        value = ("opening", *("minutes",) * (value - 1)) if value else ()
    if type(value) is tuple:
        known = {"opening": BODY["stages"][0], "minutes": MINUTES}
        body["stages"] = [copy.deepcopy(known.get(name, {**BODY["stages"][0], "stage": name})) for name in value]
    else:
        body["stages"] = value
    body["active_seconds"] = 3_600


def with_minutes(change):
    """``change`` made to council-quick-v1's body with MINUTES after its opening."""
    def changed(body, value):
        body["stages"] = [body["stages"][0], copy.deepcopy(MINUTES)]
        change(body, value)
    return changed


def with_longer_minutes(body, value):
    """value: the active time of council-quick-v1's body with MINUTES after its opening, its ceiling 270 s to the opening's 240 s."""
    body["stages"], body["active_seconds"] = [body["stages"][0], {**MINUTES, "ceiling_seconds": 270}], value


def spec_id_of_length(body, length):
    body["spec_id"] = "c" * (length - 3) + "-v1"


def versioned(body, number):
    body["spec_id"] = f"council-quick-v{number}"


def calling(call) -> Callable[[object], str]:
    """A probe of ``call(value)``, a call of deliberation/spec.py: "refused" for SpecError."""
    return lambda value: _outcome(lambda: call(value), SpecError)


def frozen(value) -> str:
    """"refused" when setting a field of a spec or of a part of one to the value it has, or deleting it, raises
    FrozenInstanceError. value: the spec or part, whose first field is set; or (it, a field's name, "set" or "deleted")."""
    part, name, how = value if type(value) is tuple else (value, next(item for item in ("document", "seat", "quorum", "stage") if hasattr(value, item)), "set")
    try:
        if how == "set":
            setattr(part, name, getattr(part, name))
        else:
            delattr(part, name)
    except FrozenInstanceError:
        return "refused"
    return "passes"


def bound(kind) -> Callable[[object], str]:
    """A probe that binds a value with the column type ``kind``: "refused" for InvalidRow, "passes" when it gives the value
    back unchanged (a Lean as the Decimal of the value, an Instant as the same instant with the UTC timezone)."""
    def probe(value) -> str:
        try:
            taken = kind.process_bind_param(value, None)
        except columns.InvalidRow:
            return "refused"
        except Exception as error:  # noqa: BLE001 - reported to the test
            return f"raised {type(error).__name__}"
        if value is None:
            same = taken is None
        elif isinstance(kind, columns.Lean):
            same = type(taken) is Decimal and taken == Decimal(value)
        elif isinstance(kind, columns.Instant):
            moment = datetime.fromisoformat(value) if type(value) is str else value
            same = type(taken) is datetime and taken.tzinfo is timezone.utc and taken.replace(tzinfo=None) == D.utc_of(moment)
        else:
            same = type(taken) is type(value) and taken == value
        return "passes" if same else f"gave {taken!r:.60}"
    return probe


def of_length(probe, character: str = "A") -> Callable[[object], str]:
    """``probe`` of a text of a length: of ``character``, or value: (a length, the character)."""
    return lambda value: probe(value[1] * value[0] if type(value) is tuple else character * value)


def each_bound(value) -> str:
    """value: (a column type, a value): ``bound(type)(value)``."""
    return bound(value[0])(value[1])


def constructed(make) -> Callable[[object], str]:
    """A probe of ``make(value)``: "refused" for InvalidRow."""
    return lambda value: _outcome(lambda: make(value), columns.InvalidRow)


def nested(depth: int, kind: type = list):
    """A list (or dict) nested ``depth`` deep: [] or {} is 1 deep."""
    value = kind()
    for _ in range(depth - 1):
        value = [value] if kind is list else {"k": value}
    return value


def alternating(depth: int, first: type):
    """Lists and dicts nested ``depth`` deep, one inside the other in turn, ``first`` outermost."""
    layers = [list if (index % 2 == 0) == (first is list) else dict for index in range(depth)]
    value = layers[-1]()
    for layer in reversed(layers[:-1]):
        value = [value] if layer is list else {"k": value}
    return value


def deep(value) -> str:
    """value: a depth, or (a depth, the kind outermost): ``bound`` of Json(list), or of Json(dict) for dicts outermost, of
    lists (or of lists and dicts in turn) nested that deep."""
    depth, first = value if type(value) is tuple else (value, None)
    return bound(columns.Json(first or list))(nested(depth) if first is None else alternating(depth, first))


def deep_dict(value) -> str:
    depth, first = value if type(value) is tuple else (value, None)
    return bound(columns.Json(dict))(nested(depth, dict) if first is None else alternating(depth, first))


def of_count(value) -> str:
    """value: a number of values, or (a shape, a number): bound by Json of a flat list of that many values in all, of a flat
    dict (whose keys do not count), or of a list of one-item lists."""
    shape, count = value if type(value) is tuple else ("a flat list", value)
    if shape == "a flat dict":
        return bound(columns.Json(dict))(dict.fromkeys(itertools.islice(SHORT_KEYS, count - 1), 0))
    if shape == "a list of one-item lists":
        return bound(columns.Json(list))([[index] for index in range((count - 1) // 2)] + [0] * ((count - 1) % 2))
    return bound(columns.Json(list))(list(range(count - 1)))


#: Keys of three letters or digits, so that the compact JSON of a dict of 100,000 of them is under 1,000,000 characters.
SHORT_KEYS = tuple("".join(item) for item in itertools.product("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", repeat=3))
#: The compact JSON of each filler of of_characters, by how many characters it takes.
WIDTHS = {"é": 1, '"': 2, "\\": 2, "\x01": 6}


def of_characters(count: int, filler: str = "é") -> dict:
    """A dict whose compact JSON, as ensure_ascii=False writes it, has ``count`` characters: with commas, colons and text of
    ``filler`` (each taking WIDTHS[filler] characters) and letters, so that each counts."""
    room = count - 14
    value = {"k": [filler * (room // WIDTHS[filler]) + "a" * (room % WIDTHS[filler]), "b"]}
    assert len(json.dumps(value, ensure_ascii=False, separators=(",", ":"))) == count
    return value


def characters(value) -> str:
    """value: a number of characters, or (a filler, a number): bound by Json(dict) of_characters."""
    filler, count = value if type(value) is tuple else ("é", value)
    return bound(columns.Json(dict))(of_characters(count, filler))


def json_int(value) -> str:
    """value: an int, or (a shape, an int): bound by Json as a list's item, an object's value or an item two deep."""
    shape, number = value if type(value) is tuple else ("a list's item", value)
    kind, held = {"a list's item": (list, [number]), "an object's value": (dict, {"k": number}), "an item two deep": (list, [[number]])}[shape]
    return bound(columns.Json(kind))(held)


def iso_of_length(length: int, separator: str = "T") -> str:
    return "2026-12-20" + separator + "10:00:00." + "1" * (length - 26) + "+00:00"


def instant_of_length(value) -> str:
    """value: a length, or (a length, the separator of date and time): bound by Instant of an ISO text that long."""
    length, separator = value if type(value) is tuple else (value, "T")
    return bound(columns.Instant())(iso_of_length(length, separator))


def round_trip(value) -> str:
    """"passes" when an Instant binds ``value`` as its time in UTC, by arithmetic on its naive time and offset, with the UTC
    timezone, and reads that stored value back the same; "refused" for InvalidRow."""
    kind = columns.Instant()
    try:
        stored = kind.process_bind_param(value, None)
    except columns.InvalidRow:
        return "refused"
    taken, expected = kind.process_result_value(stored, None), D.utc_of(value)
    return "passes" if all(item.tzinfo is timezone.utc and item.replace(tzinfo=None) == expected for item in (stored, taken)) else f"gave {stored!r}, {taken!r}"


def read_back(value) -> str:
    """"passes" when an Instant reads ``value``, as a database gives one in its session's timezone or (SQLite) naive in UTC,
    as its time in UTC with the UTC timezone."""
    taken = columns.Instant().process_result_value(value, None)
    expected = value if value.tzinfo is None else D.utc_of(value)
    return "passes" if taken.tzinfo is timezone.utc and taken.replace(tzinfo=None) == expected else f"gave {taken!r}"


def assigned(value) -> str:
    """value: (a model, a key, a value given, the value held): "passes" when a new instance holds that after the value is
    assigned to the key, and one built with it does too; "refused" for InvalidRow."""
    model, key, given, held = value

    def holds(row) -> bool:
        found = getattr(row, key)
        return type(found) is type(held) and found == held and getattr(found, "tzinfo", None) is getattr(held, "tzinfo", None)
    try:
        row = model()
        setattr(row, key, given)
        built = model(**{key: given})
    except columns.InvalidRow:
        return "refused"
    return "passes" if holds(row) and holds(built) else f"held {getattr(row, key)!r:.60} and {getattr(built, key)!r:.60}"


def column(model, key) -> Callable[[object], str]:
    """A probe of text assigned to ``key`` of a new ``model``: of a length of "A", or value: (a length, the character);
    "refused" for InvalidRow."""
    return lambda value: _outcome(lambda: setattr(model(), key, value[1] * value[0] if type(value) is tuple else "A" * value), columns.InvalidRow)


class _Database:
    """The SQLite database of test_each_rule_of_the_documented_texts_passes_its_edges_and_refuses_one_step_past_them, for the
    probes that store rows."""

    made = None


class _Undo(Exception):
    """Rolls back what a probe stored."""


def _stored(*rows) -> None:
    """Make ``rows`` the only rows of protocol_specs."""
    with _Database.made.begin() as session:
        session.execute(text("DELETE FROM protocol_specs"))
        session.add_all(rows)


def _row(**changes) -> ProtocolSpecRow:
    return ProtocolSpecRow(**{"spec_id": V1.spec_id, "spec_hash": V1.spec_hash, "protocol_version": V1.protocol_version, "body": V1.document, **changes})


def statement(value) -> str:
    """value: (a model, a key, a value): an UPDATE of no row of the model's table that binds the value to the key, rolled
    back: "refused" for a StatementError whose ``orig`` is an InvalidRow."""
    model, key, given = value
    with _Database.made() as session:
        try:
            session.execute(update(model).where(false()).values({key: given}))
            found = "passes"
        except StatementError as error:
            found = "refused" if type(error.orig) is columns.InvalidRow else f"raised StatementError of {type(error.orig).__name__}"
        session.rollback()
    return found


def recorded_over(changes: dict) -> str:
    """record_spec(council-quick-v1) when the stored row is council-quick-v1's with ``changes`` made, with SQLite's CHECK
    constraints off while they are made: "refused" for its SpecError."""
    _stored(_row())
    with _Database.made.begin() as session:
        if changes:
            session.execute(text("PRAGMA ignore_check_constraints = ON"))
            session.execute(update(ProtocolSpecRow).where(ProtocolSpecRow.spec_id == V1.spec_id).values(changes))
            session.execute(text("PRAGMA ignore_check_constraints = OFF"))
    with _Database.made.begin() as session:
        return _outcome(lambda: record_spec(session, V1), SpecError, "stored with another document")


def recorded_again_over(changes: dict) -> str:
    """record_spec(council-quick-v1) twice in one session that holds the first call's row, with ``changes`` made to the stored
    row in between, unseen by the session's copy: "refused" for the second call's SpecError."""
    _stored()
    with _Database.made.begin() as session:
        # The session keeps its copy of the row only while something holds it: its identity map is weak.
        held = record_spec(session, V1)
        if changes:
            session.execute(update(ProtocolSpecRow).where(ProtocolSpecRow.spec_id == V1.spec_id).values(changes).execution_options(
                synchronize_session=False))
        found = _outcome(lambda: record_spec(session, V1), SpecError, "stored with another document")
        del held
        return found


def recording(value) -> str:
    """record_spec(session, value) in a transaction that is rolled back: "refused" for its SpecError."""
    _stored()
    with _Database.made() as session:
        found = _outcome(lambda: record_spec(session, value), SpecError)
        session.rollback()
        return found


def stored_under_id_of(length: int) -> str:
    """stored_spec for an id of ``length`` characters, once record_spec has stored the spec of that id, if one can be built:
    "passes" when it gives that spec, "refused" for its SpecError."""
    spec_id = "c" * (length - 3) + "-v1"
    try:
        built = ProtocolSpec(spec_document({**BODY, "spec_id": spec_id}))
    except SpecError:
        built = None
    _stored()
    if built is not None:
        with _Database.made.begin() as session:
            record_spec(session, built)
    with _Database.made() as session:
        try:
            return "passes" if stored_spec(session, spec_id) == built else "gave another spec"
        except SpecError:
            return "refused"


def stored_with(changes: dict) -> str:
    """stored_spec(council-quick-v1) when its stored row is council-quick-v1's with ``changes`` made, stored with SQLite's
    CHECK constraints off: "refused" for its SpecError."""
    with _Database.made.begin() as session:
        session.execute(text("DELETE FROM protocol_specs"))
        session.execute(text("PRAGMA ignore_check_constraints = ON"))
        session.add(_row(**changes))
        session.flush()
        session.execute(text("PRAGMA ignore_check_constraints = OFF"))
    with _Database.made() as session:
        return _outcome(lambda: stored_spec(session, V1.spec_id), SpecError)


def stored_without(key: str) -> str:
    """What ``key`` of a cell of a seeded run reads back as when the cell is stored without it, in a transaction that is
    rolled back."""
    held = None
    _stored()
    try:
        with _Database.made.begin() as session:
            run = seed(session, "run_council_rules")
            # Seat A's cell of the second option and first criterion: no quote names it.
            identity = (run.run_id, "A", 1, run.frame.option_ids[1], run.frame.criterion_ids[0])
            cell = session.get(CouncilCell, identity)
            fields = {name: getattr(cell, name) for name in ("run_id", "seat_id", "round", "option_id", "criterion_id", "step_id", "verdict", "evidence",
                                                              "party", "reason", "handles", "decisive") if name != key}
            session.delete(cell)
            session.flush()
            session.add(CouncilCell(**fields))
            session.flush()
            session.expire_all()
            held = getattr(session.get(CouncilCell, identity), key)
            raise _Undo
    except _Undo:
        pass
    return f"reads back as {held!r}"


#: The runs purged() seeds.
PURGED_RUNS = ("run_purge_a", "run_purge_b", "run_purge_c")


def _council_counts(session, run_id: str) -> dict[str, int]:
    return {model.__tablename__: session.scalar(select(func.count()).select_from(model).where(model.run_id == run_id)) for model in COUNCIL_MODELS}


def purged(run_ids) -> str:
    """What purge_council_rows(run_ids) leaves of the three seeded runs of PURGED_RUNS, in a transaction that is rolled back:
    for each, "purged" when none of its council rows is left and "kept" when each is; and how many specs are stored."""
    _stored()
    with _Database.made() as session:
        try:
            for run_id in PURGED_RUNS:
                seed(session, run_id)
            before = {run_id: _council_counts(session, run_id) for run_id in PURGED_RUNS}
            purge_council_rows(session, run_ids)
            session.flush()
            states = []
            for run_id in PURGED_RUNS:
                after = _council_counts(session, run_id)
                states.append("purged" if not any(after.values()) else "kept" if after == before[run_id] else f"partly purged {after}")
            return f"{', '.join(states)}; {session.scalar(select(func.count()).select_from(ProtocolSpecRow))} spec stored"
        finally:
            session.rollback()


def purge_of(run_ids) -> str:
    """What the purge of PURGED_RUNS must leave when ``run_ids`` are purged (the purge rule's sentence)."""
    return f"{', '.join('purged' if run_id in run_ids else 'kept' for run_id in PURGED_RUNS)}; 1 spec stored"


class _Statements:
    """A session that takes the statements purge_council_rows makes and runs none."""

    def execute(self, statement):
        return None


class _Int(int):
    pass


class _Decimal(Decimal):
    pass


class _Moment(datetime):
    pass


class _Items(list):
    pass


class _Object(dict):
    pass


class _Card(SeatCard):
    pass


class _Spec(ProtocolSpec):
    pass


class _NoOffset(timezone.__base__):
    """A tzinfo whose utcoffset is None: Python counts a datetime with it as naive."""

    def utcoffset(self, moment):
        return None

    def dst(self, moment):
        return None

    def tzname(self, moment):
        return None


class _CardLike:
    """An object with a lens card's fields that is not a SeatCard."""

    lens, version, text, findings = NEUTRAL.lens, NEUTRAL.version, NEUTRAL.text, NEUTRAL.findings


class _Gettable:
    """An object with a mapping's ``get`` that is not a Mapping."""

    def __init__(self, values):
        self.values = values

    def get(self, key, default=None):
        return self.values.get(key, default)


def _seat(letter: str = "A", **changes) -> dict:
    return {**BODY["seats"][0], "seat": letter, **changes}


#: What a registry of registry_with is mutated with.
MUTATIONS = {"set": lambda made: made.__setitem__("council-other-v1", V902), "delete": lambda made: made.__delitem__(V1.spec_id),
             "update": lambda made: made.update({"council-other-v1": V902}), "pop": lambda made: made.pop(V1.spec_id),
             "popitem": lambda made: made.popitem(), "clear": lambda made: made.clear(), "setdefault": lambda made: made.setdefault("council-other-v1", V902)}


def mutated(value) -> str:
    """value: (registry_with's arguments, a name of MUTATIONS): "refused" when that mutation of the registry it makes raises
    TypeError or AttributeError and the registry is as made."""
    arguments, name = value
    made = registry_with(*arguments)
    items = dict(made.items())
    try:
        MUTATIONS[name](made)
    except (TypeError, AttributeError):
        return "refused" if dict(made.items()) == items else "changed and refused"
    return "passes"


def _forged(document) -> ProtocolSpec:
    """A ProtocolSpec made with object.__new__ that holds ``document`` and no other field."""
    made = object.__new__(ProtocolSpec)
    object.__setattr__(made, "document", document)
    return made


def _builds(document) -> bool:
    try:
        ProtocolSpec(document)
    except SpecError:
        return False
    return True


# --- the generated domains of RULES (domains.py's generators and oracles) ---------------------------------------------


def edges(low, high, below: bool = True) -> list[int]:
    return [*([low - 1] if below and low is not None else []), *([low] if low is not None else []), *([high, high + 1] if high is not None else [])]


def shapes(low, high, below: bool = True) -> Callable[[], list]:
    """Each edge of a length rule (low - 1 where ``below``, low, high, high + 1), as (a length, a filler) for each filler of
    domains.FILLERS but "A", which the edges try."""
    return lambda: [(f"{length} of {filler!r}", (length, filler)) for filler in D.FILLERS[1:] for length in edges(low, high, below) if length >= 0]


def within(low, high) -> Callable[[object], str]:
    """The oracle of a length rule over (a length, a filler): "passes" from low to high."""
    return lambda value: verdict((low is None or low <= value[0]) and (high is None or value[0] <= high))


def _texts_seeds(texts, alphabet=D.NEIGHBOURS) -> list:
    return [(repr(item), item) for item in texts] + D.near(texts, alphabet)


def words_domain(words: tuple, hashable: bool = False) -> Callable[[], list]:
    """Each word, each text at an edit distance of one from a word, and each kind of JSON with the first word."""
    def domain() -> list:
        found = _texts_seeds(words) + D.json_kinds(words[0])
        return [item for item in found if not hashable or D.hashable(item[1])]
    return domain


def words_oracle(words: tuple) -> Callable[[object], str]:
    return lambda value: verdict(type(value) is str and value in words)


def _renderings(document: str) -> list[tuple[str, str]]:
    """A canonical document's renderings that are not canonical: a space, tab, line feed or carriage return at each
    boundary of a token and at either end; each letter or digit of a text as its \\u escape; and each two neighbouring keys
    of an object in the other order."""
    boundaries, inside = {0, len(document)}, False
    for index, character in enumerate(document):
        if character == '"' and document[index - 1] != "\\":
            inside = not inside
            boundaries.add(index if inside else index + 1)
        elif not inside and character in "{}[]:,":
            boundaries |= {index, index + 1}
    found = [(f"{space!r} at {index}", document[:index] + space + document[index:]) for index in sorted(boundaries) for space in (" ", "\t", "\n", "\r")]
    inside = False
    for index, character in enumerate(document):
        if character == '"' and document[index - 1] != "\\":
            inside = not inside
        elif inside and character.isalnum():
            found.append((f"{character!r} at {index} as its escape", document[:index] + f"\\u{ord(character):04x}" + document[index + 1:]))
    body = json.loads(document)
    for path, holder in _objects(body):
        keys = list(holder)
        for index in range(len(keys) - 1):
            order = [*keys[:index], keys[index + 1], keys[index], *keys[index + 2:]]
            swapped = copy.deepcopy(body)
            target = _at(swapped, path)
            reordered = {key: target[key] for key in order}
            target.clear()
            target.update(reordered)
            found.append((f"{keys[index]!r} and {keys[index + 1]!r} of {path} swapped", json.dumps(swapped, separators=(",", ":"), ensure_ascii=True)))
    return found


def _objects(value, path=()):
    """Each dict within ``value``, with its path."""
    if type(value) is dict:
        yield path, value
        for key, item in value.items():
            yield from _objects(item, (*path, key))
    elif type(value) is list:
        for index, item in enumerate(value):
            yield from _objects(item, (*path, index))


def documents_domain() -> list:
    return [("council-quick-v1's document", V1.document), ("council-quick-v902's document", V902.document), *(
        (f"{made.spec_id}'s document with {label}", rendering) for made in (V1, V902) for label, rendering in _renderings(made.document))]


#: The paths of the four kinds of object of a spec's body.
OBJECTS = ((), ("seats", 0), ("gates",), ("stages", 0))


def keys_domain() -> list:
    """For each kind of object of a spec's body: its keys as they are; each removed; each renamed to each text at an edit
    distance of one from it over a, Z, 0, _, -, a space, é and a tab; and each kept beside a key that is it upper-cased or
    with _ or a space before or after it."""
    found = []
    for path in OBJECTS:
        keys = tuple(_at(BODY, path))
        found.append((f"the keys of {path or 'the spec'}", (path, tuple((key, key) for key in keys))))
        for key in keys:
            found.append((f"{path} without {key!r}", (path, tuple((other, other) for other in keys if other != key))))
            found += [(f"{path} {key!r} renamed, {label}", (path, tuple((new if other == key else other, other) for other in keys)))
                      for label, new in D.near([key], ("a", "Z", "0", "_", "-", " ", "é", "\t"))]
            found += [(f"{path} {key!r} beside {variant!r}", (path, (*((other, other) for other in keys), (variant, key))))
                      for variant in (f"_{key}", f"{key}_", f" {key}", f"{key} ", key.upper())]
    return found


def keys_oracle(value) -> str:
    """"passes" when the object at the path holds exactly the keys it holds in council-quick-v1's body."""
    path, pairs = value
    return verdict({key for key, _ in pairs} == set(_at(BODY, path)))


def spec_id_domain() -> list:
    seeds = ("c-v1", "council-quick-v1", "a0-0z-v9999", "x-y-z-v10")
    return _texts_seeds(seeds, D.CHARACTERS) + D.json_kinds("council-quick-v1")


def seat_orders() -> list:
    sequences = [tuple(item) for length in (1, 2, 3) for item in itertools.product("ABCDEF", repeat=length)]
    sequences += [tuple("ABCD"), tuple("ABCDE")] + [tuple("ABCDE"[:index] + letter + "ABCDE"[index + 1:]) for index in range(5) for letter in "ABCDEF"
                                                     if letter != "ABCDE"[index]]
    return [(" ".join(item), item) for item in sequences]


def seat_cards() -> list:
    """Three seats, each with a lens and a version, one varied at a time: the lens over each text at an edit distance of one
    from neutral, skeptic, 1 and None; the version over those of neutral-v1 and None."""
    lenses = _texts_seeds(("neutral",)) + [("skeptic", "skeptic"), ("1", 1), ("None", None)]
    versions = D.near(("neutral-v1",)) + [("None", None)]
    found = [(f"the lens {label}", [_seat(letter, lens=lens) for letter in "ABC"]) for label, lens in lenses]
    return found + [(f"the version {label}", [_seat(letter, lens_version=version) for letter in "ABC"]) for label, version in versions]


def card_hashes() -> list:
    digest = BODY["seats"][0]["card_sha256"]
    return [(f"the hash {label}", [_seat(letter, card_sha256=value) for letter in "ABC"]) for label, value in _texts_seeds((digest,)) + D.json_kinds(digest)]


def stage_names() -> list:
    return [(repr(item), item) for length in (1, 2) for item in itertools.product(("opening", "minutes", "cross_exam", "Opening", ""), repeat=length)]


def contracts(stage: str) -> Callable[[], list]:
    """One stage with its contract varied over each contract and each text at an edit distance of one from a contract, with
    its pinned hash; and its hash varied over each pinned hash and one of zeros, with its contract."""
    own = {"opening": BODY["stages"][0], "minutes": MINUTES}[stage]

    def domain() -> list:
        found = [(f"the contract {label}", {**own, "contract": value}) for label, value in _texts_seeds(tuple(spec.STAGES.values()))]
        return found + [(f"the hash of {name}", {**own, "contract_sha256": digest}) for name, digest in (*SCHEMA_SHA256.items(), ("zeros", "0" * 64))]
    return domain


def contract_oracle(stage: str) -> Callable[[object], str]:
    return lambda value: verdict(value["contract"] == spec.STAGES[stage] and value["contract_sha256"] == SCHEMA_SHA256[spec.STAGES[stage]])


def number_forms() -> list:
    """council-quick-v1's document with one of its numbers in each of twelve forms: itself, with a fraction, with each
    exponent, as NaN or an infinity, as true, false or null, and as text."""
    forms = {"itself": lambda text: text, "a fraction": lambda text: text + ".0", "an exponent": lambda text: text + "e0", "a capital exponent": lambda text: text + "E0",
             "a signed exponent": lambda text: text + "e+0", "NaN": lambda text: "NaN", "Infinity": lambda text: "Infinity", "-Infinity": lambda text: "-Infinity",
             "true": lambda text: "true", "false": lambda text: "false", "null": lambda text: "null", "text": lambda text: f'"{text}"'}
    spans = [match.span() for match in re.finditer(r"(?<=[:\[,])\d+(?=[,}\]])", V1.document)]
    return [(f"{V1.document[start:end]} at {start} as {name}", V1.document[:start] + form(V1.document[start:end]) + V1.document[end:]) for start, end in spans
            for name, form in forms.items()]


def json_dumpable(value) -> bool:
    try:
        json.dumps(value, sort_keys=True, allow_nan=False)
    except Exception:  # noqa: BLE001 - a dict with no JSON is no canonical JSON
        return False
    return True


def card_holds(value) -> bool:
    return type(value) is SeatCard and all(hasattr(value, name) for name in ("lens", "version", "text", "findings"))


def registry_holds(value) -> bool:
    """A mapping whose items are ids of exactly the type str, each to a built ProtocolSpec, of exactly that type, of that id."""
    try:
        return isinstance(value, Mapping) and all(type(key) is str and type(item) is ProtocolSpec and hasattr(item, "spec_id") and key == item.spec_id
                                                  for key, item in list(value.items()))
    except Exception:  # noqa: BLE001 - a mapping that cannot be read is no registry
        return False


def pin_holds(value) -> bool:
    """A mapping that pins council-quick-v1 exactly: its protocol_version, spec_id and spec_hash, each of exactly the type str."""
    try:
        return isinstance(value, Mapping) and all(type(value.get(key)) is str for key in spec.PIN_KEYS) and {key: value.get(key) for key in spec.PIN_KEYS} == V1.pin
    except Exception:  # noqa: BLE001 - a mapping that cannot be read pins nothing
        return False


def pins_domain() -> list:
    """council-quick-v1's pin, with another key, and with each of its keys alone missing, None, of a str subclass or at an
    edit distance of one."""
    pin = dict(V1.pin)
    found = [("council-quick-v1's pin", pin), ("its pin and another key", {**pin, "mode": "simulated"})]
    for key in spec.PIN_KEYS:
        found += [(f"no {key}", {name: value for name, value in pin.items() if name != key}), (f"{key} None", {**pin, key: None}),
                  (f"{key} of a str subclass", {**pin, key: Text(pin[key])})]
        found += [(f"{key} {label}", {**pin, key: value}) for label, value in D.near([pin[key]])]
    return found


REGISTRY = registry_with(SPECS, V902)


def pin_gives(value) -> str:
    """pinned_spec(value, a registry of the released specs and council-quick-v902): which spec it gives, or "refused"."""
    try:
        return f"gives {pinned_spec(value, REGISTRY).spec_id}"
    except SpecError:
        return "refused"


def pin_mixtures() -> list:
    """Each spec's pin, and it with each key taken from another spec's pin."""
    found = []
    for spec_, other in ((V1, V902), (V902, V1), (V903, V1)):
        found += [(f"{spec_.spec_id}'s pin", dict(spec_.pin))] + [(f"{spec_.spec_id}'s pin with {other.spec_id}'s {key}", {**spec_.pin, key: other.pin[key]})
                                                                for key in spec.PIN_KEYS]
    return found


def verified(value) -> str:
    found = verify_spec(value)
    return {True: "passes", False: "refused"}.get(found, f"gave {found!r}") if type(found) is bool else f"gave {type(found).__name__}"


def verified_as_pinned(value) -> str:
    """"passes" when verify_spec(value) is True and pinned_spec(value) gives a spec, "refused" when it is False and
    pinned_spec raises SpecError."""
    try:
        pinned_spec(value)
        pinned = True
    except SpecError:
        pinned = False
    return verdict(pinned) if verify_spec(value) is pinned else "they disagree"


SPECS_COMPARED = (("council-quick-v1", V1), ("council-quick-v1 built again", ProtocolSpec(V1.document)), ("council-quick-v902", V902), ("council-quick-v903", V903),
                  ("council-quick-v1 edited", EDITED))


def compared(value) -> str:
    left, right = value
    if left == right:
        return "equal" if hash(left) == hash(right) else "equal with another hash"
    return "differs"


def compare_values(value) -> str:
    """columns.Code(3).compare_values of a pair: "same", "differs", or what it raised."""
    try:
        found = columns.Code(3).compare_values(*value)
    except Exception as error:  # noqa: BLE001 - reported to the test
        return f"raised {type(error).__name__}"
    return {True: "same", False: "differs"}[found] if type(found) is bool else f"gave {found!r:.40}"


def same_type_and_equal(value) -> str:
    left, right = value
    try:
        return "same" if type(left) is type(right) and bool(left == right) else "differs"
    except Exception:  # noqa: BLE001 - a comparison that raises counts as a change
        return "differs"


def compare_pairs() -> list:
    table = list(hostile_values().items())[:40]
    seeds = [("USD", "USD"), ("USD", "EUR"), (1, True), (1, 1), (Decimal(1), 1), (Decimal("0.5"), Decimal("0.50")), (["E1"], ["E1"]), (["E1"], ("E1",)),
             ({"a": 1}, {"a": 1}), (None, None), (None, "USD")]
    return [(f"{left} and {right}", (x, y)) for (left, x), (right, y) in itertools.product(table, repeat=2)] + [(repr(pair), pair) for pair in seeds]


def arities() -> list:
    """Each of ProtocolSpec, its parts and verify_spec with its arguments, with none, with an unexpected keyword, with one
    positional argument too many and with one argument given twice."""
    calls = {"ProtocolSpec": (ProtocolSpec, (V1.document,), {}), "SpecSeat": (spec.SpecSeat, (), BODY["seats"][0]), "Gates": (spec.Gates, (), BODY["gates"]),
             "Stage": (spec.Stage, (), BODY["stages"][0]), "verify_spec": (verify_spec, (V1.pin, SPECS), {})}
    found = []
    for name, (call, arguments, keywords) in calls.items():
        # A value for each parameter, in order, so that one more is too many.
        positional = (*arguments, *(keywords[item.name] for item in dataclasses.fields(call) if item.init)) if keywords else arguments
        first = next(iter(inspect.signature(call).parameters))
        found += [(f"{name} with its arguments", (call, arguments, keywords, "matching")), (f"{name} with none", (call, (), {}, "missing")),
                  (f"{name} with an unexpected keyword", (call, arguments, {**keywords, "unexpected": 1}, "unexpected")),
                  (f"{name} with one positional argument too many", (call, (*positional, "extra"), {}, "extra")),
                  (f"{name} with {first} given twice", (call, positional, {first: positional[0]}, "repeated"))]
    return found


def called(value) -> str:
    call, arguments, keywords, _ = value
    return _outcome(lambda: call(*arguments, **keywords), TypeError)


# --- the column types' rules ---------------------------------------------------------------------------------------------


def type_holds(kind, value) -> bool:
    """Whether a column type of database/columns.py takes ``value``, by the rule its module's docstring states."""
    if value is None:
        return not isinstance(kind, columns.Json)
    if isinstance(kind, (columns.Code, columns.Words)):
        return type(value) is str and kind.minimum <= len(value) <= (kind.length if isinstance(kind, columns.Code) else kind.limit) and D.storable(value)
    if isinstance(kind, columns.Whole):
        return type(value) is int and -2**31 <= value <= 2**31 - 1
    if isinstance(kind, columns.BigWhole):
        return type(value) is int and -2**63 <= value <= 2**63 - 1
    if isinstance(kind, columns.Lean):
        return D.lean_holds(value)
    if isinstance(kind, columns.Flag):
        return type(value) is bool
    if isinstance(kind, columns.Json):
        return D.json_holds(value, kind.kind)
    return D.instant_holds(value)


def held_form(kind, value):
    """The value a column type gives back for ``value``, which it takes: a Lean's Decimal; an Instant's time in UTC, by
    arithmetic on its naive time and offset, with the UTC timezone; otherwise the value itself."""
    if value is not None and isinstance(kind, columns.Lean):
        return Decimal(value)
    if value is not None and isinstance(kind, columns.Instant):
        moment = datetime.fromisoformat(value) if type(value) is str else value
        return D.utc_of(moment).replace(tzinfo=timezone.utc)
    return value


def seed_of(kind):
    """A value each column type takes."""
    if isinstance(kind, (columns.Code, columns.Words)):
        return "A" * max(kind.minimum, 1)
    if isinstance(kind, columns.Lean):
        return Decimal("0.5")
    if isinstance(kind, columns.Flag):
        return True
    if isinstance(kind, columns.Json):
        return ["E1"] if kind.kind is list else {"a": 1}
    if isinstance(kind, columns.Instant):
        return datetime(2026, 12, 20, 12, tzinfo=timezone(timedelta(hours=2)))
    return 1


def new_column_values() -> list:
    """Each new column's type's seed and each value next to it in type, by the column."""
    return [(f"{model.__tablename__}.{item.name}: {label}", (model, item.key, value)) for model, item in new_columns()
            for label, value in (("its seed", seed_of(item.type)), *D.in_type(seed_of(item.type)))]


def kind_of(model, key):
    return model.__table__.c[key].type


def bind_oracle(value) -> str:
    model, key, given = value[:3]
    return verdict(type_holds(kind_of(model, key), given))


def assignments() -> list:
    return [(label, (model, key, value, held_form(kind_of(model, key), value) if type_holds(kind_of(model, key), value) else None))
            for label, (model, key, value) in new_column_values()]


#: Each column type, as the typed rules try it.
TYPES = (columns.Code(3), columns.Words(3), columns.Whole(), columns.BigWhole(), columns.Lean(), columns.Flag(), columns.Json(list), columns.Json(dict),
         columns.Instant())


def typed(kinds_of_values) -> Callable[[], list]:
    """For each column type given: the shared hostile values and its seed and the values next to it in type."""
    return lambda: [(f"{label} for {type(kind).__name__}", (kind, value)) for kind in kinds_of_values for label, value in D.kinds(seed_of(kind))]


def typed_oracle(value) -> str:
    return verdict(type_holds(*value))


#: NUL and the surrogates: the code points the column types refuse in text.
UNSTORABLE_POINTS = (0, *range(0xD800, 0xE000))


@functools.cache
def storable_text() -> str:
    return "".join(chr(point) for point in range(0x110000) if point not in (0,) and not 0xD800 <= point <= 0xDFFF)


def chunks(size: int) -> list[tuple[str, str]]:
    text_ = storable_text()
    return [(f"the code points from the {start:,}th", text_[start:start + size]) for start in range(0, len(text_), size)]


def text_characters() -> list:
    """Every code point but NUL and the surrogates, in chunks of a million, through Words and Code; NUL and each surrogate
    alone, through Code and Words."""
    found = [(f"{label} in {type(kind).__name__}", (kind, chunk)) for kind in (columns.Words(1_000_000, 0), columns.Code(1_000_000, 0)) for label, chunk in chunks(1_000_000)]
    return found + [(f"U+{point:04X} in {type(kind).__name__}", (kind, chr(point))) for point in UNSTORABLE_POINTS for kind in (columns.Code(5), columns.Words(5))]


def unstorable(value) -> str:
    """"passes" when domain/frame.py storable takes ``value`` and columns.UNSTORABLE finds nothing in it, "refused" when
    storable refuses it and UNSTORABLE finds a character."""
    taken, found = frame.storable(value), columns.UNSTORABLE.search(value)
    return "passes" if taken and found is None else "refused" if not taken and found is not None else "they disagree"


def unstorable_domain() -> list:
    return chunks(1_000_000) + D.code_points(UNSTORABLE_POINTS)


def json_texts() -> list:
    """Every code point but NUL and the surrogates, in chunks of 100,000, as a list's item and as a dict's key; NUL and each
    surrogate alone, as an item and as a key; and the shared hostile values and each text's neighbours in type as keys."""
    found = [(f"{label}, {where}", (columns.Json(kind), [chunk] if kind is list else {chunk: 1})) for label, chunk in chunks(100_000) for kind, where in (
        (list, "an item"), (dict, "a key"))]
    found += [(f"U+{point:04X}, {where}", (columns.Json(kind), [chr(point)] if kind is list else {chr(point): 1})) for point in UNSTORABLE_POINTS for kind, where in (
        (list, "an item"), (dict, "a key"))]
    return found + [(f"{label} as a key", (columns.Json(dict), {value: 1})) for label, value in D.kinds("a") if D.hashable(value)]


#: Values JSON holds and values it does not, which json_values nests at every depth.
SCALARS = (("None", None), ("False", False), ("an int", -2**63), ("text", ""), ("an int past 64 bits", 2**63), ("a float", 1.0), ("a Decimal", Decimal(1)),
           ("a tuple", ()), ("a str subclass", Text("a")), ("an int subclass", _Int(1)), ("a NUL", "\x00"))


def json_values() -> list:
    """The shared hostile values and the neighbours in type of a value of each kind JSON holds, each as a list's item, a
    dict's value and a dict's key (domains.nested); and each of SCALARS at each depth from 1 to 33, in lists and dicts in
    turn; each for Json(list) and Json(dict)."""
    values = D.nested(D.kinds(None, True, 1, "a", [], {}, [1, "a"], {"a": [None]}))
    for depth in range(1, 34):
        for first in (list, dict):
            for label, scalar in SCALARS:
                held = scalar
                for layer in [list if (index % 2 == 0) == (first is list) else dict for index in range(depth - 1)][::-1]:
                    held = [held] if layer is list else {"k": held}
                values.append((f"{label} {depth} deep, {first.__name__}s outermost", held))
    return [(f"{label} for Json({kind.__name__})", (columns.Json(kind), value)) for kind in (list, dict) for label, value in values]


def json_oracle(value) -> str:
    return verdict(D.json_holds(value[1], value[0].kind))


def classes_oracle(value) -> str:
    return verdict(mapped(value))


def lean_domain() -> list:
    return D.number_texts() + D.kinds(Decimal("0.5"), 1, "0.5")


def lean_oracle(value) -> str:
    """Lean's rule, and None, which each type but Json passes on."""
    return verdict(value is None or D.lean_holds(value))


def instant_oracle(value) -> str:
    """Instant's rule, and None, which each type but Json passes on."""
    return verdict(value is None or D.instant_holds(value))


def aware_moments() -> list:
    return D.kinds(datetime(2026, 12, 20, 10, tzinfo=timezone.utc))


def moments_at_offsets() -> list:
    """A moment at each offset of domains.offsets, and a naive one."""
    return [(f"noon at {label}", datetime(2026, 12, 20, 12, tzinfo=timezone(offset))) for label, offset in D.offsets()] + [("naive", datetime(2026, 12, 20, 12))]


def year_ends() -> list:
    """The first and last datetime, and one minute inside each, at each offset of domains.offsets."""
    moments = (("the first datetime", datetime.min), ("one minute after it", datetime.min + timedelta(minutes=1)), ("the last datetime", datetime.max),
               ("one minute before it", datetime.max - timedelta(minutes=1)))
    return [(f"{label} at {offset_label}", moment.replace(tzinfo=timezone(offset))) for label, moment in moments for offset_label, offset in D.offsets()]


def utc_oracle(value) -> str:
    return verdict(value.utcoffset() is not None)


def years_oracle(value) -> str:
    return verdict(D.utc_of(value) is not None)


def bounds_kinds() -> list:
    """The shared hostile values and the neighbours in type of 5, as each bound of Code and Words, the other bound 0, or for
    a minimum, the length or limit 1,000,000."""
    makers = {"Code's length": lambda value: columns.Code(value, 0), "Code's minimum": lambda value: columns.Code(1_000_000, value),
              "Words' limit": lambda value: columns.Words(value, 0), "Words' minimum": lambda value: columns.Words(1_000_000, value)}
    return [(f"{label} as {name}", (make, value)) for name, make in makers.items() for label, value in D.kinds(5)]


def bounds_made(value) -> str:
    make, given = value
    return _outcome(lambda: make(given), columns.InvalidRow)


def bounds_oracle(value) -> str:
    return verdict(type(value[1]) is int and 0 <= value[1] <= 1_000_000)


def one_of_values_oracle(value) -> str:
    return verdict(type(value) is tuple and len(value) >= 1 and all(D.word_holds(item) for item in value))


def word_oracle(value) -> str:
    return verdict(D.word_holds(value))


def stored_changes() -> list:
    """Each subset of three alterations of council-quick-v1's stored row (another document of its id, a hash of zeros,
    protocol council-v2), and rows of another document of its id with that document's hash, of another id's document with
    its hash, of a document that is no spec with its hash, and of a text outside ASCII with its hash."""
    alterations = {"body": EDITED.document, "spec_hash": "0" * 64, "protocol_version": "council-v2"}
    found = [(" and ".join(names) or "no alteration", {name: alterations[name] for name in names}) for count in range(4)
             for names in itertools.combinations(alterations, count)]
    outside = V1.document.replace("neutral-v1", "neutral-v¹")
    return found + [(label, {"body": body, "spec_hash": hashlib.sha256(body.encode()).hexdigest()}) for label, body in (
        ("another document of its id, with its hash", EDITED.document), ("council-quick-v902's document, with its hash", V902.document),
        ("a document that is no spec, with its hash", "{}"), ("a text outside ASCII, with its hash", outside))]


def stored_oracle(changes: dict) -> str:
    """stored_spec's sentence: the stored document hashes to the stored hash and is a valid spec of that id and protocol
    version."""
    row = {"spec_id": V1.spec_id, "spec_hash": V1.spec_hash, "protocol_version": V1.protocol_version, "body": V1.document, **changes}
    if hashlib.sha256(row["body"].encode()).hexdigest() != row["spec_hash"] or not _builds(row["body"]):
        return "refused"
    built = ProtocolSpec(row["body"])
    return verdict(built.spec_id == row["spec_id"] and built.protocol_version == row["protocol_version"])


def recorded_changes() -> list:
    alterations = {"spec_hash": "0" * 64, "body": EDITED.document, "protocol_version": "council-v2"}
    return [(" and ".join(names) or "no alteration", {name: alterations[name] for name in names}) for count in range(4)
            for names in itertools.combinations(alterations, count)] + [("another document of its id, with its hash", {"body": EDITED.document,
                                                                                                                      "spec_hash": EDITED.spec_hash})]


#: council-quick-v1's stored row.
STORED_V1 = {"spec_id": V1.spec_id, "spec_hash": V1.spec_hash, "protocol_version": V1.protocol_version, "body": V1.document}


def record_oracle(value) -> str:
    return verdict(type(value) is ProtocolSpec and type(getattr(value, "document", None)) is str and _builds(value.document))


def records() -> list:
    return D.kinds(V1) + [("a ProtocolSpec made with object.__new__ holding council-quick-v1's document", _forged(V1.document)),
                          ("a ProtocolSpec made with object.__new__ holding a document that is no spec", _forged("{}")),
                          ("a ProtocolSpec made with object.__new__ holding a number", _forged(1))]


def purge_subsets() -> list:
    found = [(" and ".join(item) or "no run", list(item)) for count in range(4) for item in itertools.combinations(PURGED_RUNS, count)]
    return found + [("a run and one of no run", [PURGED_RUNS[0], "run_missing"]), ("a run twice", [PURGED_RUNS[1]] * 2), ("one of no run", ["run_missing"])]


def run_ids_oracle(value) -> str:
    return verdict(type(value) is list and all(type(item) is str for item in value))


def configuration_oracle(value) -> str:
    return verdict(pin_holds(value))


def pinned_registry_oracle(value) -> str:
    """None, or a registry (``registry_holds``) whose spec under council-quick-v1's id has council-quick-v1's pin."""
    if value is None:
        return "passes"
    try:
        return verdict(registry_holds(value) and pin_holds(getattr(dict(value.items()).get(V1.spec_id), "pin", None)))
    except Exception:  # noqa: BLE001 - a mapping that cannot be read is no registry
        return "refused"


I32, I64 = 2**31, 2**63
STAGE = "its ``repairs`` and ``failovers`` for each contribution (0 or 1)"
COLUMN = "each column's type (database/columns.py) refuses one it does not take"
INSTANT_UTC = "it stores the value in UTC and gives it back with the UTC timezone"
#: Each rule, by name (see the module's docstring).
RULES: dict[str, Rule] = {
    # deliberation/spec.py
    "immutable": Rule("spec-identity", "immutable data", frozen, cases=(
        ("a spec", V1, "refused"), ("a seat", V1.seats[0], "refused"), ("the gates", V1.gates, "refused"), ("a stage", V1.stages[0], "refused")),
        domain=lambda: [(f"{label}'s {item.name} {how}", (part, item.name, how)) for label, part in (
            ("a spec", V1), ("a seat", V1.seats[0]), ("the gates", V1.gates), ("an opening", V1.stages[0]), ("a minutes stage", V902.stages[1]))
            for item in dataclasses.fields(part) for how in ("set", "deleted")], oracle=lambda value: "refused"),
    "document-length": Rule("document", "at most 16,384 characters", document_probe("an ASCII JSON document of at most"), low=1, high=16_384),
    "document-form": Rule("document", "the canonical JSON of a dict (``spec_document``: keys sorted, no spaces, ASCII)",
                          document_probe("the canonical JSON of an object|an ASCII JSON document"), cases=(
        ("council-quick-v1's document", V1.document, "passes"), ("spaces", json.dumps(BODY, sort_keys=True), "refused"),
        ("keys out of order", json.dumps({"stages": BODY["stages"], **BODY}, separators=(",", ":")), "refused"),
        ("an escaped letter", V1.document.replace('"quick"', '"\\u0071uick"'), "refused"), ("an array", "[]", "refused"),
        ("a letter outside ASCII", V1.document.replace("neutral-v1", "neutral-v¹"), "refused"), ("bytes", V1.document.encode(), "refused"),
        ("a str subclass", Text(V1.document), "refused")), domain=documents_domain, oracle=lambda value: verdict(value in (V1.document, V902.document))),
    "hash": Rule("hash", "``spec_hash`` is the SHA-256 of the document's bytes", lambda document: "passes" if ProtocolSpec(document).spec_hash == hashlib.sha256(
        document.encode("ascii")).hexdigest() else "another hash", cases=(("council-quick-v1", V1.document, "passes"), ("a successor", V902.document, "passes"))),
    "keys": Rule("keys", "Its keys, each required and none other allowed", spec_probe("has exactly the keys", keyed), cases=(
        *((f"no {key}", (key, DROP), "refused") for key in BODY), ("another key", ("chair", "A"), "refused"), ("each key", ("depth", "quick"), "passes"),
        ("a seat with no lens", ("seats", 0, "lens", DROP), "refused"), ("a seat with another key", ("seats", 0, "vendor", "openai"), "refused"),
        ("a seat that is a list", ("seats", 0, ["A"]), "refused"), ("gates with no owner_pauses", ("gates", "owner_pauses", DROP), "refused"),
        ("gates with another key", ("gates", "exchange", 1), "refused"), ("gates that are a list", ("gates", [2, 0]), "refused"),
        ("a stage with no effort", ("stages", 0, "effort", DROP), "refused"), ("a stage with another key", ("stages", 0, "chair", "A"), "refused")),
        domain=keys_domain, oracle=keys_oracle),
    "spec-id-length": Rule("spec-id", "at most 64 characters", spec_probe("id is", spec_id_of_length), high=64),
    "spec-id-form": Rule("spec-id", "words of lower-case ASCII letters and digits joined by hyphens, the first beginning with a letter, followed by ``-v``",
                         spec_probe("id is", at("spec_id")), cases=(
        ("the shortest", "c-v1", "passes"), ("version 9999", "council-quick-v9999", "passes"), ("version 10000", "council-quick-v10000", "refused"),
        ("version 0", "council-quick-v0", "refused"), ("version 01", "council-quick-v01", "refused"), ("no version", "council-quick", "refused"),
        ("a bare number", "council-quick-1", "refused"), ("a capital", "Council-quick-v1", "refused"), ("an underscore", "council_quick-v1", "refused"),
        ("two hyphens", "council--quick-v1", "refused"), ("a leading hyphen", "-council-v1", "refused"), ("a leading digit", "1council-v1", "refused"),
        ("a trailing hyphen", "council-quick-v1-", "refused"), ("a word of digits", "council-2-v1", "passes"), ("a newline", "council-quick-v1\n", "refused"),
        ("a number", 1, "refused"), ("no text", None, "refused")), domain=spec_id_domain, oracle=lambda value: verdict(D.spec_id_holds(value))),
    "spec-id-version": Rule("spec-id", "a version from 1 to 9999 with no leading zero", spec_probe("id is", versioned), low=1, high=9999),
    "protocol-version": Rule("words", "``protocol_version``: ``council-v1``", spec_probe("protocol_version", at("protocol_version")), words=("council-v1",),
                             held="spec.PROTOCOL_VERSIONS", outside=("council-v2", "Council-v1", "council-v1 ", "", 1), domain=words_domain(("council-v1",)),
                             oracle=words_oracle(("council-v1",))),
    "depth": Rule("words", "``depth``: ``quick``", spec_probe("depth", at("depth")), words=("quick",), held="spec.DEPTHS",
                  outside=("standard", "deep", "Quick", "", None), domain=words_domain(("quick",)), oracle=words_oracle(("quick",))),
    "decision-rule": Rule("words", "``decision_rule``: deliberation/decide.py RULE_VERSION", spec_probe("decision_rule", at("decision_rule")),
                          words=(RULE_VERSION,), outside=("board-decision-v1", "board-decision-v3", "", 2), domain=words_domain((RULE_VERSION,)),
                          oracle=words_oracle((RULE_VERSION,))),
    "seat-count": Rule("seats", "one to five", spec_probe(r"A spec has \d+ to \d+ seats", seats_of), low=1, high=5, cases=(
        ("seats that are a dict", {"A": 1}, "refused"),)),
    "seat-letters": Rule("seats", "lettered A, B and so on in order", spec_probe("A seat is one of", at("seats", 0, "seat")), words=tuple("ABCDE"),
                         held="spec.LETTERS", outside=("F", "a", "AA", "", 1), domain=words_domain(tuple("ABCDE")), oracle=words_oracle(tuple("ABCDE"))),
    "seat-order": Rule("seats", "lettered A, B and so on in order", spec_probe("seat is one of|lettered A, B", seats_of), cases=(
        ("A to E", tuple("ABCDE"), "passes"), ("A and B", ("A", "B"), "passes"), ("A and C", ("A", "C"), "refused"), ("B, A and C", ("B", "A", "C"), "refused"),
        ("A, A and B", ("A", "A", "B"), "refused"), ("A to D, then F", tuple("ABCDF"), "refused")), domain=seat_orders,
        oracle=lambda value: verdict(value == tuple(spec.LETTERS[:len(value)]))),
    "seat-card": Rule("seats", "each with a lens card that ``CARDS`` holds, named by its lens and version", spec_probe("CARDS", at("seats")), cases=(
        ("the neutral card", [_seat(letter) for letter in "ABC"], "passes"),
        ("another lens", [_seat(letter, lens="skeptic") for letter in "ABC"], "refused"),
        ("another version", [_seat(letter, lens_version="neutral-v2") for letter in "ABC"], "refused"),
        ("a lens that is a number", [_seat(letter, lens=1) for letter in "ABC"], "refused"),
        ("a version that is no text", [_seat(letter, lens_version=None) for letter in "ABC"], "refused")), domain=seat_cards,
        oracle=lambda value: verdict(all(type(seat["lens"]) is str and type(seat["lens_version"]) is str and (seat["lens"], seat["lens_version"]) in spec.CARDS
                                         for seat in value))),
    "seat-card-hash": Rule("seats", "with the card's SHA-256 (``card_sha256``)", spec_probe("card_sha256 is not", at("seats")), cases=(
        ("its card's hash", [_seat(letter) for letter in "ABC"], "passes"), ("another hash", [_seat(letter, card_sha256="0" * 64) for letter in "ABC"], "refused"),
        ("a hash that is a number", [_seat(letter, card_sha256=0) for letter in "ABC"], "refused")), domain=card_hashes,
        oracle=lambda value: verdict(all(type(seat["card_sha256"]) is str and seat["card_sha256"] == card_sha256(NEUTRAL) for seat in value))),
    "quorum": Rule("gates", "the ``quorum``, which is deliberation/vote.py QUORUM", spec_probe("quorum", at("gates", "quorum")), low=QUORUM, high=QUORUM,
                   whole=True, numeric=True),
    "quorum-seats": Rule("gates", "and at most the number of seats", spec_probe("as many seats as its quorum", seats_of), low=QUORUM, cases=(
        ("one seat", ("A",), "refused"), ("two seats", ("A", "B"), "passes"))),
    "owner-pauses": Rule("gates", "``owner_pauses``, 0 or 1", spec_probe("owner_pauses", at("gates", "owner_pauses")), low=0, high=1, whole=True, numeric=True),
    "stage-names": Rule("stages", "``opening``, then optionally ``minutes``", spec_probe("stages are, in order|A stage is one of", stages_of), cases=(
        ("the opening", ("opening",), "passes"), ("the opening and the minutes", ("opening", "minutes"), "passes"), ("the minutes", ("minutes",), "refused"),
        ("the minutes first", ("minutes", "opening"), "refused"), ("the opening twice", ("opening", "opening"), "refused"),
        ("another stage", ("cross_exam",), "refused")), domain=stage_names, oracle=lambda value: verdict(value in (("opening",), ("opening", "minutes")))),
    "stage-words": Rule("stages", "``opening``, then optionally ``minutes``", spec_probe("stages are, in order|A stage is one of", lambda body, name: stages_of(
        body, ("opening",) if name == "opening" else ("opening", name))), words=("opening", "minutes"), held="spec.STAGES",
        outside=("cross_exam", "Opening", "", 1), domain=words_domain(("opening", "minutes"), hashable=True), oracle=words_oracle(("opening", "minutes"))),
    "stage-count": Rule("stages", "``opening``, then optionally ``minutes``", spec_probe(r"A spec has \d+ to \d+ stages", stages_of), low=1, high=2, cases=(
        ("stages that are a dict", {"opening": BODY["stages"][0]}, "refused"),)),
    "contract": Rule("stages", "each with its contract (deliberation/schemas.py) and the contract's pinned SHA-256",
                     spec_probe("pinned by its SHA-256", at("stages", 0)), cases=(
        ("its contract", BODY["stages"][0], "passes"), ("another contract", {**BODY["stages"][0], "contract": "rr_minutes_v1"}, "refused"),
        ("another hash", {**BODY["stages"][0], "contract_sha256": "0" * 64}, "refused")), domain=contracts("opening"), oracle=contract_oracle("opening")),
    "minutes-contract": Rule("stages", "each with its contract (deliberation/schemas.py) and the contract's pinned SHA-256",
                             spec_probe("pinned by its SHA-256", with_minutes(at("stages", 1))), cases=(
        ("its contract", MINUTES, "passes"), ("the opening's contract", {**MINUTES, "contract": "rr_opening_v1"}, "refused")), domain=contracts("minutes"),
        oracle=contract_oracle("minutes")),
    "opening-calls": Rule("stages", "its ``calls`` (one for each seat at the opening, one at the minutes)",
                          spec_probe("makes one call|calls is a whole number", calls_for), low=3, high=3, whole=True, numeric=True, cases=(
        ("two for two seats", (2, 2), "passes"), ("one for two seats", (2, 1), "refused"), ("three for two seats", (2, 3), "refused"),
        ("five for five seats", (5, 5), "passes"), ("four for five seats", (5, 4), "refused"))),
    "minutes-calls": Rule("stages", "its ``calls`` (one for each seat at the opening, one at the minutes)",
                          spec_probe("makes one call|calls is a whole number", with_minutes(at("stages", 1, "calls"))), low=1, high=1, whole=True, numeric=True),
    "effort": Rule("stages", "its ``effort`` (low, medium or high)", spec_probe("effort is one of", at("stages", 0, "effort")), words=("low", "medium", "high"),
                   held="spec.EFFORTS", outside=("max", "Low", "none", "", 1), domain=words_domain(("low", "medium", "high")), oracle=words_oracle(("low", "medium", "high"))),
    "max-output-tokens": Rule("stages", "``max_output_tokens`` (1 to 1,000,000)", spec_probe("max_output_tokens", at("stages", 0, "max_output_tokens")),
                              low=1, high=1_000_000, whole=True, numeric=True),
    "ceiling": Rule("stages", "``ceiling_seconds`` (1 to 3,600)", spec_probe("ceiling_seconds", at("stages", 0, "ceiling_seconds")), low=1, high=3_600,
                    whole=True, numeric=True),
    "repairs": Rule("stages", STAGE, spec_probe("repairs", at("stages", 0, "repairs")), low=0, high=1, whole=True, numeric=True),
    "failovers": Rule("stages", STAGE, spec_probe("failovers", at("stages", 0, "failovers")), low=0, high=1, whole=True, numeric=True),
    "minutes-repairs": Rule("stages", STAGE, spec_probe("repairs", with_minutes(at("stages", 1, "repairs"))), low=0, high=1, whole=True, numeric=True),
    "minutes-failovers": Rule("stages", STAGE, spec_probe("failovers", with_minutes(at("stages", 1, "failovers"))), low=0, high=1, whole=True, numeric=True),
    "active": Rule("active", "``active_seconds``: 1 to 86,400", spec_probe("active_seconds is a whole", at("active_seconds")), low=1, high=86_400, whole=True,
                   numeric=True),
    "active-opening": Rule("active", "and at least each stage's ceiling", spec_probe("hold each of its stages' ceilings", with_minutes(at("active_seconds"))), low=240),
    "active-minutes": Rule("active", "and at least each stage's ceiling", spec_probe("hold each of its stages' ceilings", with_longer_minutes), low=270),
    "whole-numbers": Rule("numbers", "Every number is a JSON whole number", document_probe("whole number|holds no"), cases=(
        ("whole numbers", V1.document, "passes"), ("a fraction", V1.document.replace("300", "300.0"), "refused"),
        ("an exponent", V1.document.replace("300", "3e2"), "refused"), ("NaN", V1.document.replace("300", "NaN"), "refused"),
        ("false for a number", V1.document.replace('"repairs":0', '"repairs":false'), "refused")), domain=number_forms,
        oracle=lambda value: verdict(value == V1.document)),
    "canonical-type": Rule("canonical", "The canonical JSON of a dict", calling(spec_document), cases=(
        ("a dict", {"b": 1, "a": "é"}, "passes"), ("a list", ["A"], "refused"), ("a dict subclass", _Object(a=1), "refused"),
        ("a read-only mapping", MappingProxyType({"a": 1}), "refused"), ("a NaN", {"a": float("nan")}, "refused"),
        ("an infinity", {"a": float("inf")}, "refused")), domain=lambda: D.kinds({"a": 1}),
        oracle=lambda value: verdict(type(value) is dict and json_dumpable(value))),
    "canonical-form": Rule("canonical", "(keys sorted, no spaces, ASCII)", lambda value: "passes" if spec_document(value[0]) == value[1] else (
        f"gave {spec_document(value[0])!r}"), cases=(
        ("sorted, compact and ASCII", ({"b": [1, {"d": 2, "c": None}], "a": "é"}, '{"a":"\\u00e9","b":[1,{"c":null,"d":2}]}'), "passes"),
        ("each kind of JSON", ({"z": [True, False, None, -1, 0.5, "\"\\\n"], "a": {}}, '{"a":{},"z":[true,false,null,-1,0.5,"\\"\\\\\\n"]}'), "passes"))),
    "card-type": Rule("card-hash", "The SHA-256 of a lens card's lens, version, text and findings", calling(card_sha256), cases=(
        ("the neutral card", NEUTRAL, "passes"), ("an object with a card's fields", _CardLike(), "refused"),
        ("a SeatCard subclass", _Card(NEUTRAL.lens, NEUTRAL.version, NEUTRAL.text, NEUTRAL.findings), "refused")), domain=lambda: D.kinds(NEUTRAL),
        oracle=lambda value: verdict(card_holds(value))),
    "card-value": Rule("card-hash", "as canonical JSON", lambda card: "passes" if card_sha256(card) == hashlib.sha256(json.dumps(
        {"lens": card.lens, "version": card.version, "text": card.text, "findings": card.findings}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        else "another hash", cases=(("the neutral card", NEUTRAL, "passes"), ("another card", SeatCard("skeptic", "skeptic-v1", "Doubt it.", 2), "passes"))),
    "registry-specs": Rule("registry-with", "``registry`` with ``specs`` added", calling(lambda value: registry_with(SPECS, value)), cases=(
        ("a successor", V902, "passes"), ("an object with a spec's id", SimpleNamespace(spec_id="council-other-v1"), "refused"),
        ("a ProtocolSpec subclass", _Spec(V902.document), "refused"), ("a document", V902.document, "refused")),
        domain=lambda: D.kinds(V902) + [("council-quick-v1", V1), ("council-quick-v903", V903)],
        oracle=lambda value: verdict(type(value) is ProtocolSpec and hasattr(value, "spec_id") and value.spec_id not in SPECS)),
    "registry-mapping": Rule("registry-with", "``registry`` with ``specs`` added", calling(registry_with), cases=(
        ("SPECS", SPECS, "passes"), ("a dict of SPECS", dict(SPECS), "passes"), ("a list", [V1], "refused"),
        ("a spec under another id", {"council-other-v1": V1}, "refused"), ("a document under its id", {V1.spec_id: V1.document}, "refused"),
        ("an id of a str subclass", {Text(V1.spec_id): V1}, "refused")), domain=lambda: D.kinds(dict(SPECS), {V1.spec_id: V1, V902.spec_id: V902}),
        oracle=lambda value: verdict(registry_holds(value))),
    "registry-ids": Rule("registry-with", "SpecError for an id it already holds or that ``specs`` repeats", calling(lambda specs: registry_with(SPECS, *specs)),
                         cases=(("no spec", (), "passes"), ("a successor", (V902,), "passes"), ("an id it holds", (V1,), "refused"),
                                ("an id repeated", (V902, V902), "refused")),
                         domain=lambda: [(" ".join(item.spec_id for item in specs) or "none", specs) for length in range(4)
                                         for specs in itertools.product((V1, V902, V903), repeat=length)],
                         oracle=lambda specs: verdict(all(item.spec_id not in SPECS for item in specs) and len({item.spec_id for item in specs}) == len(specs))),
    "registry-immutable": Rule("registry-with", "as a new immutable mapping", mutated, cases=(
        ("SPECS with a successor", ((SPECS, V902), "set"), "refused"), ("a dict", (({},), "set"), "refused")),
        domain=lambda: [(f"{name} on registry_with({label})", (arguments, name)) for label, arguments in (("SPECS, V902", (SPECS, V902)), ("{}", ({},)),
                                                                                                         ("SPECS", (SPECS,))) for name in MUTATIONS],
        oracle=lambda value: "refused"),
    "current-type": Rule("current", "SpecError for a depth with none", calling(current_spec), cases=(
        ("quick", "quick", "passes"), ("a str subclass of quick", Text("quick"), "refused"), ("standard", "standard", "refused"), ("no text", None, "refused")),
        domain=lambda: D.kinds("quick") + D.near(("quick",)), oracle=lambda value: verdict(type(value) is str and value in spec.CURRENT_SPECS)),
    "configuration-type": Rule("pinned", "the configuration's protocol_version, spec_id and spec_hash", calling(pinned_spec), cases=(
        ("its pin", dict(V1.pin), "passes"), ("its pin and other keys", {"mode": "simulated", **V1.pin}, "passes"),
        ("a read-only mapping of its pin", MappingProxyType(dict(V1.pin)), "passes"), ("an object with a mapping's get", _Gettable(dict(V1.pin)), "refused")),
        domain=lambda: D.kinds(dict(V1.pin)), oracle=configuration_oracle),
    "pinned-registry": Rule("pinned", "the spec of ``registry`` (by default ``SPECS``)", calling(lambda registry: pinned_spec(V1.pin, registry)), cases=(
        ("the default", None, "passes"), ("SPECS", SPECS, "passes"), ("a registry without it", registry_with({}, V902), "refused")),
        domain=lambda: D.kinds(dict(SPECS)) + [("SPECS", SPECS), ("a registry of it and a successor", REGISTRY), ("a registry of a successor", registry_with({}, V902))],
        oracle=pinned_registry_oracle),
    "pin-keys": Rule("pin-keys-tuple", "What a run's configuration pins of its spec",
                     lambda key: "passes" if key in V1.pin and _outcome(lambda: pinned_spec({name: V1.pin[name] for name in V1.pin if name != key}), SpecError) == (
                         "refused") else "refused", words=("protocol_version", "spec_id", "spec_hash"), held="spec.PIN_KEYS", outside=("depth", "mode"),
                     domain=lambda: D.near(spec.PIN_KEYS), oracle=words_oracle(("protocol_version", "spec_id", "spec_hash"))),
    "pin-alterations": Rule("pinned-fails-closed", "SpecError when the configuration pins none of them, or pins an id with another hash or protocol version",
                            calling(pinned_spec), domain=pins_domain, oracle=configuration_oracle),
    "pin-gives": Rule("pin", "and ``pinned_spec`` gives the released spec a run's configuration pins", pin_gives, domain=pin_mixtures,
                      oracle=lambda value: next((f"gives {item.spec_id}" for item in (V1, V902) if value == item.pin), "refused")),
    "verify-alterations": Rule("verify-spec", "Whether the configuration pins a released spec exactly (``pinned_spec``).", verified, domain=pins_domain,
                               oracle=configuration_oracle),
    "verify-where-pinned-raises": Rule("verify", "verify_spec returns False where pinned_spec raises SpecError.", verified_as_pinned,
                                       domain=lambda: pins_domain() + D.kinds(dict(V1.pin)), oracle=configuration_oracle),
    "spec-equality": Rule("spec-equal", "Two specs are equal when their documents are.", compared,
                          domain=lambda: [(f"{left} and {right}", (x, y)) for (left, x), (right, y) in itertools.product(SPECS_COMPARED, repeat=2)],
                          oracle=lambda value: "equal" if value[0].document == value[1].document else "differs"),
    "arity-kinds": Rule("arity", "ProtocolSpec, its parts and verify_spec raise TypeError when their arguments do not match their parameters", called,
                        domain=arities, oracle=lambda value: verdict(value[3] == "matching")),
    "stage-of": Rule("stage-of", "SpecError when the spec has none", calling(V902.stage), cases=(
        ("the opening", "opening", "passes"), ("the minutes", "minutes", "passes"), ("another stage", "cross_exam", "refused"),
        ("a str subclass", Text("opening"), "refused"), ("no text", None, "refused")), domain=lambda: D.kinds("opening") + D.near(("opening", "minutes")),
        oracle=lambda value: verdict(type(value) is str and value in ("opening", "minutes"))),
    # database/columns.py
    "bind-statement": Rule("bind-check", "SQLAlchemy raises that as a ``sqlalchemy.exc.StatementError`` whose ``orig`` is the InvalidRow", statement, cases=(
        ("an aware instant", (ProtocolSpecRow, "created_at", datetime(2026, 12, 20, 12, tzinfo=timezone(timedelta(hours=2)))), "passes"),
        ("a naive instant", (ProtocolSpecRow, "created_at", datetime(2026, 12, 20, 12)), "refused"), ("a rank", (CouncilPosition, "rank", 1), "passes"),
        ("a rank that is true", (CouncilPosition, "rank", True), "refused"), ("a lean", (CouncilPosition, "p", Decimal("0.5")), "passes"),
        ("a lean that is NaN", (CouncilPosition, "p", Decimal("NaN")), "refused")), domain=new_column_values, oracle=bind_oracle),
    "assigned-checked": Rule("check-assignments", "Make each column of ``model`` whose type is one of this module's check each value assigned to it", assigned,
                             cases=(("handles", (CouncilCell, "handles", ["E1"], ["E1"]), "passes"), ("a float fact", (CouncilFrame, "facts", [0.5], None), "refused"),
                                    ("a seed past 64 bits", (council_models.CouncilSeat, "assignment_seed", I64, None), "refused"),
                                    ("an instant given as text", (CouncilDecision, "created_at", "2026-12-20T12:00:00+02:00",
                                                                  datetime(2026, 12, 20, 10, tzinfo=timezone.utc)), "passes")),
                             domain=assignments, oracle=bind_oracle),
    "assigned": Rule("assignment-check", "also checks a value when it is assigned to an instance or given to its constructor", assigned, cases=(
        ("a lean given as text", (CouncilPosition, "p", "0.5", Decimal("0.5")), "passes"),
        ("an instant two hours east", (ProtocolSpecRow, "created_at", datetime(2026, 12, 20, 12, tzinfo=timezone(timedelta(hours=2))),
                                       datetime(2026, 12, 20, 10, tzinfo=timezone.utc)), "passes"),
        ("a rank past 32 bits", (CouncilPosition, "rank", I32, None), "refused"), ("a float lean", (CouncilPosition, "p", 0.5, None), "refused")),
        domain=assignments, oracle=bind_oracle),
    "exact-types": Rule("exact-types", "Each type takes values of exactly the types below, not of a subclass", each_bound, cases=(
        ("text", (columns.Code(3), "USD"), "passes"), ("a str subclass", (columns.Code(3), Text("USD")), "refused"),
        ("words", (columns.Words(3), "USD"), "passes"), ("a str subclass of words", (columns.Words(3), Text("USD")), "refused"),
        ("an int", (columns.Whole(), 1), "passes"), ("an int subclass", (columns.Whole(), _Int(1)), "refused"),
        ("a big int", (columns.BigWhole(), 1), "passes"), ("a big int subclass", (columns.BigWhole(), _Int(1)), "refused"),
        ("a Decimal", (columns.Lean(), Decimal("0.5")), "passes"), ("a Decimal subclass", (columns.Lean(), _Decimal("0.5")), "refused"),
        ("an int subclass for a lean", (columns.Lean(), _Int(1)), "refused"), ("a str subclass for a lean", (columns.Lean(), Text("0.5")), "refused"),
        ("a datetime", (columns.Instant(), datetime(2026, 12, 20, tzinfo=timezone.utc)), "passes"),
        ("a datetime subclass", (columns.Instant(), _Moment(2026, 12, 20, tzinfo=timezone.utc)), "refused"),
        ("a str subclass for an instant", (columns.Instant(), Text("2026-12-20T10:00:00+00:00")), "refused"),
        ("a list", (columns.Json(list), ["E1"]), "passes"), ("a list subclass", (columns.Json(list), _Items(["E1"])), "refused"),
        ("a dict", (columns.Json(dict), {"a": 1}), "passes"), ("a dict subclass", (columns.Json(dict), _Object(a=1)), "refused")), domain=typed(TYPES),
        oracle=typed_oracle),
    "none": Rule("exact-types", "each type but Json passes None on", each_bound, cases=(
        *((f"None for {kind.__class__.__name__}", (kind, None), "passes") for kind in (
            columns.Code(3), columns.Words(3), columns.Whole(), columns.BigWhole(), columns.Lean(), columns.Flag(), columns.Instant())),
        ("None for a JSON list", (columns.Json(list), None), "refused"), ("None for a JSON dict", (columns.Json(dict), None), "refused"))),
    "code-length": Rule("text", "Code(length, minimum=1)", of_length(bound(columns.Code(5))), low=1, high=5, domain=shapes(1, 5), oracle=within(1, 5)),
    "words-length": Rule("text", "Words(limit, minimum=1)", of_length(bound(columns.Words(5))), low=1, high=5, domain=shapes(1, 5), oracle=within(1, 5)),
    "code-minimum": Rule("text", "a str of ``minimum`` to ``length`` (or ``limit``) characters", of_length(bound(columns.Code(5, 2))), low=2, high=5,
                         domain=shapes(2, 5), oracle=within(2, 5)),
    "words-minimum": Rule("text", "a str of ``minimum`` to ``length`` (or ``limit``) characters", of_length(bound(columns.Words(5, 3))), low=3, high=5,
                          domain=shapes(3, 5), oracle=within(3, 5)),
    "words-no-minimum": Rule("text", "a str of ``minimum`` to ``length`` (or ``limit``) characters", of_length(bound(columns.Words(5, 0))), low=0, high=5,
                             below=False, domain=shapes(0, 5, below=False), oracle=within(0, 5)),
    "text-type": Rule("text", "a str of", each_bound, cases=(
        ("a number for text", (columns.Code(5), 5), "refused"), ("bytes for words", (columns.Words(5), b"AB"), "refused")),
        domain=typed((columns.Code(5), columns.Words(5))), oracle=typed_oracle),
    "text-characters": Rule("text", "with no NUL character and no surrogate code point", each_bound, cases=(
        ("a NUL", (columns.Words(5), "A\x00"), "refused"), ("the first surrogate", (columns.Words(5), "A\ud800"), "refused"),
        ("the last surrogate", (columns.Words(5), "A\udfff"), "refused"), ("a NUL in a code", (columns.Code(5), "\x00"), "refused"),
        ("a control character", (columns.Words(5), "A\x01"), "passes"), ("the character before the surrogates", (columns.Words(5), "A퟿"), "passes"),
        ("the character after them", (columns.Words(5), "A"), "passes")), domain=text_characters, oracle=lambda value: verdict(D.storable(value[1]))),
    "code-bounds": Rule("text-bounds", "their bounds are of exactly the type int, with 0 <= minimum <= limit <= 1,000,000",
                        constructed(lambda length: columns.Code(length, 0)), low=0, high=1_000_000, whole=True, numeric=True, cases=(("a float length", 3.0, "refused"),)),
    "code-minimum-bounds": Rule("text-bounds", "their bounds are of exactly the type int, with 0 <= minimum <= limit <= 1,000,000",
                                constructed(lambda minimum: columns.Code(5, minimum)), low=0, high=5, whole=True, numeric=True),
    "words-bounds": Rule("text-bounds", "their bounds are of exactly the type int, with 0 <= minimum <= limit <= 1,000,000",
                         constructed(lambda limit: columns.Words(limit, 0)), low=0, high=1_000_000, whole=True, numeric=True, cases=(("a float limit", 3.0, "refused"),)),
    "words-minimum-bounds": Rule("text-bounds", "their bounds are of exactly the type int, with 0 <= minimum <= limit <= 1,000,000",
                                 constructed(lambda minimum: columns.Words(5, minimum)), low=0, high=5, whole=True, numeric=True),
    "bounds-types": Rule("text-bounds", "their bounds are of exactly the type int", bounds_made, domain=bounds_kinds, oracle=bounds_oracle),
    "whole": Rule("whole", "Whole and BigWhole: an int, not a bool, within a 32-bit", bound(columns.Whole()), low=-I32, high=I32 - 1, whole=True, numeric=True,
                  cases=(("a float", 1.0, "refused"), ("text", "1", "refused"), ("a Decimal", Decimal(1), "refused"))),
    "big-whole": Rule("whole", "or a 64-bit signed integer", bound(columns.BigWhole()), low=-I64, high=I64 - 1, whole=True, numeric=True, cases=(
        ("a float", 1.0, "refused"),)),
    "lean-bound": Rule("lean", "is less than 10 in absolute value", bound(columns.Lean()), low=Decimal("-9.9999"), high=Decimal("9.9999"), step=Decimal("0.0001"),
                       cases=(("9", 9, "passes"), ("10", 10, "refused"), ("-10", -10, "refused"), ("9.9999 as text", "9.9999", "passes"),
                              ("10 as text", "10", "refused"), ("-10 as text", "-10.0000", "refused"))),
    "lean-places": Rule("lean", "has at most four decimal places", bound(columns.Lean()), cases=(
        ("four places", Decimal("0.0001"), "passes"), ("five places", Decimal("0.00005"), "refused"), ("trailing zeros", Decimal("1.00000"), "passes"),
        ("five places as text", "0.00001", "refused"), ("an exponent of five places", Decimal("1E-5"), "refused")), domain=lean_domain, oracle=lean_oracle),
    "lean-types": Rule("lean", "a Decimal, an int that is not a bool, or a str that Decimal reads", bound(columns.Lean()), cases=(
        ("a Decimal", Decimal("0.5"), "passes"), ("an int", 1, "passes"), ("a str", "0.5", "passes"), ("True", True, "refused"), ("False", False, "refused"),
        ("a float", 0.5, "refused"), ("text Decimal does not read", "half", "refused")), domain=lean_domain, oracle=lean_oracle),
    "lean-finite": Rule("lean", "whose value is finite", bound(columns.Lean()), cases=(
        ("NaN", Decimal("NaN"), "refused"), ("a signalling NaN", Decimal("sNaN"), "refused"), ("an infinity", Decimal("Infinity"), "refused"),
        ("a negative infinity", Decimal("-Infinity"), "refused"), ("NaN as text", "NaN", "refused"), ("an infinity as text", "Infinity", "refused")),
        domain=lean_domain, oracle=lean_oracle),
    "flag": Rule("flag", "Flag: a bool", bound(columns.Flag()), cases=(("true", True, "passes"), ("false", False, "passes"), ("one", 1, "refused"),
                                                                     ("zero", 0, "refused"), ("text", "true", "refused")),
                 domain=lambda: [(label, value) for label, (_, value) in typed((columns.Flag(),))()], oracle=lambda value: verdict(value is None or type(value) is bool)),
    "json-kind": Rule("json", "Json(kind): a list or a dict, as ``kind`` says", each_bound, cases=(
        ("a list", (columns.Json(list), ["E1"]), "passes"), ("a dict", (columns.Json(dict), {"a": 1}), "passes"),
        ("a dict for a list", (columns.Json(list), {}), "refused"), ("a list for a dict", (columns.Json(dict), []), "refused"),
        ("a tuple for a list", (columns.Json(list), ("E1",)), "refused")), domain=typed((columns.Json(list), columns.Json(dict))), oracle=typed_oracle),
    "json-kinds": Rule("json", "Json(kind): a list or a dict", constructed(columns.Json), cases=(
        ("list", list, "passes"), ("dict", dict, "passes"), ("tuple", tuple, "refused"), ("str", str, "refused"), ("no kind", None, "refused")),
        domain=lambda: classes() + list(hostile_values().items()), oracle=lambda value: verdict(value is list or value is dict)),
    "json-values": Rule("json", "holding only None, bools, ints within a 64-bit signed integer, text with no NUL character or surrogate code point, and lists and "
                                "dicts with text keys", each_bound, cases=(
        ("each kind of value", (columns.Json(list), [None, True, False, 1, "a", [], {}]), "passes"), ("a float", (columns.Json(list), [0.5]), "refused"),
        ("a tuple", (columns.Json(list), [("E1",)]), "refused"), ("a Decimal", (columns.Json(list), [Decimal(1)]), "refused"),
        ("bytes", (columns.Json(list), [b"a"]), "refused"), ("a set", (columns.Json(list), [{1}]), "refused"),
        ("a str subclass", (columns.Json(list), [Text("a")]), "refused"), ("an int subclass", (columns.Json(list), [_Int(1)]), "refused"),
        ("a list subclass", (columns.Json(list), [_Items()]), "refused"), ("a dict subclass", (columns.Json(list), [_Object()]), "refused")),
        domain=json_values, oracle=json_oracle),
    "json-ints": Rule("json", "ints within a 64-bit signed integer", json_int, low=-I64, high=I64 - 1, numeric=True,
                      domain=lambda: [(f"{number} as {shape}", (shape, number)) for shape in ("an object's value", "an item two deep") for number in edges(-I64, I64 - 1)],
                      oracle=lambda value: verdict(-I64 <= value[1] <= I64 - 1)),
    "json-text": Rule("json", "text with no NUL character or surrogate code point, and lists and dicts with text keys", each_bound, cases=(
        ("an empty key", (columns.Json(dict), {"": 1}), "passes"), ("an empty text", (columns.Json(dict), {"a": ""}), "passes"),
        ("a NUL in a key", (columns.Json(dict), {"A\x00": 1}), "refused"), ("a surrogate in a value", (columns.Json(dict), {"a": "\udfff"}), "refused"),
        ("a key that is a number", (columns.Json(dict), {1: "a"}), "refused"), ("a key of a str subclass", (columns.Json(dict), {Text("a"): 1}), "refused")),
        domain=json_texts, oracle=json_oracle),
    "json-depth": Rule("json", "nested at most 32 deep", deep, high=32, domain=lambda: [(f"{depth} deep, lists and dicts in turn", (depth, list)) for depth in (32, 33)],
                       oracle=lambda value: verdict(value[0] <= 32)),
    "json-dict-depth": Rule("json", "nested at most 32 deep", deep_dict, high=32,
                            domain=lambda: [(f"{depth} deep, dicts and lists in turn", (depth, dict)) for depth in (32, 33)],
                            oracle=lambda value: verdict(value[0] <= 32)),
    "json-count": Rule("json", "with at most 100,000 values in all", of_count, high=100_000,
                       domain=lambda: [(f"{count} values in {shape}", (shape, count)) for shape in ("a flat dict", "a list of one-item lists") for count in (100_000, 100_001)],
                       oracle=lambda value: verdict(value[1] <= 100_000)),
    "json-characters": Rule("json", "at most 1,000,000 characters of compact JSON", characters, high=1_000_000,
                            domain=lambda: [(f"{count} characters of {filler!r}", (filler, count)) for filler in WIDTHS for count in (1_000_000, 1_000_001)],
                            oracle=lambda value: verdict(value[1] <= 1_000_000)),
    "instant-aware": Rule("instant", "Instant: an aware datetime (its utcoffset() is not None)", bound(columns.Instant()), cases=(
        ("an aware datetime", datetime(2026, 12, 20, 10, tzinfo=timezone.utc), "passes"), ("a naive datetime", datetime(2026, 12, 20, 10), "refused"),
        ("a tzinfo with no offset", datetime(2026, 12, 20, 10, tzinfo=_NoOffset()), "refused"), ("a date", date(2026, 12, 20), "refused")),
        domain=aware_moments, oracle=instant_oracle),
    "instant-years": Rule("instant", "whose time in UTC falls within the years 1 to 9999", round_trip, domain=year_ends, oracle=years_oracle),
    "instant-text": Rule("instant", "or a str of at most 64 characters with no NUL character and no surrogate code point that datetime.fromisoformat reads as "
                                    "such a datetime", bound(columns.Instant()), cases=(
        ("a time with an offset", "2026-12-20T10:00:00+00:00", "passes"), ("a time with no offset", "2026-12-20T10:00:00", "refused"),
        ("no time", "soon", "refused"), ("empty", "", "refused")), domain=D.instant_texts, oracle=instant_oracle),
    "instant-length": Rule("instant", "a str of at most 64 characters", instant_of_length, high=64,
                           domain=lambda: [(f"{length} with {separator!r} as its separator", (length, separator)) for separator in D.FILLERS[1:] for length in (64, 65)],
                           oracle=lambda value: verdict(value[0] <= 64)),
    "instant-utc": Rule("instant", INSTANT_UTC, round_trip, cases=(
        ("two hours east", datetime(2026, 12, 20, 12, tzinfo=timezone(timedelta(hours=2))), "passes"),
        ("seven hours west", datetime(2026, 12, 20, 3, tzinfo=timezone(timedelta(hours=-7))), "passes")), domain=moments_at_offsets, oracle=utc_oracle),
    "instant-read": Rule("instant", INSTANT_UTC, read_back, cases=(
        ("5 h 45 min east", datetime(2026, 12, 20, 15, 45, tzinfo=timezone(timedelta(hours=5, minutes=45))), "passes"),
        ("seven hours west", datetime(2026, 12, 20, 3, tzinfo=timezone(timedelta(hours=-7))), "passes")), domain=moments_at_offsets,
        oracle=lambda value: "passes"),
    "check-assignments-type": Rule("check-assignments-refuses", "InvalidRow when ``model`` is not a mapped class of database/models.py's Base",
                                   constructed(columns.check_assignments), cases=(
        ("Base", council_models.Base, "refused"), ("a class that is not mapped", object, "refused"), ("a mapped row", ProtocolSpecRow(), "refused"),
        ("a name", "ProtocolSpecRow", "refused")), domain=classes, oracle=classes_oracle),
    "unstorable-characters": Rule("unstorable", "A NUL character or a surrogate code point: the characters domain/frame.py ``storable`` refuses.", unstorable,
                                  domain=unstorable_domain, oracle=lambda value: verdict(D.storable(value))),
    # database/council_models.py
    "one-of-words": Rule("one-of", "hold 1 to 64 ASCII letters, digits, hyphens and underscores", constructed(lambda value: one_of("verdict", (value,))), cases=(
        ("letters, digits, a hyphen and an underscore", "Ab-1_c", "passes"), ("a space", "pass fail", "refused"), ("a quote", "pass'", "refused"),
        ("a dot", "pass.fail", "refused"), ("a letter outside ASCII", "päss", "refused"), ("a number", 1, "refused")),
        domain=lambda: D.code_points(D.BMP_AND_PLANE_ENDS) + D.near(("pass", "a-b_9"), D.CHARACTERS) + D.kinds("pass"), oracle=word_oracle),
    "one-of-column-characters": Rule("one-of", "``column`` and each value are of exactly the type str", constructed(lambda value: one_of(value, ("pass",))),
                                     domain=lambda: D.code_points(D.BMP_AND_PLANE_ENDS) + D.near(("verdict", "a-b_9"), D.CHARACTERS) + D.kinds("verdict"),
                                     oracle=word_oracle),
    "one-of-values": Rule("one-of", "``values`` is of exactly the type tuple and holds at least one value", constructed(lambda values: one_of("verdict", values)),
                          cases=(("one value", ("pass",), "passes"), ("two values", ("pass", "fail"), "passes"), ("no value", (), "refused"),
                                 ("a list", ["pass"], "refused")), domain=lambda: D.kinds(("pass", "fail")), oracle=one_of_values_oracle),
    "one-of-length": Rule("one-of", "hold 1 to 64 ASCII letters", lambda length: constructed(lambda size: one_of("verdict", ("w" * size,)))(length), low=1,
                          high=64),
    "one-of-column": Rule("one-of", "``column`` and each value are of exactly the type str", constructed(lambda column: one_of("v" * column if type(column) is int
                                                                                                                                    else column, ("pass",))),
                          low=1, high=64, cases=(("a column with a space", "a b", "refused"), ("a column of digits and an underscore", "v_1", "passes"))),
    "question-column": Rule("types-first", COLUMN, column(CouncilFrame, "question"), low=1, high=frame.MAX_QUESTION, domain=shapes(1, frame.MAX_QUESTION),
                            oracle=within(1, frame.MAX_QUESTION)),
    "label-column": Rule("types-first", COLUMN, column(CouncilFrameOption, "label"), low=1, high=frame.MAX_TEXT, domain=shapes(1, frame.MAX_TEXT),
                         oracle=within(1, frame.MAX_TEXT)),
    "criterion-label-column": Rule("types-first", COLUMN, column(CouncilFrameCriterion, "label"), low=1, high=frame.MAX_TEXT, domain=shapes(1, frame.MAX_TEXT),
                                   oracle=within(1, frame.MAX_TEXT)),
    "timezone-column": Rule("types-first", COLUMN, column(CouncilFrame, "timezone"), low=1, high=frame.MAX_TIMEZONE, domain=shapes(1, frame.MAX_TIMEZONE),
                            oracle=within(1, frame.MAX_TIMEZONE)),
    "reason-column": Rule("types-first", COLUMN, column(CouncilCell, "reason"), low=0, high=board.MAX_STATEMENT, below=False,
                          domain=shapes(0, board.MAX_STATEMENT, below=False), oracle=within(0, board.MAX_STATEMENT)),
    "quote-column": Rule("types-first", COLUMN, column(CouncilQuote, "text"), low=1, high=dict(quotes.LIMITS)["quote"], domain=shapes(1, dict(quotes.LIMITS)["quote"]),
                         oracle=within(1, dict(quotes.LIMITS)["quote"])),
    "decisive-default": Rule("cell-row", "One seat's verdict on one option and criterion in one round", stored_without, cases=(
        ("a cell stored without decisive", "decisive", "reads back as False"),)),
    "record-limit": Rule("row-limits", "the longest decision record a row holds", column(CouncilDecision, "record"), low=1, high=1_000_000,
                         domain=shapes(1, 1_000_000), oracle=within(1, 1_000_000)),
    "body-limit": Rule("row-limits", "The longest spec document (deliberation/spec.py MAX_DOCUMENT)", column(ProtocolSpecRow, "body"), low=1,
                       high=spec.MAX_DOCUMENT, domain=shapes(1, spec.MAX_DOCUMENT), oracle=within(1, spec.MAX_DOCUMENT)),
    "stored-id": Rule("stored-spec", "The spec stored under ``spec_id``, built again from its stored document", stored_under_id_of, high=64),
    "stored-document": Rule("stored-spec", "or the stored document does not hash to the stored hash or is not a valid spec of that id", stored_with, cases=(
        ("its document", {}, "passes"), ("a letter outside ASCII", {"body": V1.document.replace("neutral-v1", "neutral-v¹")}, "refused"),
        ("another document", {"body": V1.document.replace("300", "301")}, "refused"),
        ("a document of another id, with its hash", {"body": V902.document, "spec_hash": V902.spec_hash}, "refused"),
        ("a document that is no spec, with its hash", {"body": "{}", "spec_hash": hashlib.sha256(b"{}").hexdigest()}, "refused")),
        domain=stored_changes, oracle=stored_oracle),
    "record-fields": Rule("record-spec", "the row stored for its id when it holds the same hash, document and protocol version", recorded_over, cases=(
        ("the same row", {}, "passes"), ("another hash", {"spec_hash": "0" * 64}, "refused"),
        ("another document", {"body": V1.document.replace("300", "301")}, "refused"), ("another protocol version", {"protocol_version": "council-v2"}, "refused")),
        domain=recorded_changes, oracle=lambda changes: verdict(all(STORED_V1[key] == value for key, value in changes.items()))),
    "record-stale": Rule("record-spec", "SpecError when the stored row holds others", recorded_again_over, cases=(
        ("a row that did not change", {}, "passes"), ("a row whose document changed under the session's copy", {"body": V1.document.replace("300", "301")},
                                                     "refused"))),
    "record-type": Rule("record-spec", "or when ``spec`` is not of exactly the type ProtocolSpec or does not hold a spec's document", recording, cases=(
        ("a spec", V1, "passes"), ("its document", V1.document, "refused"), ("a ProtocolSpec subclass", _Spec(V1.document), "refused"),
        ("an object with a spec's fields", SimpleNamespace(spec_id=V1.spec_id, spec_hash=V1.spec_hash, protocol_version=V1.protocol_version,
                                                           document=V1.document), "refused")), domain=records, oracle=record_oracle),
    "purge-subsets": Rule("purge", "Delete every council row of the runs ``run_ids`` names, a list of run ids; the stored specs stay, as no run owns one.", purged,
                          domain=purge_subsets, oracle=purge_of),
    "purge-run-ids": Rule("purge-refuses", "InvalidRow when ``run_ids`` is not a list of str, of exactly those types.",
                          lambda value: _outcome(lambda: purge_council_rows(_Statements(), value), columns.InvalidRow),
                          domain=lambda: D.kinds(["run_a", "run_b"], []), oracle=run_ids_oracle),
    "compare-pairs": Rule("compare", "a value of another type than the stored one counts as a change, so it is bound and checked, and the comparison raises "
                                     "nothing", compare_values, domain=compare_pairs, oracle=same_type_and_equal),
}
#: The rules whose cases are their whole domain, each with why.
CASES_ARE_THE_DOMAIN = {
    "hash": "the hash is a function of a document's bytes: its cases are council-quick-v1's document and a successor's",
    "canonical-form": "the form is a function of the dict, and its cases hold each kind of JSON value and each choice the form makes: sorted keys, nesting, "
                      "separators, escapes and null",
    "card-value": "the hash is a function of a card's four fields: its cases are the neutral card and a card with each field another",
    "none": "the rule is of one value, None, and its cases try it with each column type",
    "decisive-default": "the default of decisive, read back from a row stored without it: one value",
    "record-stale": "the session's copy of the stored row is stale or it is not: its two cases",
}
#: The rules whose cases expect one outcome, each with why.
ONE_SIDED = {
    "hash": "each spec's hash is its document's: the rule gives a value, and refuses none",
    "canonical-form": "the form of each dict is the canonical JSON: the rule gives a text, and refuses none",
    "card-value": "each card's hash is that of its fields: the rule gives a value, and refuses none",
    "immutable": "a frozen spec or part refuses each change of a field; it takes none",
    "registry-immutable": "a registry registry_with makes refuses each mutation; it takes none",
    "decisive-default": "a read gives the default; it refuses nothing",
    "instant-read": "a read gives each datetime a database gives back in UTC; it refuses none",
}
#: The rows of BEHAVIOURS that no rule holds, each with where their whole domain is checked (or why they state no rule),
#: and the tests that check it.
ROWS_HELD_ELSEWHERE = {
    "database-refuses": ("a heading of the rows below it", ()),
    "spec-error": ("a definition: what SpecError is", ()), "invalid-row": ("a definition: what InvalidRow is", ()),
    "spec-seat": ("a definition of SpecSeat, whose fields the seats rules hold", ()), "spec-stage": ("a definition of Stage, whose fields the stages rules hold", ()),
    "spec-type": ("a definition of ProtocolSpec, whose values the rules of its module's docstring hold", ()),
    "lean-and-words": ("each CHECK constraint over every combination of the values schema_support.DOMAINS gives its group's columns, against its oracle", ("test_council_schema.py::test_each_check_constraint_takes_exactly_the_rows_its_oracle_allows",
                                                "test_council_tables_postgres.py::test_postgresql_takes_exactly_the_rows_each_check_constraints_oracle_allows")),
    "decision-rules": ("the same, for ck_decisions_recommended and the spec's foreign key", ("test_council_schema.py::test_each_check_constraint_takes_exactly_the_rows_its_oracle_allows",
                                                                                              "test_council_schema.py::test_the_database_refuses_each_write_of_constraints_with_integrity_error")),
    "position-option": ("the same, for ck_positions_option_id", ("test_council_schema.py::test_each_check_constraint_takes_exactly_the_rows_its_oracle_allows",)),
    "quote-row": ("the same, for ck_quotes_cell", ("test_council_schema.py::test_each_check_constraint_takes_exactly_the_rows_its_oracle_allows",)),
    "position-row": ("the same, for ck_positions_p and ck_positions_rank; the ranking's keys by CONSTRAINTS",
                     ("test_council_schema.py::test_each_check_constraint_takes_exactly_the_rows_its_oracle_allows",
                      "test_council_schema.py::test_the_database_refuses_each_write_of_constraints_with_integrity_error")),
    "outside-frame": ("a foreign key: CONSTRAINTS writes an id of no frame and of another run's frame, the removal test shows each key is the reason, and "
                      "PostgreSQL names it", ("test_council_schema.py::test_the_database_refuses_each_write_of_constraints_with_integrity_error",
                                              "test_council_schema.py::test_each_named_constraint_is_the_only_reason_its_writes_are_refused",
                                              "test_council_tables_postgres.py::test_postgresql_refuses_each_write_with_an_integrity_error_that_names_its_constraint")),
    "own-step": ("a foreign key: CONSTRAINTS writes another seat's, another round's and another run's step", (
        "test_council_schema.py::test_the_database_refuses_each_write_of_constraints_with_integrity_error",
        "test_council_schema.py::test_each_named_constraint_is_the_only_reason_its_writes_are_refused")),
    "seat-letter": ("a foreign key: CONSTRAINTS writes a cell, position and quote of a seat the run does not have",
                    ("test_council_schema.py::test_each_named_constraint_is_the_only_reason_its_writes_are_refused",)),
    "frame-root": ("keys: the frame's primary key and each table's foreign keys, which test_constraints_names_each_named_constraint_but_the_foreign_key_targets "
                   "follows from each table to frames", ("test_council_schema.py::test_constraints_names_each_named_constraint_but_the_foreign_key_targets",)),
    "decision-row": ("a key: pk_decisions, which CONSTRAINTS writes again", ("test_council_schema.py::test_the_database_refuses_each_write_of_constraints_with_integrity_error",)),
    "spec-row": ("a key: pk_protocol_specs and uq_protocol_specs_hash, which CONSTRAINTS writes", (
        "test_council_schema.py::test_the_database_refuses_each_write_of_constraints_with_integrity_error",)),
    "check-names": ("checked for every named constraint", ("test_council_schema.py::test_constraints_names_each_named_constraint_but_the_foreign_key_targets",)),
    "values-tuples": ("checked for every tuple, by its words and by its literal", ("test_council_schema.py::test_each_word_list_check_holds_exactly_its_modules_words",
                                                                                  "test_council_behaviours.py::test_each_constant_of_a_documented_rule_holds_exactly_its_literal_words")),
    "own-copies": ("checked for every copy, by its literal and by its import of nothing of the product", (
        "test_council_schema.py::test_each_word_list_check_holds_exactly_its_modules_words",
        "test_council_behaviours.py::test_each_constant_of_a_documented_rule_holds_exactly_its_literal_words")),
    "copies-checked": ("checked for every copy", ("test_council_schema.py::test_each_word_list_check_holds_exactly_its_modules_words",)),
    "purge-order": ("checked for every table in order", ("test_council_schema.py::test_the_purge_order_deletes_each_table_before_any_table_it_references",)),
    "purge-tables": ("checked for every table in order", ("test_council_schema.py::test_the_purge_order_deletes_each_table_before_any_table_it_references",)),
    "drop-order": ("checked for every table in order", ("test_council_migration.py::test_upgrade_check_downgrade_one_and_upgrade_again_are_clean_on_sqlite",)),
    "spec-rows": ("record_spec and stored_spec, whose rules the record-* and stored-* rules hold", ("test_council_schema.py::test_recording_a_spec_twice_keeps_one_row",)),
    "record-race": ("the race's two outcomes (the same document and another) on SQLite, and two transactions on PostgreSQL", (
        "test_council_schema.py::test_a_spec_another_transaction_stores_between_the_read_and_the_insert_is_read_and_compared",
        "test_council_tables_postgres.py::test_two_transactions_that_record_one_spec_at_once_store_it_once")),
    "type-fails-closed": ("the shared hostile table over every new column, with no raw exception", (
        "test_council_schema.py::test_each_column_stores_each_hostile_value_exactly_or_refuses_it_with_its_own_error",)),
    "spec-fails-closed": ("the shared hostile table over every argument of every public call and part, with no raw exception", (
        "test_spec_registry.py::test_each_public_call_and_part_takes_or_refuses_each_hostile_value_with_spec_error",)),
    "plain-types": ("an example of SQLAlchemy's own types: its four values are the claim", (
        "test_council_schema.py::test_without_the_column_types_sqlite_keeps_these_values_or_raises_another_exception",)),
    "released": ("a constant pinned by exact equality; registry_with's refusal is the registry-ids rule", (
        "test_spec_registry.py::test_each_released_spec_keeps_its_document_and_its_hash",)),
    "specs": ("a constant pinned by exact equality", ("test_spec_registry.py::test_each_released_spec_keeps_its_document_and_its_hash",)),
    "never-edit": ("a constant pinned by exact equality", ("test_spec_registry.py::test_each_released_spec_keeps_its_document_and_its_hash",)),
    "current-specs": ("a constant pinned by exact equality", ("test_spec_registry.py::test_each_released_spec_keeps_its_document_and_its_hash",)),
    "quick-v1": ("a constant pinned by exact equality", ("test_spec_registry.py::test_each_released_spec_keeps_its_document_and_its_hash",)),
    "quick-v2": ("a constant pinned by exact equality", ("test_spec_registry.py::test_each_released_spec_keeps_its_document_and_its_hash",)),
    "pin-keys": ("a property pinned by exact equality for the released spec", ("test_spec_registry.py::test_each_released_spec_keeps_its_document_and_its_hash",)),
    "maxima": ("constants pinned by their literal", ("test_council_behaviours.py::test_each_constant_of_a_documented_rule_holds_exactly_its_literal_words",)),
    "cards": ("a constant pinned by its literal", ("test_council_behaviours.py::test_each_constant_of_a_documented_rule_holds_exactly_its_literal_words",)),
    "depths": ("a constant pinned by its literal", ("test_spec_registry.py::test_the_depths_are_those_whose_stages_have_contracts",)),
    "stage-order": ("a constant pinned by its literal", ("test_spec_registry.py::test_the_depths_are_those_whose_stages_have_contracts",)),
    "revision": ("the migration's revision, pinned by its ids", ("test_council_migration.py::test_the_council_revision_is_the_head_and_follows_the_seal_revision",)),
    "creates": ("the migration, pinned by the schema comparisons and its round trips", (
        "test_council_schema.py::test_the_orm_and_the_migration_make_the_same_council_schema",
        "test_council_migration.py::test_upgrade_check_downgrade_one_and_upgrade_again_are_clean_on_sqlite")),
    "no-row-changed": ("the migration, pinned by the saved rows", ("test_council_migration.py::test_the_upgrade_and_the_downgrade_keep_every_saved_row",)),
    "downgrade": ("the migration, pinned by its round trips", ("test_council_migration.py::test_upgrade_check_downgrade_one_and_upgrade_again_are_clean_on_sqlite",)),
}


def cases(rule: Rule) -> list[tuple[str, object, str]]:
    """The cases of ``rule``: its own, those its edges give, its words and the values outside them, and each value of its
    domain with what its oracle gives (or how its oracle failed)."""
    found = list(rule.cases)
    if rule.low is not None:
        if rule.below:
            found.append((f"one step below {rule.low}", rule.low - rule.step, "refused"))
        found.append((f"the low edge {rule.low}", rule.low, "passes"))
    if rule.high is not None:
        found += [(f"the high edge {rule.high}", rule.high, "passes"), (f"one step past {rule.high}", rule.high + rule.step, "refused")]
    if rule.whole:
        found += [("True", True, "refused"), ("False", False, "refused")]
    found += [(f"the word {word!r}", word, "passes") for word in rule.words]
    found += [(f"{value!r}, which is not one of its words", value, "refused") for value in rule.outside]
    for label, value in (rule.domain() if rule.domain is not None else ()):
        try:
            expected = rule.oracle(value)
        except Exception as error:  # noqa: BLE001 - an oracle that raises is reported to the test
            expected = f"its oracle raised {type(error).__name__}"
        found.append((f"{label} (generated)", value, expected))
    return found


def _held(name: str) -> tuple:
    module, _, attribute = name.partition(".")
    return tuple(getattr(MODULES[module], attribute))


@pins("spec-identity", "document", "hash", "keys", "spec-id", "words", "seats", "gates", "stages", "active", "numbers", "canonical", "card-hash",
      "registry-with", "current", "pinned", "pin-keys-tuple", "pinned-fails-closed", "pin", "verify-spec", "verify", "spec-equal", "arity", "stage-of",
      "bind-check", "check-assignments", "assignment-check", "exact-types", "text", "text-bounds", "whole", "lean", "flag", "json", "instant",
      "check-assignments-refuses", "unstorable", "one-of", "types-first", "cell-row", "row-limits", "stored-spec", "record-spec", "purge", "purge-refuses",
      "compare")
def test_each_rule_of_the_documented_texts_passes_its_edges_and_refuses_one_step_past_them(tmp_path):
    """Each rule of RULES: its phrase is words of its behaviour, the tuple it names holds exactly its words, and each of its
    cases (``cases``: its own, its edges, its words, the values outside them and its generated domain with its oracle's
    answers) gives what it must. The probes that store rows use one SQLite database made from the ORM metadata."""
    _Database.made = factory(f"sqlite:///{tmp_path / 'rules.sqlite'}", "metadata")
    problems, tried = [], 0
    try:
        for name, rule in RULES.items():
            if rule.phrase not in BEHAVIOURS[rule.behaviour].words:
                problems.append(f"{name}: its phrase is not words of behaviour {rule.behaviour}")
            if rule.held is not None and _held(rule.held) != rule.words:
                problems.append(f"{name}: {rule.held} holds {_held(rule.held)!r}, not {rule.words!r}")
            found_cases = cases(rule)
            if not found_cases:
                problems.append(f"{name}: no case")
            for label, value, expected in found_cases:
                tried += 1
                try:
                    found = rule.probe(value)
                except Exception as error:  # noqa: BLE001 - reported to the test
                    found = f"raised {type(error).__name__}"
                if found != expected:
                    problems.append(f"{name}: {label}: {found}, not {expected}")
    finally:
        _Database.made.kw["bind"].dispose()
        _Database.made = None
    assert not problems, f"{len(problems)} of {tried} cases:\n" + "\n".join(problems[:60])
    assert set(test_each_rule_of_the_documented_texts_passes_its_edges_and_refuses_one_step_past_them.pins) == {rule.behaviour for rule in RULES.values()}


def _functions(path: Path) -> set[str]:
    return {node.name for node in ast.parse(path.read_text(encoding="utf-8")).body if isinstance(node, ast.FunctionDef)}


DOMAINS_MODULE = HERE / "domains.py"


def test_each_documented_rule_is_checked_over_a_generated_domain_or_has_its_whole_domain_as_cases():
    """Fails unless each rule of RULES has edges, or a domain and an oracle, or is listed in CASES_ARE_THE_DOMAIN; each rule
    with a domain has an oracle, and the reverse; each rule but those of ONE_SIDED expects two outcomes or more over its
    cases, and each of ONE_SIDED one; each name of CASES_ARE_THE_DOMAIN and ONE_SIDED is a rule's; each row of BEHAVIOURS
    is held by a rule or listed in ROWS_HELD_ELSEWHERE, not both, each name ROWS_HELD_ELSEWHERE lists is a row's, and each
    test it names is a test of TEST_MODULES; schema_support.check_declaration_problems is empty; the classes
    schema_support.classes builds add no mapper or table to Base; and domains.py imports only the standard library and
    simulator_support.py's hostile_values."""
    problems = []
    for name, rule in RULES.items():
        ranged, generated = rule.low is not None or rule.high is not None, rule.domain is not None and rule.oracle is not None
        if (rule.domain is None) is not (rule.oracle is None):
            problems.append(f"{name}: a domain and an oracle go together")
        if not (ranged or generated or name in CASES_ARE_THE_DOMAIN):
            problems.append(f"{name}: neither edges nor a generated domain, and CASES_ARE_THE_DOMAIN does not list it")
        outcomes = {expected for _, _, expected in cases(rule)}
        if (len(outcomes) == 1) is not (name in ONE_SIDED):
            problems.append(f"{name}: its cases expect {sorted(outcomes)[:4]}, and ONE_SIDED {'lists' if name in ONE_SIDED else 'does not list'} it")
    problems += [f"{name}: a ledger names it, but it is not a rule" for name in sorted((set(CASES_ARE_THE_DOMAIN) | set(ONE_SIDED)) - set(RULES))]
    held = {rule.behaviour for rule in RULES.values()}
    problems += [f"{name}: no rule holds it, and ROWS_HELD_ELSEWHERE does not list it" for name in BEHAVIOURS if name not in held and name not in ROWS_HELD_ELSEWHERE]
    problems += [f"{name}: a rule holds it, and ROWS_HELD_ELSEWHERE lists it" for name in ROWS_HELD_ELSEWHERE if name in held or name not in BEHAVIOURS]
    tests = {f"{path.name}::{function}" for path in TEST_MODULES for function in _functions(path) if function.startswith("test_")}
    problems += [f"{name}: {test} is not a test of TEST_MODULES" for name, (_, cited) in ROWS_HELD_ELSEWHERE.items() for test in cited if test not in tests]
    problems += check_declaration_problems()
    built = {value for _, value in classes() if issubclass(type(value), type) and value.__module__ == classes.__module__}
    problems += [f"Base maps {mapper.class_.__name__}, a class of schema_support.classes" for mapper in council_models.Base.registry.mappers if mapper.class_ in built]
    problems += [f"Base's metadata holds {name}" for name in council_models.Base.metadata.tables if name == "council_other_rows"]
    imported = {f"{node.module}.{alias.name}" if isinstance(node, ast.ImportFrom) else alias.name for node in ast.walk(ast.parse(DOMAINS_MODULE.read_text()))
                if isinstance(node, (ast.Import, ast.ImportFrom)) for alias in node.names}
    problems += [f"domains.py imports {name}" for name in sorted(imported) if name.split(".")[0] not in sys.stdlib_module_names
                 and name != "backend.tests.council.simulator_support.hostile_values"]
    assert problems == []


#: The word lists of database/council_models.py, as literals (lead, 2026-12-20 08:12, LITERAL PINS).
LITERAL_VALUES = {
    "OPTION_VALUES": ("O1", "O2", "O3", "O4", "O5", "O6", "O7", "O8"), "ALTERNATIVE_VALUES": ("O1", "O2", "O3", "O4", "O5", "O6", "O7", "O8", "DEFER"),
    "CRITERION_VALUES": ("K1", "K2", "K3", "K4", "K5", "K6", "K7", "K8", "K9", "K10", "K11", "K12"), "SEAT_VALUES": ("A", "B", "C", "D", "E"),
    "EVIDENCE_HANDLE_VALUES": tuple(f"E{index}" for index in range(1, 151)), "KIND_VALUES": ("choose_one", "yes_no"), "ROLE_VALUES": ("candidate", "baseline"),
    "LIMIT_VALUES": ("budget", "deadline", "lead_time"), "VENDOR_VALUES": ("openai", "anthropic", "google"), "DUTY_VALUES": ("seat", "advocate"),
    "VERDICT_VALUES": ("pass", "fail", "not_applicable", "unknown"), "EVIDENCE_VALUES": ("verified", "calculation", "owner", "unverified"),
    "PARTY_VALUES": ("O1", "O2", "O3", "O4", "O5", "O6", "O7", "O8", "owner", "neutral", "unbound"),
    "OUTCOME_VALUES": ("verified", "mismatch", "too_short", "numbers_missing"),
    "STATUS_VALUES": ("consensus", "majority", "split", "needs_evidence", "no_feasible_option", "insufficient_openings"),
    "READINESS_VALUES": ("ready_to_choose", "conditional", "no_feasible_option", "insufficient_evidence"), "RULE_VALUES": ("board-decision-v2",),
    "PROTOCOL_VALUES": ("council-v1",), "CONTRACT_VALUES": ("rr_opening_v1", "rr_minutes_v1"),
}


@pins("values-tuples", "own-copies", "one-of", "spec-id", "unstorable", "words", "stages", "pin-keys-tuple", "maxima", "cards", "whole", "lean", "json",
      "row-limits")
def test_each_constant_of_a_documented_rule_holds_exactly_its_literal_words():
    """Each word list of database/council_models.py, and the migration's copy of it, is its literal tuple; and the patterns,
    words and bounds of the documented rules of the three modules are their literals."""
    assert {name: getattr(council_models, name) for name in council_models.__all__ if name.endswith("_VALUES")} == LITERAL_VALUES
    assert {name: getattr(MODULES["council_tables_migration"], name) for name in LITERAL_VALUES} == LITERAL_VALUES
    assert (council_models.WORD.pattern, council_models.MAX_SPEC_DOCUMENT, council_models.MAX_RECORD) == (r"[A-Za-z0-9_-]+", 16_384, 1_000_000)
    assert (spec.SPEC_ID.pattern, spec.MAX_SPEC_ID, spec.MAX_DOCUMENT) == (r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*-v[1-9][0-9]{0,3}", 64, 16_384)
    assert (spec.PROTOCOL_VERSIONS, spec.DEPTHS, spec.EFFORTS, spec.LETTERS, spec.PIN_KEYS, tuple(spec.STAGES.items()), tuple(spec.CARDS)) == (
        ("council-v1",), ("quick",), ("low", "medium", "high"), "ABCDE", ("protocol_version", "spec_id", "spec_hash"),
        (("opening", "rr_opening_v1"), ("minutes", "rr_minutes_v1")), (("neutral", "neutral-v1"),))
    assert (spec.MAX_OUTPUT_TOKENS, spec.MAX_CEILING_SECONDS, spec.MAX_ACTIVE_SECONDS) == (1_000_000, 3_600, 86_400)
    assert (columns.UNSTORABLE.pattern, columns.INT32, columns.INT64, columns.LEAN_PLACES, columns.LEAN_BOUND, columns.MAX_DEPTH, columns.MAX_VALUES,
            columns.MAX_JSON) == ("[\x00\ud800-\udfff]", (-2**31, 2**31 - 1), (-2**63, 2**63 - 1), Decimal("0.0001"), Decimal(10), 32, 100_000, 1_000_000)


#: A number of a behaviour's words: digits that are not part of a name (as in card_sha256 or -v2) or of a hash, digits
#: before "-bit", or a number word before "to", "or" or a unit.
NUMBER = re.compile(r"(?<![\w.-])\d(?:[\d,]*\d)?(?:\.\d+)?(?![\w-])|(?<![\w.-])\d+(?=-bit\b)|\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
                    r"\b(?=\s+(?:to|or|decimal|seats?|stages?|calls?|deep|values?|characters?|rows?)\b)")
#: Phrases of behaviours that hold a number but state no rule of RULES, by behaviour, with what pins each or why it states
#: none.
NAMED = {
    "frame-root": {"at most one row": "pk_frames, under which schema_support.CONSTRAINTS holds a second frame for a run"},
    "lean-and-words": {"0 to 1": "ck_positions_p, under which CONSTRAINTS holds leans of 1.0001 and -0.0001 and ACCEPTED leans of 0 and 1",
                       "19 columns": "len(WORD_LISTS) == 19 in test_each_word_list_check_holds_exactly_its_modules_words"},
    "lean": {"NUMERIC(5, 4)": "the type of positions.p in the ORM and the migration, which test_the_orm_and_the_migration_make_the_same_council_schema "
                              "compares"},
    "quick-v1": {"three seats": "council-quick-v1's document, which RELEASED_SPEC_SHA256 and V1_BODY of test_spec_registry.py pin",
                 "IMPROVEMENT_PLAN 4.3: low, 16,000": "the same", "4.5: the least of 240 s and 20 s + 16,000 / 50 s": "the same",
                 "2.9: 5 minutes": "the same", "2.8, rule 2": "the same"},
    "quick-v2": {"one call": "council-quick-v2's document, which RELEASED_SPEC_SHA256 and V2_BODY of test_spec_registry.py pin",
                 "IMPROVEMENT_PLAN 4.3: low, 8,000": "the same", "4.5: 180 s": "the same", "docs/adr/0030": "a reference"},
    "creates": {"IMPROVEMENT_PLAN 3.3": "a reference"},
    "position-row": {"one seat's ranking": "pk_positions and uq_positions_rank, under which CONSTRAINTS holds an alternative and a rank that a seat's "
                                           "ranking in a round repeats"},
}


def test_each_number_of_the_documented_texts_lies_in_a_rule_or_is_named():
    """Each number (NUMBER) of each behaviour's words lies within the phrase of a rule of that behaviour or a phrase NAMED
    gives for it, each phrase of NAMED is words of its behaviour, and each tuple of text of deliberation/spec.py is the
    tuple a rule holds."""
    covered: dict[str, list[tuple[int, int]]] = {}
    phrases = [(rule.behaviour, rule.phrase) for rule in RULES.values()] + [(name, phrase) for name, held in NAMED.items() for phrase in held]
    for behaviour, phrase in phrases:
        assert phrase in BEHAVIOURS[behaviour].words, (behaviour, phrase)
        covered.setdefault(behaviour, []).extend((match.start(), match.end()) for match in re.finditer(re.escape(phrase), BEHAVIOURS[behaviour].words))
    loose = [f"{name}: {match.group()!r} in ...{item.words[max(0, match.start() - 30):match.end() + 30]}..." for name, item in BEHAVIOURS.items()
             for match in NUMBER.finditer(item.words) if not any(start <= match.start() and match.end() <= end for start, end in covered.get(name, []))]
    assert loose == []
    tuples = {f"spec.{name}" for name, value in vars(spec).items() if type(value) is tuple and value and all(type(item) is str for item in value)
              and name != "__all__"}
    assert tuples - {rule.held for rule in RULES.values()} == set()


WHOLE_NUMBER_RANGES = sorted(name for name, rule in RULES.items() if rule.numeric)


@pins("gates", "stages", "active", "text-bounds", "whole", "json")
@settings(max_examples=300, derandomize=True, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(st.data())
def test_each_whole_number_range_takes_exactly_its_range(data):
    """A rule of RULES whose range is of whole-number values, and an int near one of its edges, 0, 1, -1 or a huge int of the
    shared hostile set: the rule passes the int when it lies in the range and refuses it otherwise."""
    rule = RULES[data.draw(st.sampled_from(WHOLE_NUMBER_RANGES))]
    near = st.sampled_from((rule.low, rule.high)).flatmap(lambda edge: st.integers(edge - 3, edge + 3))
    value = data.draw(st.one_of(near, st.sampled_from((0, 1, -1, 10**400, -10**400, 2**63, -2**63 - 1))))
    assert set(test_each_whole_number_range_takes_exactly_its_range.pins) == {RULES[name].behaviour for name in WHOLE_NUMBER_RANGES}
    assert rule.probe(value) == ("passes" if rule.low <= value <= rule.high else "refused"), (rule.phrase, value)
