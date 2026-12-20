"""The Council's tables on PostgreSQL 17 (migration b2bdcb365cfd; IMPROVEMENT_PLAN 3.3), in disposable schemas and
databases of the explicit loopback test profile:

- the migration's upgrade, check, one-step downgrade and upgrade again are clean; after the downgrade an inspector
  reports the same tables as at the revision before (schema_support.schema); and the upgrade and the downgrade keep
  schema_support.SAVED_ROWS as they were saved;
- each write of schema_support.CONSTRAINTS, a lean of 1.2 and a cell for an option outside its run's frame among them,
  raises an IntegrityError whose constraint name is the one the write is under, and each row of schema_support.ACCEPTED
  is stored;
- each combination of the values schema_support.DOMAINS gives the columns of each group of CHECK constraints, and each
  row a Hypothesis property draws beyond them, is refused exactly when an oracle of schema_support.CHECKS says it breaks a
  rule, and then for a rule it breaks, by the constraint name PostgreSQL reports;
- the ORM metadata and the migration make the same council tables;
- each new column stores each value of the shared hostile table exactly or refuses it with its own error;
- a backup and a restore bring the council rows back exactly, and two transactions that record one spec at once store it
  once;
- the instants of protocol_specs and decisions read back in a session of another timezone than UTC, through the ORM and
  through Core, are the instants a UTC session reads, with the UTC timezone.
"""

from __future__ import annotations

import os
import threading
from uuid import uuid4

from datetime import timezone

from alembic import command
from hypothesis import HealthCheck, given, settings
import pytest
from sqlalchemy import create_engine, func, select, text

from backend.tests.council.documented import pins
from backend.tests.council.schema_support import (ACCEPTED, BEFORE, CONSTRAINTS, COUNCIL_COLUMNS, COUNCIL_TABLES, SAVED_ROWS, SAVED_TABLES, SEEDED_COUNTS, SPEC,
                                                  TABLES, accepted_problems, check_problems, check_row, counts, drawn_rows, factory, hostile_problems, new_columns,
                                                  outcome, plain_types_keep, rows, schema, seed, seed_full)
from backend.tests.council.simulator_support import hostile_values
from round_robin.database.council_models import CouncilDecision, ProtocolSpecRow, record_spec
from round_robin.database.models import Base
from round_robin.database.safety import require_disposable_postgres
from round_robin.operations.recovery import alembic_config, backup, restore_verify


def _profile():
    configured = os.environ.get("ROUND_ROBIN_TEST_DATABASE_URL")
    if not configured or os.environ.get("ROUND_ROBIN_TEST_ALLOW_LOOPBACK") != "1":
        pytest.skip("The council tables on PostgreSQL require the explicit disposable PostgreSQL profile")
    return require_disposable_postgres(configured)


@pytest.fixture
def scopes():
    """A maker of URLs whose search path is each a new schema; each is dropped afterwards."""
    url = _profile()
    admin = create_engine(url, hide_parameters=True)
    made = []

    def scope() -> str:
        name = "rr_council_" + uuid4().hex
        with admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{name}"'))
        made.append(name)
        return url.update_query_dict({"options": f"-csearch_path={name}"}).render_as_string(hide_password=False)
    try:
        yield scope
    finally:
        with admin.begin() as connection:
            for name in made:
                connection.execute(text(f'DROP SCHEMA "{name}" CASCADE'))
        admin.dispose()


@pytest.fixture
def scoped(scopes):
    """A URL whose search path is a new schema, dropped afterwards."""
    return scopes()


@pins("creates", "downgrade", "drop-order")
def test_upgrade_check_downgrade_one_and_upgrade_again_are_clean_on_postgresql(scoped):
    config = alembic_config(scoped)
    command.upgrade(config, BEFORE)
    before = schema(scoped)
    command.upgrade(config, "head")
    command.check(config)
    upgraded = schema(scoped)
    assert COUNCIL_TABLES <= set(upgraded) and not COUNCIL_TABLES & set(before)
    command.downgrade(config, "-1")
    assert schema(scoped) == before
    command.upgrade(config, "head")
    command.check(config)
    assert schema(scoped) == upgraded


