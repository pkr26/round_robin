"""Verify the authenticated cutover on a populated historical database."""

from dataclasses import replace

from alembic import command as alembic
from fastapi.testclient import TestClient
from sqlalchemy import String, cast, select, text

from backend.tests.test_api import application
from backend.tests.test_golden_saved_report_history import historical_publication
from round_robin.app import create_app
from round_robin.database.models import Event, ReportVersion, Run, Step, utcnow
from round_robin.database.record_integrity import seal_report
from round_robin.operations.recovery import alembic_config


def _precutover_config(engine):
    config = alembic_config(str(engine.url))
    # The archive fixture uses the current ORM. Returning it to the preceding
    # migration revision creates the database layout present at deployment.
    alembic.stamp(config, "4e94fd63d25a")
    alembic.downgrade(config, "e7209a4f361c")
    return config


def test_populated_upgrade_authenticates_cutover_without_rewriting_history(application, historical_publication, monkeypatch):
    archived = historical_publication["report"]
    run_id = archived["run_id"]
    versions_url = f"/api/runs/{run_id}/reports"
    archived_url = f"{versions_url}/{archived['version']}"
    commit = next(event["payload"] for event in historical_publication["events"] if event["event_type"] == "content.committed")
    contribution = {"output": {"summary": "Archived contribution retained through migration"}}
    with application.state.session_factory.begin() as session:
        session.add(Step(id=commit["step_id"], run_id=run_id, stage=commit["stage"],
            role_slot_id="historical_role", provider=commit["provider"], status="succeeded", result_json=contribution))
    with TestClient(application) as archived_client:
        before = archived_client.get(archived_url)
        assert before.status_code == 200, before.text

    engine = application.state.engine
    url = str(engine.url)
    config = _precutover_config(engine)
    saved_bytes = select(cast(ReportVersion.content, String)).where(ReportVersion.id == archived["id"])
    with engine.connect() as connection:
        before_upgrade = connection.scalar(saved_bytes)
    assert before_upgrade

    key = "synthetic-persistent-migration-key-for-offline-tests"
    monkeypatch.setenv("ROUND_ROBIN_COMMAND_HASH_KEY", key)
    alembic.upgrade(config, "head")
    upgraded = create_app(url, settings=replace(application.state.settings, command_hash_key=key))

    with TestClient(upgraded) as client:
        after = client.get(archived_url)
        assert after.status_code == 200, after.text
        assert after.json() == before.json()
        messages = client.get(f"/api/runs/{run_id}/messages")
        assert messages.status_code == 200, messages.text
        assert [item["contribution"] for item in messages.json()["items"]] == [contribution]
        with upgraded.state.session_factory.begin() as session:
            run = session.get(Run, run_id)
            assert run.integrity_start_sequence == run.event_sequence + 1
            assert run.integrity_legacy_report_version == archived["version"]
            assert run.integrity_start_mac
            assert session.scalar(saved_bytes) == before_upgrade
            old = session.get(ReportVersion, archived["id"])
            assert old.content_sha256 is None and old.content_mac
            old_step = session.get(Step, commit["step_id"])
            assert old_step.result_sha256 is None and old_step.result_mac and old_step.result_json == contribution

            new_content = {**archived, "id": "report_after_integrity_migration", "version": run.report_version + 1,
                           "event_cutoff": run.integrity_start_sequence}
            seal_report(session, run, new_content, published_at=utcnow(), event_type="report.published", payload={})

        new_url = f"{versions_url}/{new_content['version']}"
        assert client.get(new_url).status_code == 200
        with upgraded.state.session_factory.begin() as session:
            row = session.get(ReportVersion, new_content["id"])
            row.content_sha256 = row.content_mac = None
            publication = session.scalar(select(Event).where(Event.run_id == run_id, Event.sequence == row.event_cutoff))
            publication.payload = {key: value for key, value in publication.payload.items() if key != "content_sha256"}
        assert client.get(new_url).json()["error"]["code"] == "saved_result_unavailable"
        assert client.get(archived_url).json() == before.json()

        with upgraded.state.session_factory.begin() as session:
            run = session.get(Run, run_id)
            run.integrity_start_sequence = run.integrity_start_mac = None
        for path in (new_url, archived_url):
            response = client.get(path)
            assert response.status_code == 503
            assert response.json()["error"]["code"] == "saved_result_unavailable"


def test_upgrade_preserves_unreadable_historical_payloads(application, historical_publication):
    archived = historical_publication["report"]
    run_id = archived["run_id"]
    commit = next(event["payload"] for event in historical_publication["events"] if event["event_type"] == "content.committed")
    with application.state.session_factory.begin() as session:
        session.add(Step(id=commit["step_id"], run_id=run_id, stage=commit["stage"],
            role_slot_id="historical_role", provider=commit["provider"], status="succeeded", result_json={"output": {}}))

    engine = application.state.engine
    config = _precutover_config(engine)
    invalid_report = '{"next_action":"PRIVATE_LEGACY_REPORT",'
    invalid_contribution = '{"output":{"summary":"PRIVATE_LEGACY_CONTRIBUTION","value":NaN}}'
    with engine.begin() as connection:
        connection.execute(text("UPDATE report_versions SET content=:payload WHERE id=:record_id"),
            {"payload": invalid_report, "record_id": archived["id"]})
        connection.execute(text("UPDATE steps SET result_json=:payload WHERE id=:record_id"),
            {"payload": invalid_contribution, "record_id": commit["step_id"]})

    alembic.upgrade(config, "head")
    with engine.connect() as connection:
        report = connection.execute(select(cast(ReportVersion.content, String), ReportVersion.content_mac)
            .where(ReportVersion.id == archived["id"])).one()
        step = connection.execute(select(cast(Step.result_json, String), Step.result_mac)
            .where(Step.id == commit["step_id"])).one()
        assert tuple(report) == (invalid_report, None)
        assert tuple(step) == (invalid_contribution, None)

    upgraded = create_app(str(engine.url), settings=application.state.settings)
    with TestClient(upgraded) as client:
        for path in (f"reports/{archived['version']}", "messages"):
            response = client.get(f"/api/runs/{run_id}/{path}")
            assert response.status_code == 503
            assert response.json()["error"]["code"] == "saved_result_unavailable"
            assert "PRIVATE_LEGACY_" not in response.text
