"""Exercise saved-record migration across several populated batches."""

from contextlib import contextmanager
from dataclasses import replace
import json

from alembic import command as alembic
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import inspect, select

from backend.tests.test_api import application
from backend.tests.test_golden_saved_report_history import historical_publication
from backend.tests.test_saved_report_integrity_migration import _precutover_config
from round_robin.app import create_app
from round_robin.database import record_integrity
from round_robin.database.models import ReportVersion, Run, Step


MIGRATION_KEY = "synthetic-offline-key-for-migration-batches"
STEP_IDS = [f"cutover_{number:03}" for number in range(131)]
CONTRIBUTION = {
    "output": {"summary": "Archive Ω / e\u0301 / 雪", "flags": [False, None, 0], "nested": {"z": 3, "a": "first"}},
    "metadata": {"source": "offline", "revision": 0},
}


def _raw_payloads(engine):
    with engine.connect() as connection:
        return {
            "reports": connection.exec_driver_sql("SELECT id, CAST(content AS BLOB) FROM report_versions ORDER BY id").all(),
            "steps": connection.exec_driver_sql("SELECT id, CAST(result_json AS BLOB) FROM steps ORDER BY id").all(),
        }


@pytest.fixture
def history_before_upgrade(application, historical_publication, monkeypatch):
    report = historical_publication["report"]
    # This populates three 64-row migration batches with identical payloads.
    with application.state.session_factory.begin() as session:
        session.add_all(
            Step(id=step_id, run_id=report["run_id"], stage="proposal", provider="openai",
                 role_slot_id=f"archived_role_{step_id}", status="succeeded", round=2, stage_iteration=3,
                 result_json=CONTRIBUTION)
            for step_id in STEP_IDS
        )
    engine = application.state.engine
    engine.dispose()
    config = _precutover_config(engine)
    monkeypatch.setenv("ROUND_ROBIN_COMMAND_HASH_KEY", MIGRATION_KEY)
    try:
        yield application, report, config
    finally:
        engine.dispose()


@contextmanager
def _upgraded_client(application):
    app = create_app(str(application.state.engine.url),
                     settings=replace(application.state.settings, command_hash_key=MIGRATION_KEY))
    try:
        with TestClient(app) as connection:
            yield app, connection
    finally:
        app.state.engine.dispose()


def _reverse_json_objects(value):
    if isinstance(value, dict):
        return {key: _reverse_json_objects(item) for key, item in reversed(value.items())}
    if isinstance(value, list):
        return [_reverse_json_objects(item) for item in value]
    return value


def test_migration_signs_three_batches_and_accepts_equivalent_json_encodings(history_before_upgrade):
    application, report, config = history_before_upgrade
    engine = application.state.engine
    original = _raw_payloads(engine)
    alembic.upgrade(config, "head")
    assert _raw_payloads(engine) == original

    run_path = f"/api/runs/{report['run_id']}"
    with _upgraded_client(application) as (app, connection):
        saved = connection.get(run_path + "/report")
        assert saved.status_code == 200, saved.text
        with app.state.session_factory() as session:
            run = session.get(Run, report["run_id"])
            steps = list(session.scalars(select(Step).order_by(Step.id)))
            assert [step.id for step in steps] == STEP_IDS
            assert all(len(step.result_mac or "") == 64 and step.result_sha256 is None for step in steps)
            assert len({step.result_mac for step in steps}) == len(STEP_IDS)
            for step in steps:
                assert record_integrity.verify_step_integrity(session, step, run) is False
            row = session.get(ReportVersion, report["id"])
            original_mac = row.content_mac
            report_json = json.dumps(_reverse_json_objects(row.content), ensure_ascii=True, indent=3)
        contribution_json = json.dumps(_reverse_json_objects(CONTRIBUTION), ensure_ascii=True, indent=2)
        with engine.begin() as db:
            db.exec_driver_sql("UPDATE report_versions SET content=? WHERE id=?", (report_json, report["id"]))
            db.exec_driver_sql("UPDATE steps SET result_json=? WHERE id=?", (contribution_json, "cutover_064"))
        recoded = _raw_payloads(engine)
        assert recoded["reports"] != original["reports"] and recoded["steps"] != original["steps"]
        assert connection.get(run_path + "/report").json() == saved.json()
        boundary = connection.get(run_path + "/messages", params={"cursor": "cutover_063", "limit": 1})
        assert boundary.status_code == 200, boundary.text
        assert boundary.json()["items"][0]["contribution"] == CONTRIBUTION

        seen = []
        params = {"limit": 50}
        while True:
            response = connection.get(run_path + "/messages", params=params)
            assert response.status_code == 200, response.text
            page = response.json()
            seen.extend(item["id"] for item in page["items"])
            if page["next_cursor"] is None:
                break
            params["cursor"] = page["next_cursor"]
        assert seen == STEP_IDS
        with app.state.session_factory() as session:
            assert session.get(ReportVersion, report["id"]).content_mac == original_mac


