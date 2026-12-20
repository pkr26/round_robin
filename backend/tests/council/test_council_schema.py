"""The Council's tables (database/council_models.py, migration b2bdcb365cfd; IMPROVEMENT_PLAN 3.3) on SQLite.

- With the tables made from the ORM metadata and from the migrations: a lean of 1.2 and a cell for an option outside its
  run's frame are each refused with IntegrityError, as is each write of schema_support.CONSTRAINTS, and SQLite's message
  names the CHECK constraint, or the columns of the unique key or primary key, that each write under one of those breaks;
  and each row of schema_support.ACCEPTED is stored.
- Each column's type refuses each value of the shared hostile table that it does not store exactly.
- CONSTRAINTS has an entry for each named constraint of the council tables and of the council parts of steps but the
  two foreign-key targets, and tables made from the ORM metadata without one of those constraints, but the primary keys,
  accept each of its writes: with SQLite's foreign keys on, and for ck_positions_alternative with them off.
- Each CHECK constraint that keeps a column in a list of words holds, in the ORM and in the migration, the words of the
  module that defines them; and the ORM and the migration make the same council tables.
- With the tables made from the ORM metadata and from the migrations, each combination of the values
  schema_support.DOMAINS gives the columns of each group of CHECK constraints is refused exactly when an oracle of
  schema_support.CHECKS says it breaks a rule, and then for a rule it breaks, and a Hypothesis property checks rows drawn
  beyond DOMAINS the same way; and the SQL of each CHECK constraint, in the ORM and in the migration, as each writes it
  for SQLite and for PostgreSQL, is the SQL schema_support.check_sql generates from the constants of the modules that
  define its rule.
- Deleting a meeting, re-applying its deletion, a backup and a restore treat the council rows as other rows of a run.
- record_spec keeps one row for a spec recorded twice, in two sessions and in one, where it warns nothing; and when
  another transaction stores a row under the spec's id after record_spec's read found none, record_spec gives that row
  back when it holds the spec's document and raises SpecError when it holds another.

backend/tests/integration/test_council_tables_postgres.py runs the writes, the rows and the comparison on PostgreSQL.
"""

from __future__ import annotations

import ast
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import textwrap
from uuid import uuid4
import warnings

from alembic import command
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
import pytest
from sqlalchemy import CheckConstraint, ForeignKeyConstraint, Index, PrimaryKeyConstraint, UniqueConstraint, func, inspect, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import StatementError
from sqlalchemy.schema import CreateTable

from backend.tests.council import schema_support
from backend.tests.council.documented import pins
from backend.tests.council.schema_support import (ACCEPTED, CONSTRAINTS, COUNCIL_TABLES, DOMAINS, FK_TARGETS, IMPLIED, MIGRATION, SEEDED_COUNTS, SPEC, TABLES,
                                                  WORD_LISTS, accepted_problems, check_problems, check_row, check_sql, counts, drawn_rows, factory, groups,
                                                  hostile_problems, migration, named_constraints, new_columns, offline_upgrade, outcome, plain_types_keep, rows,
                                                  schema, seed, seed_full, sqlite_factory, without, word_lists)
from backend.tests.council.simulator_support import Hostile, hostile_values
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database import columns, council_models
from round_robin.database.council_models import (COUNCIL_MODELS, CouncilCell, CouncilDecision, CouncilFrame, CouncilPosition, CouncilSeat, ProtocolSpecRow,
                                                 one_of, purge_council_rows, record_spec)
from round_robin.database.models import Base, Step
from round_robin.operations.recovery import alembic_config, backup, purge_record, restore_verify

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(params=("metadata", "migrated"))
def seeded(request, tmp_path):
    made = factory(f"sqlite:///{tmp_path / 'council.sqlite'}", request.param)
    with made.begin() as session:
        run = seed(session)
    yield made, run
    made.kw["bind"].dispose()


@pins("lean-and-words", "database-refuses")
def test_a_lean_of_1_2_is_refused_with_integrity_error(seeded):
    made, run = seeded
    assert outcome(made, run, CONSTRAINTS["ck_positions_p"]["a lean of 1.2"])[0] == "refused"


@pins("outside-frame")
def test_a_cell_for_an_option_outside_its_runs_frame_is_refused_with_integrity_error(seeded):
    made, run = seeded
    # O8 is an option of no frame here, and O4 is an option of another run's frame, not of this run's.
    assert {label: outcome(made, run, change)[0] for label, change in CONSTRAINTS["fk_cells_option"].items()} == {
        "a cell for O8, which the frame does not have": "refused", "a cell for O4, an option of another run's frame": "refused"}


def _message(name: str, table: str, item) -> str:
    """SQLite's message for a write that breaks ``item``: its name for a CHECK constraint, the columns of a unique key or a
    primary key, and none for a foreign key."""
    if isinstance(item, CheckConstraint):
        return f"CHECK constraint failed: {name}"
    if isinstance(item, ForeignKeyConstraint):
        return "FOREIGN KEY constraint failed"
    return "UNIQUE constraint failed: " + ", ".join(f"{table}.{column.name}" for column in item.columns)


@pins("database-refuses", "outside-frame", "own-step", "lean-and-words", "decision-rules", "frame-root", "cell-row", "position-row", "position-option",
      "quote-row", "decision-row", "spec-row", "seat-letter")
