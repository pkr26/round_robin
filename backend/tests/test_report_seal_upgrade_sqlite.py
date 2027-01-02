"""The seal upgrade runs again after any failure and never stops on a row it cannot decode (x-exports-read-adapters-3-followups).

Migration 6682d49e23b1 decoded every saved row it read through SQLAlchemy's JSON type, so one undecodable row, such as
the truncated JSON that backend/tests/test_report_decode_mutation_regressions.py stores, stopped its backfill. On SQLite
the columns that the failed attempt had added stayed while ``alembic_version`` did not move, so every retry then failed
with "duplicate column" and the schema was wedged. Now the upgrade adds only the columns that are missing, and the
backfill leaves a record unsealed when it cannot decode the record's own JSON, an event of its run that could name the
record or, for a report, a passage it cites, so that record stays unreadable; it seals the other records as before
(docs/adr/0012). The backfill cases then read the run through the API and check the answers that
docs/FAILURE_HANDLING.md gives for what was left unsealed, other than the server errors it names. The recovery from an
upgrade run under the wrong key that ADR 0012 and docs/OPERATIONS.md describe is checked here too.
"""

from __future__ import annotations

import importlib.util
import json
import logging
from pathlib import Path
from uuid import uuid4

from alembic import command
import pytest
from sqlalchemy import MetaData, create_engine, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from golden.reports.golden_support import DATABASES, EXPECTED, GOLDEN_KEY, client, saved_before_seals
from round_robin.database.models import Event, ReportVersion, Step
from round_robin.operations.recovery import alembic_config, schema_head
from round_robin.reports import integrity
from round_robin.reports.read_adapters import UnreadableReport, read_runtime_report

from backend.tests.test_orchestration import drain, seed
from backend.tests.test_orchestration import factory as factory  # noqa: PLC0414
from backend.tests.test_report_integrity import _unseal, api, report_row

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "backend" / "migrations" / "versions" / "6682d49e23b1_seal_saved_reports_and_contributions.py"
BEFORE_SEALS = "e7209a4f361c"
SENTINEL = "PRIVATE_REPORT_SENTINEL"
TRUNCATED = '{"private":"PRIVATE_REPORT_SENTINEL",'