def test_signing_failure_in_second_batch_rolls_back_and_allows_retry(history_before_upgrade, monkeypatch):
    application, report, config = history_before_upgrade
    engine = application.state.engine
    original = _raw_payloads(engine)
    sign_record = record_integrity.legacy_record_cutover_mac
    signing_attempts = []

    def fail_in_second_batch(sign, owner_id, meeting_id, run_id, kind, identity, payload):
        signing_attempts.append((kind, identity[0]))
        if kind == "step" and identity[0] == "cutover_064":
            raise RuntimeError("synthetic migration signing failure")
        return sign_record(sign, owner_id, meeting_id, run_id, kind, identity, payload)

    with monkeypatch.context() as injection:
        injection.setattr(record_integrity, "legacy_record_cutover_mac", fail_in_second_batch)
        with pytest.raises(RuntimeError, match="synthetic migration signing failure"):
            alembic.upgrade(config, "head")

    assert signing_attempts == [("report", report["id"]), *(("step", step_id) for step_id in STEP_IDS[:65])]
    assert _raw_payloads(engine) == original
    assert "result_mac" not in {column["name"] for column in inspect(engine).get_columns("steps")}
    with engine.connect() as db:
        assert db.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == "e7209a4f361c"

    alembic.upgrade(config, "head")
    run_path = f"/api/runs/{report['run_id']}"
    with _upgraded_client(application) as (app, connection):
        assert connection.get(run_path + "/report").status_code == 200
        tail = connection.get(run_path + "/messages", params={"cursor": "cutover_127", "limit": 1})
        assert tail.status_code == 200, tail.text
        assert tail.json()["items"][0]["id"] == "cutover_128"
        with app.state.session_factory() as session:
            tags = session.scalars(select(Step.result_mac)).all()
            assert len(tags) == len(STEP_IDS) and all(tags)
    assert _raw_payloads(engine) == original


def test_malformed_payload_preserves_bytes_and_other_records_at_batch_boundary(history_before_upgrade):
    application, report, config = history_before_upgrade
    engine = application.state.engine
    with engine.begin() as db:
        db.exec_driver_sql("UPDATE steps SET result_json=? WHERE id=?", ('{"output":broken', "cutover_064"))
    original = _raw_payloads(engine)
    alembic.upgrade(config, "head")
    assert _raw_payloads(engine) == original

    with engine.connect() as db:
        tags = dict(db.exec_driver_sql("SELECT id, result_mac FROM steps").all())
    assert sorted(tags) == STEP_IDS
    assert {step_id for step_id, mac in tags.items() if mac is None} == {"cutover_064"}

    run_path = f"/api/runs/{report['run_id']}"
    with _upgraded_client(application) as (app, connection):
        for cursor, expected in (("cutover_061", "cutover_062"), ("cutover_064", "cutover_065")):
            response = connection.get(run_path + "/messages", params={"cursor": cursor, "limit": 1})
            assert response.status_code == 200, response.text
            assert [item["id"] for item in response.json()["items"]] == [expected]
        # Pagination decodes one lookahead row. The malformed record therefore
        # blocks both its own page and the page that would return cutover_063.
        for cursor in ("cutover_062", "cutover_063"):
            response = connection.get(run_path + "/messages", params={"cursor": cursor, "limit": 1})
            assert response.status_code == 503, response.text
            assert response.json()["error"]["code"] == "saved_result_unavailable"
        assert connection.get(run_path + "/report").status_code == 200
        with app.state.session_factory() as session:
            run = session.get(Run, report["run_id"])
            for neighbor in ("cutover_063", "cutover_065"):
                assert record_integrity.verify_step_integrity(session, session.get(Step, neighbor), run) is False