def test_the_database_refuses_each_write_of_constraints_with_integrity_error(seeded):
    made, run = seeded
    names = named_constraints()
    assert counts(made) == SEEDED_COUNTS
    found = {}
    for name, writes in CONSTRAINTS.items():
        for label, change in writes.items():
            result, error = outcome(made, run, change)
            if result != "refused" or str(error.orig) != _message(name, *names[name]):
                found[f"{name}: {label}"] = (result, str(getattr(error, "orig", error))[:120])
    assert found == {}
    assert counts(made) == SEEDED_COUNTS


@pins("check-names", "frame-root")
def test_constraints_names_each_named_constraint_but_the_foreign_key_targets():
    names = named_constraints()
    assert None not in names and len(names) == 73, sorted(name for name in names if name)
    assert set(CONSTRAINTS) == set(names) - FK_TARGETS, (sorted(set(names) - FK_TARGETS - set(CONSTRAINTS)), sorted(set(CONSTRAINTS) - set(names)))
    assert all(name.startswith(f"ck_{table}_") for name, (table, item) in names.items() if isinstance(item, CheckConstraint))
    assert {type(item) for _, item in names.values()} == {PrimaryKeyConstraint, ForeignKeyConstraint, UniqueConstraint, CheckConstraint, Index}
    keys = [key for table in Base.metadata.tables.values() if table.name in COUNCIL_TABLES for key in table.foreign_key_constraints]
    for name in FK_TARGETS:
        table_name, item = names[name]
        table, held = Base.metadata.tables[table_name], tuple(column.name for column in item.columns)
        # It holds its table's primary key, so it is unique while the key is, and a foreign key names exactly its columns.
        assert set(table.primary_key.columns.keys()) <= set(held), name
        assert any(key.referred_table is table and tuple(element.column.name for element in key.elements) == held for key in keys), name
    assert all(set(implied) <= set(CONSTRAINTS) and name in CONSTRAINTS for name, implied in IMPLIED.items())
    # Each table but protocol_specs reaches its run's frame through foreign keys.
    reach = {"frames"}
    while added := {table.name for table in Base.metadata.tables.values() if table.name in COUNCIL_TABLES and table.name not in reach
                    and any(key.referred_table.name in reach for key in table.foreign_key_constraints)}:
        reach |= added
    assert reach == COUNCIL_TABLES - {"protocol_specs"}


@pins("database-refuses", "outside-frame", "own-step", "lean-and-words", "decision-rules", "seat-letter", "cell-row", "position-option", "quote-row")
def test_each_named_constraint_is_the_only_reason_its_writes_are_refused(tmp_path):
    """Tables made from the ORM metadata without one constraint, with SQLite's foreign keys on, accept each of its writes.
    The constraints of IMPLIED are refused even so, which shows what implies them, and accepted with the foreign keys off,
    where the tables with every constraint still refuse them. A primary key cannot be taken out, as foreign keys name it:
    test_the_database_refuses_each_write_of_constraints_with_integrity_error checks its writes by SQLite's message."""
    names, problems = named_constraints(), []

    def results(metadata, writes: dict, foreign_keys: bool, label: str) -> dict:
        made = sqlite_factory(f"sqlite:///{tmp_path / f'{label}.sqlite'}", metadata, foreign_keys=foreign_keys)
        with made.begin() as session:
            run = seed(session)
        found = {write: outcome(made, run, change)[0] for write, change in writes.items()}
        made.kw["bind"].dispose()
        return found
    for index, (name, writes) in enumerate(CONSTRAINTS.items()):
        if isinstance(names[name][1], PrimaryKeyConstraint):
            continue
        expected = {True: "refused", False: "accepted"} if name in IMPLIED else {True: "accepted"}
        for foreign_keys, wanted in expected.items():
            found = results(without(name), writes, foreign_keys, f"without_{index}_{foreign_keys}")
            problems += [f"{name}, foreign keys {'on' if foreign_keys else 'off'}: {write} {result}" for write, result in found.items() if result != wanted]
    for name in IMPLIED:
        found = results(Base.metadata, CONSTRAINTS[name], False, f"every_constraint_{name}")
        problems += [f"{name}, every constraint, foreign keys off: {write} {result}" for write, result in found.items() if result != "refused"]
    assert problems == []


@pins("lean-and-words", "position-row", "position-option", "quote-row", "decision-rules")
def test_the_database_stores_each_row_a_check_constraint_allows_at_its_edges(seeded):
    made, run = seeded
    assert set(ACCEPTED) == {name for name, (_, item) in named_constraints().items() if isinstance(item, CheckConstraint)} and len(ACCEPTED) == 41
    assert accepted_problems(made, run) == []
    assert counts(made) == SEEDED_COUNTS


@pins("instant", "position-row")
def test_a_seeded_run_reads_back_as_stored(seeded):
    made, run = seeded
    with made() as session:
        frame = session.get(CouncilFrame, run.run_id)
        assert (frame.kind, frame.currency, frame.horizon_months, len(frame.facts)) == ("choose_one", "USD", 12, len(run.frame.facts))
        leans = {(row.seat_id, row.alternative): row.p for row in session.scalars(select(CouncilPosition))}
        assert leans[("A", "O1")] == Decimal("1") and leans[("A", "DEFER")] == Decimal("0") and len(leans) == 12
        stored = session.get(ProtocolSpecRow, SPEC.spec_id)
        assert stored.body == SPEC.document and stored.created_at.tzinfo is timezone.utc