def _migration():
    spec = importlib.util.spec_from_file_location("seal_saved_reports_migration", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _saved_before_seals(path: Path, case: str):
    """A SQLite database at the revision before seals holding a golden database's rows as the code then saved them."""
    url = f"sqlite:///{path}"
    command.upgrade(alembic_config(url), BEFORE_SEALS)
    engine = create_engine(url, connect_args={"check_same_thread": False})
    saved = MetaData()
    saved.reflect(engine)
    assert "content_seal" not in saved.tables["report_versions"].columns
    fixture = json.loads((DATABASES / f"{case}.json").read_text(encoding="utf-8"))
    with engine.begin() as connection:
        for table in saved.sorted_tables:
            rows = fixture["tables"].get(table.name, [])
            if rows:
                connection.execute(table.insert(), [saved_before_seals(row, table) for row in rows])
    return url, engine, fixture


def _pinned(case: str, run_id: str, version: int) -> dict:
    return json.loads((EXPECTED / case / run_id / f"report-v{version}.json").read_bytes())


def _revision(engine) -> str:
    with engine.connect() as connection:
        return connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()


def test_an_undecodable_row_never_stops_the_sqlite_upgrade_and_a_failed_upgrade_runs_again(tmp_path, monkeypatch):
    """The acceptance case: an undecodable report row is left unsealed and refused on read, every other row is sealed,
    the intact run's reports read as pinned, and an upgrade that failed after adding its columns runs again to the end."""
    monkeypatch.setenv("ROUND_ROBIN_COMMAND_HASH_KEY", GOLDEN_KEY)
    url, engine, fixture = _saved_before_seals(tmp_path / "upgrade.sqlite", "status-quo-follow-up")
    intact, damaged = (run["run_id"] for run in fixture["runs"])  # the meeting's first run, and its follow-up run
    with engine.begin() as connection:
        connection.execute(text("UPDATE report_versions SET content = :raw WHERE run_id = :run"), {"raw": TRUNCATED, "run": damaged})
        # A failure after the columns are added: here the database refuses the backfill's first report write.
        connection.execute(text("CREATE TRIGGER injected_failure BEFORE UPDATE ON report_versions BEGIN SELECT RAISE(ABORT, 'injected failure'); END"))
    with pytest.raises(IntegrityError, match="injected failure"):
        command.upgrade(alembic_config(url), "head")
    with engine.connect() as connection:
        # The state that used to wedge the schema: SQLite kept the columns, but the revision did not move.
        assert {"content_sha256", "content_seal"} <= {row[1] for row in connection.execute(text("PRAGMA table_info(report_versions)"))}
        assert {"result_sha256", "result_seal"} <= {row[1] for row in connection.execute(text("PRAGMA table_info(steps)"))}
        assert connection.execute(text("SELECT COUNT(*) FROM steps WHERE result_seal IS NOT NULL")).scalar_one() == 0
    assert _revision(engine) == BEFORE_SEALS
    with engine.begin() as connection:
        connection.execute(text("DROP TRIGGER injected_failure"))
    command.upgrade(alembic_config(url), "head")
    assert _revision(engine) == schema_head()
    factory = sessionmaker(engine, expire_on_commit=False)
    with engine.connect() as connection:
        # The undecodable row is left exactly as it was, unsealed; every other row is sealed.
        assert connection.execute(text("SELECT content, content_sha256, content_seal FROM report_versions WHERE run_id = :run"),
                                  {"run": damaged}).one() == (TRUNCATED, None, None)
        assert connection.execute(text("SELECT COUNT(*) FROM report_versions WHERE content_seal IS NULL")).scalar_one() == 1
        assert connection.execute(text("SELECT COUNT(*) FROM steps WHERE result_json IS NOT NULL AND result_seal IS NULL")).scalar_one() == 0
    with factory() as session:
        rows = list(session.scalars(select(ReportVersion).where(ReportVersion.run_id == intact)))
        assert rows and all(read_runtime_report(session, row) == _pinned("status-quo-follow-up", intact, row.version) for row in rows)
    with client(factory, tmp_path, fixture["runs"][0]["owner_id"]) as reader:
        refused = reader.get(f"/api/runs/{damaged}/report")
        assert refused.status_code == 503 and refused.json()["error"]["code"] == "saved_result_unavailable", refused.text
        assert SENTINEL not in refused.text
        view = reader.get(f"/api/runs/{damaged}")
        assert view.status_code == 200 and view.json()["readiness"] is None, view.text
        assert reader.get(f"/api/runs/{intact}/report").json() == _pinned("status-quo-follow-up", intact, 1)
    # Running it again changes nothing: the revision is current, and the backfill still leaves the undecodable row alone.
    command.upgrade(alembic_config(url), "head")
    with engine.begin() as connection:
        assert _migration().backfill(connection) == {"report_versions": 0, "steps": 0}
    with engine.connect() as connection:
        assert connection.execute(text("SELECT content_seal FROM report_versions WHERE run_id = :run"), {"run": damaged}).scalar_one() is None
    engine.dispose()


def test_an_upgrade_run_under_another_key_is_redone_by_a_downgrade_and_an_upgrade_under_the_deployments_key(tmp_path, monkeypatch):
    """ADR 0012's recovery when the migration ran with a key the services do not use: with the services stopped,
    `alembic downgrade e7209a4f361c`, then `alembic upgrade head` with the deployment's key."""
    url, engine, fixture = _saved_before_seals(tmp_path / "keys.sqlite", "objections")
    run_id = fixture["runs"][0]["run_id"]
    monkeypatch.setenv("ROUND_ROBIN_COMMAND_HASH_KEY", "a-key-that-the-services-never-use-0123456789")
    command.upgrade(alembic_config(url), "head")
    monkeypatch.setenv("ROUND_ROBIN_COMMAND_HASH_KEY", GOLDEN_KEY)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory() as session:
        row = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id))
        with pytest.raises(integrity.IntegrityFailure, match="seal_key_changed"):
            integrity.verify_report_version(session, row)
        with pytest.raises(UnreadableReport, match="report_integrity_failed"):
            read_runtime_report(session, row)
    command.downgrade(alembic_config(url), BEFORE_SEALS)
    assert _revision(engine) == BEFORE_SEALS
    command.upgrade(alembic_config(url), "head")
    with factory() as session:
        row = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id))
        assert read_runtime_report(session, row) == _pinned("objections", run_id, row.version)
    engine.dispose()


#: A value stored as SQLite TEXT that is not valid UTF-8, with the sentinel in its bytes: SQLite cannot return it at all.
TEXT_NOT_UTF8 = "CAST(X'" + (b'{"private":"' + SENTINEL.encode() + b'\xff"}').hex() + "' AS TEXT)"
EVENT_TYPES = {"publication_event": "report.published", "commit_event": "content.committed", "unrelated_event": "stage.settled"}


