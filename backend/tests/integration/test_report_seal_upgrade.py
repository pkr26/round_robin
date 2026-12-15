"""The seal migration upgrades a PostgreSQL database that holds reports saved before it (x-exports-read-adapters-3).

A disposable schema is migrated to the revision before seals (e7209a4f361c) and given every row of a golden database
(backend/tests/golden/reports) as it was saved before the change: no seal columns and no digests in its journal. Upgrading
to head seals every saved report version and committed contribution once, online, and today's reader then reads every
report exactly as pinned; an edit made afterwards is refused.
"""
import json
import os
from datetime import timezone
from uuid import uuid4

from alembic import command
import pytest
from sqlalchemy import DateTime, MetaData, create_engine, select, text
from sqlalchemy.orm import sessionmaker

from golden.reports.golden_support import DATABASES, EXPECTED, GOLDEN_KEY
from round_robin.database.safety import require_disposable_postgres
from round_robin.operations.recovery import alembic_config

BEFORE_SEALS = "e7209a4f361c"


def _saved_before_seals(row: dict, table) -> dict:
    values = {key: value for key, value in row.items() if key in table.columns}
    for key, value in list(values.items()):
        if isinstance(table.columns[key].type, DateTime) and isinstance(value, str):
            from datetime import datetime
            stamp = datetime.fromisoformat(value)
            values[key] = stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
    if table.name == "events" and isinstance(values.get("payload"), dict):
        values["payload"] = {key: item for key, item in values["payload"].items() if key not in {"content_sha256", "result_sha256"}}
    return values


@pytest.mark.parametrize("case", ["objections", "attested-live"])
def test_reports_saved_before_seals_upgrade_on_postgresql_and_read_as_pinned(case, monkeypatch):
    configured = os.environ.get("ROUND_ROBIN_TEST_DATABASE_URL")
    if not configured or os.environ.get("ROUND_ROBIN_TEST_ALLOW_LOOPBACK") != "1":
        pytest.skip("The seal upgrade requires the explicit disposable PostgreSQL profile")
    import round_robin.database.claim_models  # noqa: F401
    import round_robin.database.visual_models  # noqa: F401
    from round_robin.database.models import Base, ReportVersion
    from round_robin.reports.read_adapters import UnreadableReport, read_runtime_report
    monkeypatch.setenv("ROUND_ROBIN_COMMAND_HASH_KEY", GOLDEN_KEY)
    url = require_disposable_postgres(configured)
    admin = create_engine(url, hide_parameters=True)
    schema = "rr_seal_upgrade_" + uuid4().hex
    engine = None
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    try:
        scoped = url.update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(hide_password=False)
        config = alembic_config(scoped)
        command.upgrade(config, BEFORE_SEALS)
        engine = create_engine(scoped, hide_parameters=True)
        saved = MetaData()
        saved.reflect(engine)
        assert "content_seal" not in saved.tables["report_versions"].columns
        fixture = json.loads((DATABASES / f"{case}.json").read_text(encoding="utf-8"))
        with engine.begin() as connection:
            for table in Base.metadata.sorted_tables:
                rows = fixture["tables"].get(table.name, [])
                if rows:
                    connection.execute(saved.tables[table.name].insert(), [_saved_before_seals(row, saved.tables[table.name]) for row in rows])
        command.upgrade(config, "head")
        factory = sessionmaker(engine, expire_on_commit=False)
        for run in fixture["runs"]:
            with factory() as session:
                rows = list(session.scalars(select(ReportVersion).where(ReportVersion.run_id == run["run_id"]).order_by(ReportVersion.version)))
                assert rows and all(row.content_seal for row in rows)
                for row in rows:
                    pinned = json.loads((EXPECTED / case / run["run_id"] / f"report-v{row.version}.json").read_bytes())
                    assert read_runtime_report(session, row) == pinned, (case, row.version)
        with factory.begin() as session:
            row = session.scalar(select(ReportVersion).where(ReportVersion.run_id == fixture["runs"][0]["run_id"]).limit(1))
            row.content = {**row.content, "next_action": "TAMPERED after the upgrade"}
        with factory() as session, pytest.raises(UnreadableReport, match="report_integrity_failed"):
            read_runtime_report(session, session.scalar(select(ReportVersion).where(ReportVersion.run_id == fixture["runs"][0]["run_id"]).limit(1)))
    finally:
        if engine is not None:
            engine.dispose()
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()