# --- each column's type -------------------------------------------------------------------------------------------

CHECKING_TYPES = (columns.Code, columns.Words, columns.Whole, columns.BigWhole, columns.Lean, columns.Flag, columns.Json, columns.Instant)


@pins("types-first")
def test_every_new_column_has_a_type_that_checks_its_values():
    assert [f"{model.__tablename__}.{column.name}" for model, column in new_columns() if not isinstance(column.type, CHECKING_TYPES)] == []


@pins("types-first", "bind-check", "assignment-check", "type-fails-closed", "exact-types", "flag")
def test_each_column_stores_each_hostile_value_exactly_or_refuses_it_with_its_own_error(tmp_path):
    made = factory(f"sqlite:///{tmp_path / 'hostile.sqlite'}", "metadata")
    with made.begin() as session:
        seed(session)
    problems, tally = hostile_problems(made)
    # Every value assigned to every new column was stored exactly or refused, and both happened.
    assert problems == [] and tally["raised"] == 0 and tally["stored"] + tally["refused"] == len(new_columns()) * len(hostile_values()), tally
    assert tally["stored"] >= 50 and tally["refused"] >= 5000, tally
    made.kw["bind"].dispose()
    # The one value the Core sweep leaves out: SQLAlchemy's values() raises its own exception, the ORM's check InvalidRow.
    with pytest.raises(Hostile):
        update(CouncilCell).values(reason=hostile_values()["__class__ raises"])
    with pytest.raises(columns.InvalidRow):
        CouncilCell(reason=hostile_values()["__class__ raises"])


@pins("bind-check", "assignment-check", "check-assignments", "invalid-row", "types-first", "lean", "whole", "text", "json", "instant")
def test_sqlite_would_keep_these_values_but_the_column_types_refuse_them(tmp_path):
    made = factory(f"sqlite:///{tmp_path / 'coerce.sqlite'}", "migrated")
    with made.begin() as session:
        seed(session)
    cases = {"a NaN lean": (CouncilPosition, "p", Decimal("NaN")), "a float rank": (CouncilPosition, "rank", 1.5), "a bool rank": (CouncilPosition, "rank", True),
             "an over-long reason": (CouncilCell, "reason", "A" * 2001), "a NUL in a reason": (CouncilCell, "reason", "A\x00"),
             "a lean of five places": (CouncilPosition, "p", Decimal("0.99995")), "a float lean": (CouncilPosition, "p", 0.5),
             "a naive instant": (ProtocolSpecRow, "created_at", datetime(2026, 12, 1)), "a float in JSON": (CouncilCell, "handles", [0.5]),
             "a seed past 64 bits": (CouncilSeat, "assignment_seed", 2**64)}
    outcomes = {}
    for name, (model, key, value) in cases.items():
        with made() as session:
            row = session.scalars(select(model).limit(1)).first()
            with pytest.raises(columns.InvalidRow):
                setattr(row, key, value)
            with pytest.raises(StatementError) as raised:
                session.execute(update(model).values({key: value}))
            outcomes[name] = type(raised.value.orig).__name__
            session.rollback()
    made.kw["bind"].dispose()
    assert outcomes == dict.fromkeys(cases, "InvalidRow")


@pins("plain-types")
def test_without_the_column_types_sqlite_keeps_these_values_or_raises_another_exception(tmp_path):
    from sqlalchemy import create_engine
    engine = create_engine(f"sqlite:///{tmp_path / 'plain.sqlite'}")
    assert plain_types_keep(engine) == {"a NaN lean": None, "a float seed": 1.5, "over-long text": "ABCD", "a lone surrogate": "UnicodeEncodeError"}
    engine.dispose()


@pins("lean", "instant", "json", "whole", "text", "flag", "exact-types")
def test_the_column_types_take_what_a_writer_and_a_restore_give_them():
    lean, instant = columns.Lean(), columns.Instant()
    assert lean.process_bind_param("0.5000", None) == Decimal("0.5") and lean.process_bind_param(1, None) == 1
    assert lean.process_bind_param(Decimal("-0"), None) == 0 and lean.process_bind_param(Decimal("9.9999"), None) == Decimal("9.9999")
    assert instant.process_bind_param("2026-12-20T10:00:00+00:00", None) == datetime(2026, 12, 20, 10, tzinfo=timezone.utc)
    later = instant.process_bind_param(datetime.fromisoformat("2026-12-20T12:00:00+02:00"), None)
    assert later == datetime(2026, 12, 20, 10, tzinfo=timezone.utc) and later.tzinfo is timezone.utc
    assert instant.process_result_value(datetime(2026, 12, 20, 10), None).tzinfo is timezone.utc
    assert instant.process_result_value(datetime.fromisoformat("2026-12-20T03:00:00-07:00"), None) == datetime(2026, 12, 20, 10, tzinfo=timezone.utc)
    assert instant.process_result_value(None, None) is None
    assert lean.process_bind_param("-9.9999", None) == Decimal("-9.9999") and lean.process_bind_param(Decimal("0.0001"), None) == Decimal("0.0001")
    longest = "2026-12-20T10:00:00." + "1" * 38 + "+00:00"
    assert len(longest) == 64 and instant.process_bind_param(longest, None) == datetime(2026, 12, 20, 10, 0, 0, 111111, tzinfo=timezone.utc)
    for kind, value in ((columns.Json(list), [["E1"], {"a": [True, None, 2**63 - 1, -2**63]}]), (columns.Json(dict), {}), (columns.Whole(), -2**31),
                        (columns.Whole(), 2**31 - 1), (columns.BigWhole(), 2**63 - 1), (columns.BigWhole(), -2**63), (columns.Code(3), "USD"),
                        (columns.Words(10, 0), ""), (columns.Flag(), False), (columns.Flag(), True), (columns.Json(list), ["A" * (1_000_000 - 4)])):
        assert kind.process_bind_param(value, None) == value
    for kind in (columns.Code(3), columns.Words(3), columns.Whole(), columns.BigWhole(), columns.Lean(), columns.Flag(), columns.Instant()):
        assert kind.process_bind_param(None, None) is None