def _damaged(session, run_id: str, kind: str) -> tuple[str, str, str]:
    """The table, JSON column and row that a kind of damage writes."""
    report = report_row(session, run_id)
    if kind.startswith("report"):
        return "report_versions", "content", report.id
    if kind == "contribution":
        return "steps", "result_json", session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "synthesis"))
    if kind == "cited_passage":
        return "evidence", "content", report.content["evidence_ids"][0]
    events = select(Event.id).where(Event.run_id == run_id, Event.event_type == EVENT_TYPES[kind]).order_by(Event.sequence)
    return "events", "payload", session.scalars(events).first()


def _damage(session, run_id: str, damage: str) -> None:
    """Store one value that no reader can decode, as a direct SQL write or a faulty restore could."""
    table, column, row_id = _damaged(session, run_id, damage.removesuffix("_text_not_utf8"))
    if damage.endswith("_text_not_utf8"):
        session.execute(text(f"UPDATE {table} SET {column} = {TEXT_NOT_UTF8} WHERE id = :id"), {"id": row_id})
        assert session.execute(text(f"SELECT typeof({column}) FROM {table} WHERE id = :id"), {"id": row_id}).scalar_one() == "text"
        return
    # Each value holds the sentinel. report_not_utf8 is bytes, which SQLite stores as a BLOB.
    raw = {"report_nested": '{"private":"' + SENTINEL + '","nested":' + "[" * 10000 + "0" + "]" * 10000 + "}",
           "report_not_utf8": b'{"private":"' + SENTINEL.encode() + b'\xff"}'}.get(damage, TRUNCATED)
    session.execute(text(f"UPDATE {table} SET {column} = :raw WHERE id = :id"), {"raw": raw, "id": row_id})


#: Each damage and the records it leaves unsealed: report versions, and contributions (one, or all of the run's). A
#: damage ending in _text_not_utf8 stores its value as SQLite TEXT that is not valid UTF-8.
DAMAGES = {
    "report_truncated": (1, 0),
    "report_nested": (1, 0),
    "report_not_utf8": (1, 0),
    "report_text_not_utf8": (1, 0),
    "contribution": (0, 1),
    "contribution_text_not_utf8": (0, 1),
    "publication_event": (1, 0),
    "publication_event_text_not_utf8": (1, 0),
    "commit_event": (0, "all"),
    "commit_event_text_not_utf8": (0, "all"),
    "cited_passage": (1, 0),
    "cited_passage_text_not_utf8": (1, 0),
    "unrelated_event": (0, 0),
    "unrelated_event_text_not_utf8": (0, 0),
}

#: For each kind of damage above, the reads checked here that load the damaged value, before the seal check, inside it or
#: without one (backend/src/round_robin/api). SQLite cannot return a value stored as TEXT that is not valid UTF-8, so
#: each of them answers 503 database_unavailable for one, as docs/FAILURE_HANDLING.md states. That pins today's answer:
#: a change that answers otherwise changes that paragraph and this table together.
LOADED_BY = {
    "report": {"run", "snapshot", "report", "version", "export", "calculation"},
    "contribution": {"run", "snapshot", "messages", "report", "version", "export", "calculation"},
    "cited_passage": {"sources", "assessments"},
    "publication_event": {"snapshot", "events", "measurements"},
    "commit_event": {"run", "snapshot", "events", "messages", "measurements", "report", "version", "export", "calculation"},
    "unrelated_event": {"snapshot", "events", "measurements"},
}
READS = {"run": "", "snapshot": "/snapshot", "events": "/events", "messages": "/messages", "report": "/report", "sources": "/sources",
         "measurements": "/measurements", "assessments": "/assessments"}


def _answer(response) -> tuple[int, str | None]:
    """A response's status and error code. A server error's body is plain text, so it has no code."""
    try:
        body = response.json()
    except ValueError:
        return response.status_code, None
    error = body.get("error") if isinstance(body, dict) else None
    return response.status_code, error.get("code") if isinstance(error, dict) else None


def _read(factory, tmp_path, run_id: str, report: dict) -> dict:
    """What the run's reads, its report version, a calculation of that report and its JSON export answer, by name."""
    with api(factory, tmp_path) as reader:
        answers = {name: reader.get(f"/api/runs/{run_id}{path}") for name, path in READS.items()}
        answers["version"] = reader.get(f"/api/runs/{run_id}/reports/{report['version']}")
        answers["calculation"] = reader.get(f"/api/runs/{run_id}/calculations/{report['calculation']}")
        answers["export"] = reader.post(f"/api/runs/{run_id}/exports", json={"command_id": str(uuid4()), "report_id": report["id"], "format": "json"})
    return answers


