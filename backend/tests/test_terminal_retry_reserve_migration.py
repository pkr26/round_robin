"""Historical first-terminal backfill does not decode saved JSON or grant time."""

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import create_engine, text


def test_first_terminal_backfill_pages_all_runs_by_event_sequence_without_decoding_json(monkeypatch):
    path = Path(__file__).parents[1] / "migrations/versions/9d30cbf7291e_first_terminal_retry_reserve.py"
    spec = importlib.util.spec_from_file_location("terminal_reserve_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    monkeypatch.setattr(migration, "_BATCH_SIZE", 2)
    created = datetime(2026, 11, 1, tzinfo=UTC)
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE runs (id TEXT PRIMARY KEY, status TEXT, report_version INTEGER, created_at DATETIME, first_terminal_at DATETIME)")
            connection.exec_driver_sql("CREATE TABLE events (run_id TEXT, sequence INTEGER, event_type TEXT, created_at DATETIME, payload JSON)")
            connection.exec_driver_sql("CREATE UNIQUE INDEX event_sequence ON events (run_id, sequence)")
            records = [
                ("active_retry", "running", 1), ("historical_terminal", "failed", 0),
                ("prior_report", "queued", 2), ("new_active", "running", 0),
                ("bad_marker", "cancelled", 0), ("normal_terminal", "completed", 1),
                ("future_active", "running", 0), ("precreation_active", "queued", 0),
            ]
            connection.execute(text("INSERT INTO runs VALUES (:id, :status, :version, :created, NULL)"),
                [{"id": key, "status": status, "version": version, "created": created.isoformat()} for key, status, version in records])
            events = [
                ("active_retry", 1, "run.cancel_requested", created + timedelta(minutes=1)),
                ("active_retry", 2, "report.published", created + timedelta(minutes=4)),
                ("active_retry", 3, "run.accounting_unavailable", created + timedelta(minutes=2)),
                ("normal_terminal", 1, "report.published", created + timedelta(minutes=5)),
                ("future_active", 1, "run.saved_state_unavailable", created + timedelta(days=100)),
                ("precreation_active", 1, "run.report_publication_blocked", created - timedelta(minutes=1)),
            ]
            connection.execute(text("INSERT INTO events VALUES (:run, :sequence, :kind, :at, :payload)"),
                [{"run": key, "sequence": sequence, "kind": kind, "at": at.isoformat(), "payload": '{"damaged":'}
                 for key, sequence, kind, at in events])
            connection.execute(text("INSERT INTO events VALUES ('bad_marker', 1, 'run.saved_state_unavailable', 'not-a-timestamp', '[')"))
            before = connection.exec_driver_sql("SELECT run_id, sequence, payload FROM events ORDER BY run_id, sequence").all()
            migration._backfill_first_terminal(connection, now=created + timedelta(days=10))
            rows = dict(connection.exec_driver_sql("SELECT id, first_terminal_at FROM runs").all())

            def timestamp(key):
                value = datetime.fromisoformat(rows[key])
                return value.replace(tzinfo=UTC) if value.tzinfo is None else value

            assert timestamp("active_retry") == created + timedelta(minutes=4)
            assert timestamp("historical_terminal") == created
            assert timestamp("prior_report") == created
            assert timestamp("bad_marker") == created
            assert timestamp("normal_terminal") == created + timedelta(minutes=5)
            assert timestamp("future_active") == created
            assert timestamp("precreation_active") == created
            assert rows["new_active"] is None
            assert connection.exec_driver_sql("SELECT run_id, sequence, payload FROM events ORDER BY run_id, sequence").all() == before
    finally:
        engine.dispose()