@pins("text-bounds", "json", "invalid-row")
def test_the_column_types_refuse_bounds_that_are_not_whole_numbers_in_order_and_json_of_another_kind():
    refused = {"a negative length": lambda: columns.Code(-1), "a minimum past the length": lambda: columns.Code(3, 4), "a bool length": lambda: columns.Code(True),
               "a float limit": lambda: columns.Words(3.0), "a limit past 1,000,000": lambda: columns.Words(1_000_001),
               "a negative minimum": lambda: columns.Words(3, -1), "a tuple JSON": lambda: columns.Json(tuple), "a str JSON": lambda: columns.Json(str)}
    outcomes = {}
    for name, make in refused.items():
        try:
            make()
            outcomes[name] = "accepted"
        except columns.InvalidRow:
            outcomes[name] = "refused"
    assert outcomes == dict.fromkeys(refused, "refused")
    assert (columns.Code(0, 0).length, columns.Words(1_000_000, 1_000_000).limit, columns.Json(dict).kind) == (0, 1_000_000, dict)


@pins("compare")
def test_a_column_type_compares_values_of_one_type_and_its_comparison_raises_nothing():
    hostile = hostile_values()
    for kind in (columns.Code(3), columns.Lean(), columns.Json(list)):
        assert kind.compare_values("USD", "USD") is True and kind.compare_values(1, True) is False and kind.compare_values(Decimal(1), 1) is False
        assert kind.compare_values(hostile["== raises"], hostile["== raises"]) is False
        assert kind.compare_values(hostile["a str subclass whose == raises"], "A") is False


@pins("json", "whole", "text", "lean", "instant", "exact-types", "unstorable")
def test_the_column_types_refuse_these_values_past_their_bounds():
    deep = []
    # The bounds as the module's docstring states them: 32 deep, 100,000 values, 1,000,000 characters.
    for _ in range(32 - 1):
        deep = [deep]
    many = list(range(100_000 - 1))
    assert columns.Json(list).process_bind_param(deep, None) == deep and columns.Json(list).process_bind_param(many, None) == many
    refusals = {"JSON past 32 deep": (columns.Json(list), [deep]), "JSON of 100,001 values": (columns.Json(list), [*many, 0]),
                "JSON past 1,000,000 characters": (columns.Json(list), ["A" * 1_000_000]), "JSON null": (columns.Json(list), None),
                "a tuple for a list": (columns.Json(list), ("E1",)), "a key that is not text": (columns.Json(dict), {1: "a"}),
                "a surrogate in JSON": (columns.Json(list), ["\ud800"]), "an int past 64 bits in JSON": (columns.Json(list), [2**63]),
                "a 32-bit int past its range": (columns.Whole(), 2**31), "a 64-bit int past its range": (columns.BigWhole(), -2**63 - 1),
                "text past its length": (columns.Code(3), "USDX"), "empty text": (columns.Code(3), ""), "a lean of 10": (columns.Lean(), 10),
                "an instant with no timezone": (columns.Instant(), "2026-12-20T10:00:00"), "an instant that is not one": (columns.Instant(), "soon"),
                "a date for an instant": (columns.Instant(), date(2026, 12, 20)), "a str subclass": (columns.Code(3), _Text("USD")),
                "the last instant west of UTC": (columns.Instant(), datetime.max.replace(tzinfo=timezone(timedelta(hours=-14)))),
                "the first instant east of UTC": (columns.Instant(), datetime.min.replace(tzinfo=timezone(timedelta(hours=14)))),
                "an instant past 64 characters": (columns.Instant(), "2026-12-20T10:00:00." + "1" * 39 + "+00:00"),
                "a lean of -10": (columns.Lean(), Decimal(-10)), "a Decimal subclass": (columns.Lean(), _Decimal("0.5")),
                "an int subclass": (columns.Whole(), _Int(1)), "a datetime subclass": (columns.Instant(), _Moment(2026, 12, 20, tzinfo=timezone.utc)),
                "a NUL in JSON": (columns.Json(list), ["A\x00"]), "a NUL in a JSON key": (columns.Json(dict), {"A\x00": 1}),
                "a float in JSON": (columns.Json(list), [0.5]), "a tuple in JSON": (columns.Json(list), [("E1",)]),
                "text past 1,000,000 characters of JSON": (columns.Json(list), ["A" * (1_000_000 - 3)])}
    outcomes = {}
    for name, (kind, value) in refusals.items():
        try:
            kind.process_bind_param(value, None)
            outcomes[name] = "accepted"
        except columns.InvalidRow:
            outcomes[name] = "refused"
    assert outcomes == dict.fromkeys(refusals, "refused")
    # The characters the types refuse in text are those domain/frame.py storable refuses.
    from round_robin.domain import frame
    assert columns.UNSTORABLE.pattern == frame.UNSTORABLE.pattern and frame.storable("A") and not frame.storable("A\x00")


