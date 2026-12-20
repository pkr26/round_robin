"""Migration b2bdcb365cfd on SQLite (IMPROVEMENT_PLAN 3.3): ``alembic upgrade head``, ``alembic check``, ``alembic
downgrade -1`` and the upgrade again are clean; after the downgrade, an inspector reports the same tables as at the
revision before (schema_support.schema: columns, primary keys, unique constraints, foreign keys, indexes and CHECK
constraints); and the upgrade and the downgrade keep schema_support.SAVED_ROWS as they were saved.
backend/tests/integration/test_council_tables_postgres.py runs the upgrade, check, downgrade and upgrade again and the
saved rows on PostgreSQL 17, and backend/tests/integration/test_deep_migrations.py upgrades and downgrades every
revision there.
"""

from __future__ import annotations

from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text

from backend.tests.council.documented import pins
from backend.tests.council.schema_support import BEFORE, COUNCIL_COLUMNS, COUNCIL_TABLES, REVISION, SAVED_ROWS, SAVED_TABLES, migration, schema
from round_robin.database.models import Base
from round_robin.operations.recovery import alembic_config, schema_head


@pins("revision")
def test_the_council_revision_is_the_head_and_follows_the_seal_revision():
    script = ScriptDirectory.from_config(alembic_config())
    assert schema_head() == REVISION and script.get_revision(REVISION).down_revision == BEFORE


@pins("creates", "downgrade", "drop-order")
def test_upgrade_check_downgrade_one_and_upgrade_again_are_clean_on_sqlite(tmp_path):
    before_url, url = f"sqlite:///{tmp_path / 'before.sqlite'}", f"sqlite:///{tmp_path / 'council.sqlite'}"
    command.upgrade(alembic_config(before_url), BEFORE)
    config = alembic_config(url)
    command.upgrade(config, "head")
    command.check(config)
    upgraded = schema(url)
    assert COUNCIL_TABLES <= set(upgraded) and COUNCIL_COLUMNS <= {item[0] for item in upgraded["steps"]["columns"]}
    assert ("uq_step_contribution", ("id", "run_id", "role_slot_id", "round"), True) in upgraded["steps"]["indexes"]
    command.downgrade(config, "-1")
    assert schema(url) == schema(before_url)
    command.upgrade(config, "head")
    command.check(config)
    assert schema(url) == upgraded
    # The downgrade drops each table before any table whose rows it references.
    order = [Base.metadata.tables[name] for name in migration().TABLES]
    assert [table.name for position, table in enumerate(order) if {key.column.table for key in table.foreign_keys} & set(order[:position])] == []


@pins("no-row-changed")
def test_the_upgrade_and_the_downgrade_keep_every_saved_row(tmp_path):
    url = f"sqlite:///{tmp_path / 'rows.sqlite'}"
    config = alembic_config(url)
    command.upgrade(config, BEFORE)
    engine = create_engine(url)
    with engine.begin() as connection:
        for statement in SAVED_ROWS:
            connection.execute(text(statement))
    saved = rows(engine)
    command.upgrade(config, "head")
    with engine.connect() as connection:
        step = connection.execute(text("SELECT * FROM steps")).mappings().one()
        assert [step[name] for name in ("contract_version", "packet_sha256", "peer_order_seed")] == [None, None, None]
        assert tuple(step[name] for name in step.keys() if name not in COUNCIL_COLUMNS) == saved["steps"][0]
    assert {table: found for table, found in rows(engine).items() if table != "steps"} == {table: found for table, found in saved.items() if table != "steps"}
    command.downgrade(config, "-1")
    assert rows(engine) == saved
    engine.dispose()


def rows(engine) -> dict[str, list[tuple]]:
    with engine.connect() as connection:
        return {table: [tuple(row) for row in connection.execute(text(f"SELECT * FROM {table} ORDER BY 1"))] for table in SAVED_TABLES}