@pytest.mark.parametrize("damage", sorted(DAMAGES))
def test_the_backfill_leaves_unsealed_only_what_it_cannot_decode(factory, tmp_path, caplog, damage):
    """The backfill leaves unsealed the records that each damage makes it unable to seal with certainty, and logs how
    many. Then none of the reads checked here serves the damaged value, which holds the sentinel, and the answers that
    docs/FAILURE_HANDLING.md gives for these reads hold, apart from its 500s, which this test does not pin."""
    run_id = seed(factory)
    drain(factory)
    with factory() as session:
        row = report_row(session, run_id)
        before = read_runtime_report(session, row)
        report = {"id": row.id, "version": row.version, "calculation": row.content["calculations"][0]["id"]}
        committed = len(list(session.scalars(select(Step.id).where(Step.run_id == run_id, Step.result_json.is_not(None)))))
    _unseal(factory)  # the rows as the code before seals saved them
    with factory.begin() as session:
        _damage(session, run_id, damage)
    reports_left, steps_left = DAMAGES[damage]
    steps_left = committed if steps_left == "all" else steps_left
    with caplog.at_level(logging.WARNING, logger="alembic.runtime.migration"), factory.kw["bind"].begin() as connection:
        sealed = _migration().backfill(connection)
    assert sealed == {"report_versions": 1 - reports_left, "steps": committed - steps_left}
    with factory.kw["bind"].connect() as connection:
        assert connection.execute(text("SELECT COUNT(*) FROM report_versions WHERE content_seal IS NULL")).scalar_one() == reports_left
        assert connection.execute(text("SELECT COUNT(*) FROM steps WHERE result_json IS NOT NULL AND result_seal IS NULL")).scalar_one() == steps_left
    if reports_left or steps_left:
        assert f"Left {reports_left} saved report versions and {steps_left} committed contributions unsealed" in caplog.text
    else:
        assert "unsealed" not in caplog.text
    answers = _read(factory, tmp_path, run_id, report)
    assert [name for name, answer in answers.items() if SENTINEL in answer.text] == []
    kind = damage.removesuffix("_text_not_utf8")
    loaded = LOADED_BY[kind] if kind != damage else set()
    for name in sorted(loaded):
        # The database cannot return the value, whether the read loads it before the seal check, inside it or without one.
        assert _answer(answers[name]) == (503, "database_unavailable"), (name, answers[name].text[:300])
    if kind == "unrelated_event":
        # An event that names no report or contribution leaves nothing unsealed: the report is sealed and reads as before.
        assert answers["report"].status_code == 200 and answers["report"].json() == before, answers["report"].text
        assert answers["messages"].status_code == 200, answers["messages"].text
        return
    # The report is the record left unsealed here, or rests on contributions left unsealed. Unless the database cannot
    # return a value they load, these reads refuse it as they refuse an altered report: at the seal check, or as they load
    # a report whose own JSON they cannot decode.
    for name in sorted({"report", "version"} - loaded):
        assert _answer(answers[name]) == (503, "saved_result_unavailable"), (name, answers[name].text[:300])
    for name in sorted({"export", "calculation"} - loaded):
        assert _answer(answers[name]) == (409, "report_invalid"), (name, answers[name].text[:300])
    if kind == "cited_passage" and "assessments" not in loaded:
        # The page of the owner's attestations refuses a passage it cannot decode as the report's own reader refuses the report.
        assert _answer(answers["assessments"]) == (503, "saved_result_unavailable"), answers["assessments"].text[:300]
    if "run" not in loaded:
        # The run stays readable, without a readiness taken from the report it can no longer trust.
        assert answers["run"].status_code == 200 and answers["run"].json()["readiness"] is None, answers["run"].text[:300]
    if "snapshot" not in loaded:
        # The snapshot serves no report, whether it refuses the report or fails on an event first.
        assert answers["snapshot"].status_code != 200 or answers["snapshot"].json()["report"] is None, answers["snapshot"].text[:300]
    if steps_left and "messages" not in loaded:
        # The contributions page serves no page that holds a contribution left unsealed.
        assert answers["messages"].status_code != 200, answers["messages"].text[:300]