class _Text(str):
    pass


class _Decimal(Decimal):
    pass


class _Int(int):
    pass


class _Moment(datetime):
    pass


# --- the word lists -----------------------------------------------------------------------------------------------


#: For each CHECK constraint of WORD_LISTS, the name of the tuple of database/council_models.py, and of the migration's
#: copy, that its SQL is built from.
VALUES_OF = {"ck_frame_options_option_id": "OPTION_VALUES", "ck_positions_alternative": "ALTERNATIVE_VALUES", "ck_frame_criteria_criterion_id": "CRITERION_VALUES",
             "ck_seats_seat_id": "SEAT_VALUES", "ck_quotes_handle": "EVIDENCE_HANDLE_VALUES", "ck_frames_kind": "KIND_VALUES", "ck_frame_options_role": "ROLE_VALUES",
             "ck_frame_criteria_limit_kind": "LIMIT_VALUES", "ck_seats_vendor": "VENDOR_VALUES", "ck_seats_duty": "DUTY_VALUES",
             "ck_cells_verdict": "VERDICT_VALUES", "ck_cells_evidence": "EVIDENCE_VALUES", "ck_cells_party": "PARTY_VALUES", "ck_quotes_outcome": "OUTCOME_VALUES",
             "ck_decisions_status": "STATUS_VALUES", "ck_decisions_readiness": "READINESS_VALUES", "ck_decisions_rule_version": "RULE_VALUES",
             "ck_protocol_specs_protocol_version": "PROTOCOL_VALUES", "ck_steps_contract_version": "CONTRACT_VALUES"}


@pins("lean-and-words", "values-tuples", "own-copies", "copies-checked", "row-limits", "drop-order")
def test_each_word_list_check_holds_exactly_its_modules_words(tmp_path):
    """The CHECK constraints that keep a column in a list of words, from the ORM metadata and as the migrated SQLite
    database reports them: exactly those of WORD_LISTS, each holding its column's words, as many as the defining module's
    and the same, once each, and nothing else; and the tuples they are built from, in database/council_models.py and in
    the migration, hold the same words."""
    from round_robin.deliberation import spec
    from round_robin.domain import frame
    url = f"sqlite:///{tmp_path / 'words.sqlite'}"
    command.upgrade(alembic_config(url), "head")
    engine = factory(url, "existing").kw["bind"]
    reflected = {item["name"]: item["sqltext"] for table in COUNCIL_TABLES | {"steps"} for item in inspect(engine).get_check_constraints(table)}
    engine.dispose()
    orm = {name: item.sqltext.text for name, (_, item) in named_constraints().items() if isinstance(item, CheckConstraint)}
    problems = [] if len(WORD_LISTS) == 19 else [f"{len(WORD_LISTS)} word lists, not the 19 the docstrings name"]
    for source, checks in (("the ORM", orm), ("the migration", reflected)):
        lists = word_lists(checks)
        problems += [f"{source}: {name} is not a word list of WORD_LISTS" for name in set(lists) ^ set(WORD_LISTS)]
        for name, (column, words, nullable) in lists.items():
            if name in WORD_LISTS and ((column, sorted(words)) != (WORD_LISTS[name][0], sorted(WORD_LISTS[name][1])) or len(set(words)) != len(words)
                                       or checks[name] != ("limit_kind IS NULL OR " if nullable else "") + one_of(column, words)
                                       or nullable is not (name == "ck_frame_criteria_limit_kind")):
                problems.append(f"{source}: {name} holds {checks[name][:120]}")
    assert problems == []
    assert len(frame.LIMITS) == 3 and all(frame.OPTION_ID.fullmatch(option) for option in council_models.OPTION_VALUES)
    ours = {name: getattr(council_models, name) for name in dir(council_models) if name.endswith("_VALUES")}
    assert set(ours) == set(VALUES_OF.values()) and {VALUES_OF[name]: set(words) for name, (_, words) in WORD_LISTS.items()} == {
        name: set(values) for name, values in ours.items()} and all(len(values) == len(set(values)) for values in ours.values())
    copy = migration()
    assert {name: getattr(copy, name) for name in ours} == ours
    assert set(copy.TABLES) == {model.__tablename__ for model in TABLES}
    # The stored spec's columns hold what a spec may be: its id and its whole document; a decision's, its record.
    assert (ProtocolSpecRow.__table__.c.spec_id.type.length, ProtocolSpecRow.__table__.c.body.type.limit) == (spec.MAX_SPEC_ID, spec.MAX_DOCUMENT)
    assert (council_models.MAX_SPEC_DOCUMENT, CouncilDecision.__table__.c.record.type.limit) == (spec.MAX_DOCUMENT, council_models.MAX_RECORD)
    # The migration imports nothing of the product, so a change to it cannot change what the migration creates.
    imported = {(node.module if isinstance(node, ast.ImportFrom) else alias.name).split(".")[0]
                for node in ast.walk(ast.parse(MIGRATION.read_text())) if isinstance(node, (ast.Import, ast.ImportFrom)) for alias in node.names}
    assert imported == {"alembic", "sqlalchemy"}