@pins("no-row-changed")
def test_the_upgrade_and_the_downgrade_keep_every_saved_row_on_postgresql(scoped):
    config = alembic_config(scoped)
    command.upgrade(config, BEFORE)
    engine = create_engine(scoped, hide_parameters=True)

    def saved_rows() -> dict[str, list[tuple]]:
        with engine.connect() as connection:
            return {table: [tuple(row) for row in connection.execute(text(f"SELECT * FROM {table} ORDER BY 1"))] for table in SAVED_TABLES}
    try:
        with engine.begin() as connection:
            for statement in SAVED_ROWS:
                connection.execute(text(statement))
        saved = saved_rows()
        command.upgrade(config, "head")
        with engine.connect() as connection:
            step = connection.execute(text("SELECT * FROM steps")).mappings().one()
        assert [step[name] for name in sorted(COUNCIL_COLUMNS)] == [None, None, None]
        assert tuple(step[name] for name in step.keys() if name not in COUNCIL_COLUMNS) == saved["steps"][0]
        assert {table: found for table, found in saved_rows().items() if table != "steps"} == {table: found for table, found in saved.items() if table != "steps"}
        command.downgrade(config, "-1")
        assert saved_rows() == saved
    finally:
        engine.dispose()


@pins("database-refuses", "outside-frame", "own-step", "lean-and-words", "decision-rules")
def test_postgresql_refuses_each_write_with_an_integrity_error_that_names_its_constraint(scoped):
    made = factory(scoped, "migrated")
    with made.begin() as session:
        run = seed(session)
    assert outcome(made, run, CONSTRAINTS["ck_positions_p"]["a lean of 1.2"])[0] == "refused"
    assert {outcome(made, run, change)[0] for change in CONSTRAINTS["fk_cells_option"].values()} == {"refused"}
    found = {}
    for name, writes in CONSTRAINTS.items():
        for label, change in writes.items():
            result, error = outcome(made, run, change)
            reported = getattr(getattr(getattr(error, "orig", None), "diag", None), "constraint_name", None)
            if (result, reported) != ("refused", name):
                found[f"{name}: {label}"] = (result, reported)
    assert found == {}
    assert counts(made) == SEEDED_COUNTS
    made.kw["bind"].dispose()


@pins("database-refuses", "lean-and-words", "decision-rules", "position-option", "quote-row", "position-row")
def test_postgresql_takes_exactly_the_rows_each_check_constraints_oracle_allows(scoped):
    """test_council_schema.py's test_each_check_constraint_takes_exactly_the_rows_its_oracle_allows on PostgreSQL 17, each
    refusal named by the constraint PostgreSQL reports."""
    made = factory(scoped, "migrated")
    try:
        problems, written = check_problems(made, seed_full(made))
    finally:
        made.kw["bind"].dispose()
    assert problems == [] and written > 800


@pins("database-refuses", "lean-and-words", "decision-rules", "position-option", "quote-row", "position-row")
def test_postgresql_refuses_a_drawn_row_exactly_when_an_oracle_says_it_breaks_a_check_constraint(scoped):
    """test_council_schema.py's Hypothesis property of drawn rows on PostgreSQL 17."""
    made = factory(scoped, "migrated")
    try:
        run = seed_full(made)

        @settings(max_examples=300, derandomize=True, deadline=None, database=None, suppress_health_check=[HealthCheck.too_slow])
        @given(drawn_rows())
        def refused_exactly_when_a_rule_breaks(drawn):
            problem, _ = check_row(made, run, *drawn)
            assert problem is None, problem
        refused_exactly_when_a_rule_breaks()
    finally:
        made.kw["bind"].dispose()


@pins("lean-and-words")
def test_postgresql_stores_each_row_a_check_constraint_allows_at_its_edges(scoped):
    made = factory(scoped, "migrated")
    with made.begin() as session:
        run = seed(session)
    assert len(ACCEPTED) == 41 and accepted_problems(made, run) == []
    assert counts(made) == SEEDED_COUNTS
    made.kw["bind"].dispose()


@pins("creates")
def test_the_orm_and_the_migration_make_the_same_council_schema_on_postgresql(scopes):
    import round_robin.database.claim_models, round_robin.database.visual_models  # noqa: E401, F401 - every table, as the app has them
    migrated, created = scopes(), scopes()
    command.upgrade(alembic_config(migrated), "head")
    engine = create_engine(created, hide_parameters=True)
    try:
        Base.metadata.create_all(engine)
    finally:
        engine.dispose()
    tables = COUNCIL_TABLES | {"steps"}
    assert schema(migrated, tables) == schema(created, tables)


@pins("types-first", "bind-check", "type-fails-closed")
def test_each_new_column_stores_each_hostile_value_exactly_or_refuses_it_with_its_own_error_on_postgresql(scoped):
    made = factory(scoped, "migrated")
    with made.begin() as session:
        seed(session)
    problems, tally = hostile_problems(made)
    # Every value assigned to every new column was stored exactly or refused, and both happened.
    assert problems == [] and tally["raised"] == 0 and tally["stored"] + tally["refused"] == len(new_columns()) * len(hostile_values()), tally
    assert tally["stored"] >= 50 and tally["refused"] >= 5000, tally
    made.kw["bind"].dispose()


