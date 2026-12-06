"""Exercise migrated report and contribution content through the offline API."""

from contextlib import contextmanager
from dataclasses import replace

from alembic import command as alembic
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, example, given, settings, strategies as st
import pytest
from sqlalchemy import String, cast, select

from backend.tests.test_api import application
from backend.tests.test_audit_saved_report_behavior import _download, _export
from backend.tests.test_golden_saved_report_history import historical_publication
from round_robin.app import create_app
from round_robin.database.models import ReportVersion, Step
from round_robin.database.services import canonical_hash
from round_robin.operations.recovery import alembic_config
from round_robin.reports.exports import markdown_literal


MIGRATION_KEY = "synthetic-offline-key-for-migrated-content-tests"
CONTRIBUTION = {"output": {"summary": "Original archived contribution"}}


def _stored_payloads(app, report_id, step_id):
    with app.state.session_factory() as session:
        return (
            session.scalar(select(cast(ReportVersion.content, String)).where(ReportVersion.id == report_id)),
            session.scalar(select(cast(Step.result_json, String)).where(Step.id == step_id)),
        )


@pytest.fixture
def migrated_history(application, historical_publication, monkeypatch):
    archived = historical_publication["report"]
    run_id = archived["run_id"]
    path = f"/api/runs/{run_id}"
    commit = next(event["payload"] for event in historical_publication["events"] if event["event_type"] == "content.committed")
    step_id = commit["step_id"]
    with application.state.session_factory.begin() as session:
        session.add(Step(
            id=step_id, run_id=run_id, stage=commit["stage"], provider=commit["provider"],
            role_slot_id="historical_role", status="succeeded", result_json=CONTRIBUTION,
        ))
    with TestClient(application) as before:
        original = before.get(path + f"/reports/{archived['version']}")
        assert original.status_code == 200
        expected_report = original.json()
    original_bytes = _stored_payloads(application, archived["id"], step_id)
    url = str(application.state.engine.url)
    application.state.engine.dispose()
    config = alembic_config(url)
    alembic.stamp(config, "head")
    alembic.downgrade(config, "e7209a4f361c")
    assert _stored_payloads(application, archived["id"], step_id) == original_bytes
    monkeypatch.setenv("ROUND_ROBIN_COMMAND_HASH_KEY", MIGRATION_KEY)
    alembic.upgrade(config, "head")
    upgraded = create_app(url, settings=replace(application.state.settings, command_hash_key=MIGRATION_KEY))
    try:
        with TestClient(upgraded) as connection:
            report = connection.get(path + "/report")
            messages = connection.get(path + "/messages")
            assert report.status_code == messages.status_code == 200
            assert report.json() == expected_report
            assert [item["contribution"] for item in messages.json()["items"]] == [CONTRIBUTION]
            assert _stored_payloads(upgraded, archived["id"], step_id) == original_bytes
            yield upgraded, connection, expected_report, step_id, original_bytes
    finally:
        upgraded.state.engine.dispose()
        application.state.engine.dispose()


def test_migrated_original_content_retains_working_reads_exports_and_key_scope(migrated_history):
    app, connection, report, step_id, original_bytes = migrated_history
    run_id = report["run_id"]
    run_path = f"/api/runs/{run_id}"
    by_version = connection.get(run_path + f"/reports/{report['version']}")
    snapshot = connection.get(run_path + "/snapshot")
    assert by_version.status_code == snapshot.status_code == 200
    assert by_version.json() == snapshot.json()["report"] == report
    assert _download(connection, _export(connection, run_id, report, "json")).json() == report
    markdown = _download(connection, _export(connection, run_id, report, "markdown")).text
    assert markdown_literal(report["next_action"]) in markdown
    assert _stored_payloads(app, report["id"], step_id) == original_bytes

    wrong_key = create_app(str(app.state.engine.url), settings=replace(app.state.settings, command_hash_key=MIGRATION_KEY + "-different"))
    try:
        with TestClient(wrong_key) as wrong_connection:
            for path in (run_path + "/report", run_path + "/messages"):
                response = wrong_connection.get(path)
                assert response.status_code == 503
                assert response.json()["error"]["code"] == "saved_result_unavailable"
    finally:
        wrong_key.state.engine.dispose()
    assert connection.get(run_path + "/report").json() == report
    assert _stored_payloads(app, report["id"], step_id) == original_bytes


@contextmanager
def _replace_synthetic_payload(app, report_id, step_id, target, replacement, refresh_checksum=False):
    """Model a damaged restore and reset the isolated fixture after each example."""
    if target == "report":
        kind, identity, payload_field, digest_field = ReportVersion, report_id, "content", "content_sha256"
    else:
        kind, identity, payload_field, digest_field = Step, step_id, "result_json", "result_sha256"
    with app.state.session_factory.begin() as session:
        row = session.get(kind, identity)
        original = getattr(row, payload_field)
        original_digest = getattr(row, digest_field)
        if target == "report":
            replaced = {**original, "next_action": replacement}
        else:
            replaced = {**original, "output": {**original["output"], "summary": replacement}}
        assert replaced != original
        setattr(row, payload_field, replaced)
        if refresh_checksum:
            setattr(row, digest_field, canonical_hash(replaced))
    try:
        yield
    finally:
        with app.state.session_factory.begin() as session:
            row = session.get(kind, identity)
            setattr(row, payload_field, original)
            setattr(row, digest_field, original_digest)


def _assert_replacement_rejected(connection, report, target, replacement):
    run_path = f"/api/runs/{report['run_id']}"
    if target == "contribution":
        responses = [(connection.get(run_path + "/messages"), 503, "saved_result_unavailable")]
    else:
        responses = [
            (connection.get(run_path + suffix), 503, "saved_result_unavailable")
            for suffix in ("/report", f"/reports/{report['version']}", "/snapshot")
        ]
        responses += [
            (_export(connection, report["run_id"], report, export_format), 409, "report_invalid")
            for export_format in ("json", "markdown")
        ]
    observed = [response.status_code for response, _, _ in responses]
    assert observed == [status for _, status, _ in responses], f"Migrated {target} content returned {observed}"
    for response, _, code in responses:
        assert response.json()["error"]["code"] == code
        assert replacement not in response.text


@pytest.mark.parametrize("target", ("report", "contribution"))
def test_migrated_original_payload_replacement_is_rejected(migrated_history, target):
    app, connection, report, step_id, original_bytes = migrated_history
    changed = "Synthetic text substituted during a faulty restore"
    with _replace_synthetic_payload(app, report["id"], step_id, target, changed):
        _assert_replacement_rejected(connection, report, target, changed)
    assert _stored_payloads(app, report["id"], step_id) == original_bytes


@pytest.mark.parametrize("target", ("report", "contribution"))
# Each example restores the exact payload and checksum before the next one.
@settings(max_examples=8, derandomize=True, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(text=st.text(alphabet="abcXYZ012 ·é", min_size=1, max_size=24), refresh_checksum=st.booleans())
@example(text="rewritten", refresh_checksum=False)
@example(text="recalculated", refresh_checksum=True)
def test_migrated_payload_replacement_cannot_be_authenticated_with_unkeyed_checksum(migrated_history, target, text, refresh_checksum):
    app, connection, report, step_id, original_bytes = migrated_history
    changed = f"Synthetic restored text [{text}]"
    assert _stored_payloads(app, report["id"], step_id) == original_bytes
    with _replace_synthetic_payload(app, report["id"], step_id, target, changed, refresh_checksum):
        _assert_replacement_rejected(connection, report, target, changed)
    assert _stored_payloads(app, report["id"], step_id) == original_bytes