@pins("creates")
def test_the_orm_and_the_migration_make_the_same_council_schema(tmp_path):
    migrated, created = f"sqlite:///{tmp_path / 'migrated.sqlite'}", f"sqlite:///{tmp_path / 'created.sqlite'}"
    command.upgrade(alembic_config(migrated), "head")
    factory(created, "metadata").kw["bind"].dispose()
    tables = COUNCIL_TABLES | {"steps"}
    assert schema(migrated, tables) == schema(created, tables)


#: How many combinations test_each_check_constraint_takes_exactly_the_rows_its_oracle_allows writes.
COMBINATIONS = sum(math.prod(len(DOMAINS[(table, name)]) for name in names) for table, names in groups())


@pins("database-refuses", "lean-and-words", "decision-rules", "position-option", "quote-row", "position-row")
@pytest.mark.parametrize("schema", ("metadata", "migrated"))
def test_each_check_constraint_takes_exactly_the_rows_its_oracle_allows(tmp_path, schema):
    """Each combination of the values schema_support.DOMAINS gives the columns of each group of CHECK constraints that share
    a column (``groups``), written to a run of FULL_FRAME and rolled back: refused exactly when an oracle of CHECKS says the
    row breaks a rule, and then for a rule it breaks; and each CHECK constraint but those of IMPLIED is the only one some
    combination breaks."""
    made = factory(f"sqlite:///{tmp_path / 'checks.sqlite'}", schema)
    try:
        problems, written = check_problems(made, seed_full(made))
    finally:
        made.kw["bind"].dispose()
    assert problems == [] and written == COMBINATIONS > 800


@pins("database-refuses", "lean-and-words", "decision-rules", "position-option", "quote-row", "position-row")
@pytest.mark.parametrize("schema", ("metadata", "migrated"))
def test_the_database_refuses_a_drawn_row_exactly_when_an_oracle_says_it_breaks_a_check_constraint(tmp_path, schema):
    """A Hypothesis property, derandomized: a row of one group's columns drawn by schema_support.column_values, which adds
    to DOMAINS, but for the columns of FOREIGN, any int a column's type takes, the ints near each number of the column's
    constraints, any lean of four places less than 10 in absolute value and text the column's type takes, is refused
    exactly when an oracle of CHECKS says it breaks a rule, and then for a rule it breaks."""
    made = factory(f"sqlite:///{tmp_path / 'drawn.sqlite'}", schema)
    try:
        run = seed_full(made)

        @settings(max_examples=400, derandomize=True, deadline=None, database=None, suppress_health_check=[HealthCheck.too_slow])
        @given(drawn_rows())
        def refused_exactly_when_a_rule_breaks(drawn):
            problem, _ = check_row(made, run, *drawn)
            assert problem is None, problem
        refused_exactly_when_a_rule_breaks()
    finally:
        made.kw["bind"].dispose()


@pins("lean-and-words", "decision-rules", "position-option", "quote-row", "check-names", "values-tuples", "own-copies", "copies-checked")
def test_each_check_constraints_sql_is_generated_from_its_rules_constants_in_the_orm_and_the_migration_on_both_dialects():
    """The SQL of each CHECK constraint in the ORM metadata, and as the ORM's DDL and the migration's DDL (from alembic's
    offline mode) write it for SQLite and for PostgreSQL, is the SQL schema_support.check_sql generates from the constants
    of the modules that define each rule; and the DDL holds no other CHECK constraint."""
    expected = check_sql()
    orm = {name: item.sqltext.text for name, (_, item) in named_constraints().items() if isinstance(item, CheckConstraint)}
    problems = [f"the ORM's {name}: {orm.get(name)!r}" for name in sorted(set(orm) | set(expected)) if orm.get(name) != expected.get(name)]
    tables = [table for table in Base.metadata.sorted_tables if table.name in COUNCIL_TABLES | {"steps"}]
    for dialect in (sqlite.dialect(), postgresql.dialect()):
        written = {"the ORM": "\n".join(str(CreateTable(table).compile(dialect=dialect)) for table in tables), "the migration": offline_upgrade(dialect.name)}
        for source, ddl in written.items():
            problems += [f"{source} on {dialect.name}: {name}" for name, sql in expected.items() if ddl.count(f"CONSTRAINT {name} CHECK ({sql})") != 1]
            if ddl.count("CHECK (") != len(expected):
                problems.append(f"{source} on {dialect.name}: {ddl.count('CHECK (')} CHECK constraints, not {len(expected)}")
    assert problems == [] and len(expected) == 41


@pins("one-of")
def test_a_condition_names_only_plain_words():
    assert one_of("verdict", ("pass", "fail")) == "verdict IN ('pass', 'fail')"
    assert one_of("v" * 64, ("A-1_b", "w" * 64)) == f"{'v' * 64} IN ('A-1_b', '{'w' * 64}')"
    for column, values in (("verdict; DROP", ("pass",)), ("verdict", ("pass'",)), ("verdict", ("",)), ("verdict", ()), ("verdict", ["pass"]),
                           ("v" * 65, ("pass",)), ("verdict", ("w" * 65,)), ("verdict", ("pass", 1)), (1, ("pass",))):
        with pytest.raises(columns.InvalidRow):
            one_of(column, values)