@pins("plain-types")
def test_without_the_column_types_postgresql_rounds_a_float_or_raises_another_exception(scoped):
    engine = create_engine(scoped, hide_parameters=True)
    try:
        found = plain_types_keep(engine)
    finally:
        engine.dispose()
    assert (found["a float seed"], found["a lone surrogate"]) == (2, "UnicodeEncodeError")


def test_a_postgresql_backup_and_restore_bring_the_council_rows_back_exactly(tmp_path):
    url = _profile()
    identifier = uuid4().hex[:20]
    names = [f"rr_council_{identifier}_test", f"rr_council_{identifier}_restore_test"]
    administrator = create_engine(url, isolation_level="AUTOCOMMIT", hide_parameters=True)
    created, engines = [], []
    try:
        with administrator.connect() as connection:
            for name in names:
                connection.execute(text(f'CREATE DATABASE "{name}"'))
                created.append(name)
        source_url, target_url = (url.set(database=name).render_as_string(hide_password=False) for name in names)
        made = factory(source_url, "migrated")
        engines.append(made.kw["bind"])
        with made.begin() as session:
            seed(session)
        manifest = tmp_path / "deletion-manifest.jsonl"
        backup(made.kw["bind"], tmp_path / "artifacts", tmp_path / "backup", manifest)
        restore_verify(tmp_path / "backup", target_url, tmp_path / "restored-artifacts", manifest)
        restored = factory(target_url, "existing")
        engines.append(restored.kw["bind"])
        assert {model.__tablename__: rows(restored, model) == rows(made, model) for model in TABLES} == dict.fromkeys(
            (model.__tablename__ for model in TABLES), True)
    finally:
        for engine in engines:
            engine.dispose()
        with administrator.connect() as connection:
            for name in created:
                connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        administrator.dispose()


@pins("record-race")
def test_two_transactions_that_record_one_spec_at_once_store_it_once(scoped):
    made = factory(scoped, "migrated")
    inserted, release, outcome = threading.Event(), threading.Event(), {}

    def first():
        with made.begin() as session:
            record_spec(session, SPEC)
            inserted.set()
            release.wait(30)

    worker = threading.Thread(target=first)
    worker.start()
    assert inserted.wait(30)

    def second():
        with made.begin() as session:
            outcome["row"] = record_spec(session, SPEC).spec_hash

    waiting = threading.Thread(target=second)
    waiting.start()
    waiting.join(1)
    # The second insert waits on the first transaction's row; once that commits, the second reads the stored row.
    assert waiting.is_alive()
    release.set()
    worker.join(30)
    waiting.join(30)
    assert outcome == {"row": SPEC.spec_hash}
    with made() as session:
        assert session.scalar(select(func.count()).select_from(ProtocolSpecRow)) == 1
    made.kw["bind"].dispose()


@pins("instant")
def test_an_instant_reads_back_with_the_utc_timezone_in_a_session_of_another_timezone_on_postgresql(scoped):
    made = factory(scoped, "migrated")
    try:
        with made.begin() as session:
            run = seed(session)
        with made() as session:
            session.execute(text("SET TIME ZONE 'UTC'"))
            expected = {"spec": session.scalar(select(ProtocolSpecRow.created_at)), "decision": session.scalar(select(CouncilDecision.created_at))}
        found = {}
        with made() as session:
            # 5 h 45 min east of UTC: psycopg gives a value read here in this zone, and in a UTC session with the UTC timezone itself.
            session.execute(text("SET TIME ZONE 'Asia/Kathmandu'"))
            found["spec, ORM"] = session.get(ProtocolSpecRow, SPEC.spec_id).created_at
            found["decision, ORM"] = session.get(CouncilDecision, (run.run_id, 1)).created_at
            found["spec, Core"] = session.scalar(select(ProtocolSpecRow.created_at))
            found["decision, Core"] = session.scalar(select(CouncilDecision.created_at))
    finally:
        # The engine goes, and the session's timezone with its connections.
        made.kw["bind"].dispose()
    assert {label: (value.tzinfo is timezone.utc, value == expected[label.split(",")[0]]) for label, value in found.items()} == dict.fromkeys(found, (True, True))
    assert all(value.tzinfo is timezone.utc for value in expected.values())