@pins("invalid-row", "purge-refuses", "check-assignments-refuses", "one-of", "record-spec", "stored-spec", "text-bounds")
def test_each_public_call_of_the_database_modules_takes_or_refuses_each_hostile_value_with_its_own_error(tmp_path):
    """The shared hostile table over each argument of record_spec, stored_spec, purge_council_rows, one_of,
    check_assignments and the column types' constructors, and over each column given to each model's constructor."""
    from round_robin.deliberation.spec import SpecError
    made = factory(f"sqlite:///{tmp_path / 'calls.sqlite'}", "migrated")
    calls = {"record_spec": (lambda session, value: record_spec(session, value), SpecError),
             "stored_spec": (lambda session, value: council_models.stored_spec(session, value), SpecError),
             "purge_council_rows": (lambda session, value: purge_council_rows(session, value), columns.InvalidRow),
             "one_of column": (lambda session, value: one_of(value, ("pass",)), columns.InvalidRow),
             "one_of values": (lambda session, value: one_of("verdict", value), columns.InvalidRow),
             "check_assignments": (lambda session, value: columns.check_assignments(value), columns.InvalidRow),
             "Code length": (lambda session, value: columns.Code(value), columns.InvalidRow), "Code minimum": (lambda session, value: columns.Code(3, value),
                                                                                                    columns.InvalidRow),
             "Words limit": (lambda session, value: columns.Words(value), columns.InvalidRow), "Words minimum": (lambda session, value: columns.Words(3, value),
                                                                                                      columns.InvalidRow),
             "Json kind": (lambda session, value: columns.Json(value), columns.InvalidRow)}
    problems = []
    with made() as session:
        for label, value in hostile_values().items():
            for name, (call, error) in calls.items():
                try:
                    with session.begin_nested():
                        call(session, value)
                except error:
                    pass
                except Exception as raised:  # noqa: BLE001 - reported to the test
                    problems.append(f"{name}(<{label}>) raised {type(raised).__name__}")
            for model, column in new_columns():
                try:
                    model(**{column.key: value})
                except columns.InvalidRow:
                    pass
                except Exception as raised:  # noqa: BLE001 - reported to the test
                    problems.append(f"{model.__name__}({column.key}=<{label}>) raised {type(raised).__name__}")
    made.kw["bind"].dispose()
    assert problems == []


# --- deletion, backup and restore -----------------------------------------------------------------------------------


def test_a_fresh_process_registers_the_council_tables_for_the_app_and_for_backups(tmp_path):
    """In a new interpreter, as a deployment starts: the app's SQLite schema holds the council tables, the operator
    tooling's metadata, which backups and restores list their tables from, holds them too, and ``alembic check`` on a
    database at the head revision finds no change, so migrations/env.py's metadata holds them."""
    script = textwrap.dedent(f"""
        import sys
        from sqlalchemy import inspect
        if sys.argv[1] == "app":
            from round_robin.app import create_app
            app = create_app("sqlite:///{tmp_path / 'fresh.sqlite'}", initialize=True)
            print(sorted(inspect(app.state.engine).get_table_names()))
        else:
            from round_robin.operations import recovery
            print(sorted(recovery.Base.metadata.tables))
    """)
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    for entry in ("app", "operations"):
        printed = subprocess.run([sys.executable, "-c", script, entry], env=environment, capture_output=True, text=True, timeout=120, check=True).stdout
        assert {model.__tablename__ for model in TABLES} <= set(ast.literal_eval(printed.strip().splitlines()[-1])), entry
    url = f"sqlite:///{tmp_path / 'checked.sqlite'}"
    command.upgrade(alembic_config(url), "head")
    subprocess.run([sys.executable, "-m", "alembic", "-c", str(ROOT / "alembic.ini"), "check"], cwd=ROOT, env={**environment, "ROUND_ROBIN_DATABASE_URL": url},
                   capture_output=True, text=True, timeout=120, check=True)


@pins("purge-order", "purge-tables")
def test_the_purge_order_deletes_each_table_before_any_table_it_references():
    order = [model.__table__ for model in COUNCIL_MODELS]
    for position, table in enumerate(order):
        assert not {key.column.table for key in table.foreign_keys} & set(order[:position]), table.name


@pins("purge", "purge-tables", "purge-order", "purge-refuses")
def test_purging_a_runs_council_rows_keeps_other_runs_and_the_stored_spec(tmp_path):
    made = factory(f"sqlite:///{tmp_path / 'purge.sqlite'}", "migrated")
    with made.begin() as session:
        seed(session, "run_council_a")
        seed(session, "run_council_b")
    with made.begin() as session:
        purge_council_rows(session, ["run_council_a"])
    assert counts(made) == SEEDED_COUNTS
    with made() as session:
        assert session.get(CouncilFrame, "run_council_b") is not None and session.get(CouncilFrame, "run_council_a") is None
    made.kw["bind"].dispose()


@pins("purge")
def test_deleting_a_meeting_and_reapplying_a_deletion_purge_their_council_rows(tmp_path):
    app = create_app(f"sqlite:///{tmp_path / 'app.sqlite'}", settings=replace(Settings(), artifact_directory=tmp_path / "artifacts"), initialize=True)
    made = app.state.session_factory
    with made.begin() as session:
        seed(session, "run_council_a", owner="owner_local")
        seed(session, "run_council_b", owner="owner_local")
    with TestClient(app) as client:
        response = client.request("DELETE", "/api/meetings/meeting_run_council_a", json={"command_id": str(uuid4())})
    assert response.status_code == 200, response.text
    assert counts(made) == SEEDED_COUNTS
    # The digest of the packet each seat was sent goes with the packet; the step's other council columns stay.
    assert steps(made) == {**seeded_steps("run_council_a", packet=False), **seeded_steps("run_council_b", packet=True)}
    with made.begin() as session:
        purge_record(session, "meeting_run_council_b", "owner_local", 2)
    assert counts(made) == {**dict.fromkeys((model.__tablename__ for model in COUNCIL_MODELS), 0), "protocol_specs": 1}
    assert steps(made) == {**seeded_steps("run_council_a", packet=False), **seeded_steps("run_council_b", packet=False)}
    app.state.engine.dispose()


def steps(made) -> dict[str, tuple]:
    with made() as session:
        return {step.id: (step.contract_version, step.packet_sha256, step.peer_order_seed) for step in session.scalars(select(Step))}


def seeded_steps(run_id: str, *, packet: bool) -> dict[str, tuple]:
    """The council columns of seed()'s steps of a run, with or without their packet digests."""
    return {schema_support.step_id(run_id, letter): ("rr_opening_v1", hashlib.sha256(letter.encode()).hexdigest() if packet else None, 7)
            for letter in schema_support.LETTERS}


def test_a_backup_holds_the_council_rows_and_a_restore_brings_them_back_exactly(tmp_path):
    made = factory(f"sqlite:///{tmp_path / 'source.sqlite'}", "migrated")
    with made.begin() as session:
        seed(session)
    manifest = tmp_path / "deletion-manifest.jsonl"
    backup(made.kw["bind"], tmp_path / "artifacts", tmp_path / "backup", manifest)
    packet = json.loads((tmp_path / "backup" / "snapshot.json").read_text())
    assert {model.__tablename__: len(packet["tables"][model.__tablename__]) for model in TABLES} == SEEDED_COUNTS
    target = f"sqlite:///{tmp_path / 'council_restore_test.sqlite'}"
    restore_verify(tmp_path / "backup", target, tmp_path / "restored-artifacts", manifest)
    restored = factory(target, "existing")
    assert {model.__tablename__: rows(restored, model) == rows(made, model) for model in TABLES} == dict.fromkeys(SEEDED_COUNTS, True)
    made.kw["bind"].dispose()
    restored.kw["bind"].dispose()


@pins("spec-rows", "record-spec", "spec-row")
def test_recording_a_spec_twice_keeps_one_row(tmp_path):
    made = factory(f"sqlite:///{tmp_path / 'spec.sqlite'}", "migrated")
    with made.begin() as session:
        first = (lambda row: (row.spec_id, row.spec_hash, row.body))(record_spec(session, SPEC))
    with made.begin() as session:
        row = record_spec(session, SPEC)
        assert (row.spec_id, row.spec_hash, row.body) == first == (SPEC.spec_id, SPEC.spec_hash, SPEC.document)
    assert counts(made)["protocol_specs"] == 1
    made.kw["bind"].dispose()


@pins("spec-rows", "record-spec")
def test_recording_a_spec_twice_in_one_session_warns_nothing_and_gives_the_same_row(tmp_path):
    made = factory(f"sqlite:///{tmp_path / 'twice.sqlite'}", "metadata")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with made.begin() as session:
            first = record_spec(session, SPEC)
            assert record_spec(session, SPEC) is first and session.scalar(select(func.count()).select_from(ProtocolSpecRow)) == 1
    made.kw["bind"].dispose()


@pins("record-race", "record-spec")
def test_a_spec_another_transaction_stores_between_the_read_and_the_insert_is_read_and_compared(tmp_path):
    """record_spec(council-quick-v1) in a session whose read finds no row, while another transaction then stores a row under
    its id: the stored row is given back when it holds the same document, and refused with SpecError when it holds
    another; one row is stored either way."""
    from round_robin.deliberation.spec import ProtocolSpec, SpecError, spec_document
    edited = ProtocolSpec(spec_document({**json.loads(SPEC.document), "active_seconds": 301}))
    outcomes = {}
    for label, stored in (("the same document", SPEC), ("another document", edited)):
        made, interleaved = factory(f"sqlite:///{tmp_path / f'race_{len(outcomes)}.sqlite'}", "metadata"), []
        with made() as session:
            read = session.get

            def read_then_store(*arguments, **keywords):
                found = read(*arguments, **keywords)
                if found is None and not interleaved:
                    with made.begin() as other:
                        other.add(ProtocolSpecRow(spec_id=stored.spec_id, spec_hash=stored.spec_hash, protocol_version=stored.protocol_version,
                                                  body=stored.document))
                    interleaved.append(True)
                return found
            session.get = read_then_store
            try:
                row = record_spec(session, SPEC)
                outcomes[label] = "given back" if (row.spec_hash, row.body) == (SPEC.spec_hash, SPEC.document) else "another row"
            except SpecError:
                outcomes[label] = "refused"
            session.commit()
        with made() as session:
            outcomes[label] = (outcomes[label], interleaved, session.scalars(select(ProtocolSpecRow.spec_hash)).all() == [stored.spec_hash])
        made.kw["bind"].dispose()
    assert outcomes == {"the same document": ("given back", [True], True), "another document": ("refused", [True], True)}
