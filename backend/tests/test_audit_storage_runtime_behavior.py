"""Public recovery, export and evidence behavior under local synthetic faults."""

import asyncio
from datetime import timedelta
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import application, client, command, create, start
from backend.tests.test_artifacts_api import artifacts
from backend.tests.test_hosted import hosted_settings
from backend.tests.test_orchestration import drain
from round_robin.api import artifacts as artifact_routes, preflight
from round_robin.configuration import Settings
from round_robin.database.models import Command, ExportRecord, Run, Upload, utcnow
from round_robin.operations import durability
from round_robin.operations.maintenance import maintenance


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="api-meetings-events-4")
def test_api_meetings_events_4(artifacts, monkeypatch):
    app, client, _, run_id, report = artifacts
    expected = json.dumps({"body": "Synthetic calibration report " * 1600}).encode()
    monkeypatch.setattr(artifact_routes, "render_saved_report", lambda *args, **kwargs: (expected, "application/json"))
    created = client.post(f"/api/runs/{run_id}/exports", json=command(report_id=report["id"], format="json"))
    assert created.status_code == 200 and created.json()["status"] == "ready"
    normal = client.get(created.json()["download_url"])
    assert normal.status_code == 200 and normal.content == expected

    async def interrupt():
        request = SimpleNamespace(app=app)
        with app.state.session_factory() as session:
            response = artifact_routes.download_export(created.json()["id"], request, owner="owner_local", session=session)
        seen = await anext(response.body_iterator)
        assert 0 < len(seen) < len(expected) and expected.startswith(seen)
        with app.state.session_factory.begin() as session:
            session.get(Run, run_id).execution_fence += 1
        try:
            tail = b"".join([piece async for piece in response.body_iterator])
        except (ConnectionError, HTTPException):
            return
        assert tail == b"", "Revoking access must fence subsequent response chunks"
        if response.status_code == 200 and "content-length" not in response.headers:
            raise AuditBehaviorFailure(
                "api-meetings-events-4", "The fenced download closed successfully with no declared length although bytes were missing",
            )
        assert int(response.headers["content-length"]) == len(expected)

    asyncio.run(interrupt())


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="api-meetings-events-10")
def test_api_meetings_events_10(artifacts):
    app, _, _, run_id, report = artifacts
    with TestClient(app, raise_server_exceptions=False) as browser:
        known = browser.get(f"/api/runs/{run_id}/reports/{report['version']}")
        missing = browser.get(f"/api/runs/{run_id}/reports/{report['version'] + 1}")
        invalid = browser.get(f"/api/runs/{run_id}/reports/9223372036854775808")
        reread = browser.get(f"/api/runs/{run_id}/reports/{report['version']}")
    assert known.status_code == reread.status_code == 200 and known.json() == reread.json() == report
    assert missing.status_code == 404
    if invalid.status_code == 500 and invalid.text == "Internal Server Error":
        raise AuditBehaviorFailure(
            "api-meetings-events-10", "An out-of-range report version caused an unhandled request error",
        )
    assert invalid.status_code in {404, 422}, invalid.text


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="api-meetings-events-11")
def test_api_meetings_events_11(client, application, monkeypatch):
    original_run_id = preflight.new_id
    original_upload_id = artifact_routes.new_id
    monkeypatch.setattr(preflight, "new_id",
                        lambda kind: "run_evidence_order" if kind == "run" else original_run_id(kind))
    monkeypatch.setattr(artifact_routes, "new_id",
                        lambda kind: "upload_order" if kind == "upload" else original_upload_id(kind))
    meeting = create(client)
    route = f"/api/meetings/{meeting['id']}"
    first = "A Calibration supply terms"
    second = "B Warranty terms"
    third = "C Maintenance terms"
    original = f"{first:<2000}{second:<2000}{third}."
    data = original.encode()
    name = "synthetic-supplier-terms.txt"
    headers = {
        "Content-Type": "text/plain", "X-Command-Id": str(uuid4()), "X-Expected-Revision": "1",
        "X-Filename": name, "X-Content-SHA256": hashlib.sha256(data).hexdigest(),
    }
    uploaded = client.post(f"{route}/uploads", headers=headers, content=data)
    assert uploaded.status_code == 201 and uploaded.json()["status"] == "ready"
    edited = client.patch(f"{route}/draft", json=command(
        expected_revision=1, brief={**meeting["draft"], "selected_attachment_ids": [uploaded.json()["id"]]},
    ))
    assert edited.status_code == 200
    current = client.get(route)
    assert current.status_code == 200
    begun = start(client, current.json())
    assert begun.status_code == 202, begun.text
    run_id = begun.json()["id"]
    drain(application.state.session_factory)

    snapshot = client.get(f"/api/runs/{run_id}/snapshot")
    sources = client.get(f"/api/runs/{run_id}/sources")
    assert snapshot.status_code == sources.status_code == 200

    def sections(items):
        return [item["text"].strip().rstrip(".") for item in items if item["source_title"] == name]

    expected = [first, second, third]
    in_snapshot = sections(snapshot.json()["evidence"])
    in_sources = sections(sources.json()["items"])
    assert sorted(in_snapshot) == sorted(in_sources) == expected
    if in_snapshot != expected and in_sources != expected:
        raise AuditBehaviorFailure(
            "api-meetings-events-11", "The saved document passages appeared out of source order on both evidence surfaces",
        )
    assert in_snapshot == in_sources == expected


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="concurrency-durability-10")
def test_concurrency_durability_10(artifacts):
    app, client, _, run_id, report = artifacts
    sessions = app.state.session_factory
    route = f"/api/runs/{run_id}/exports"
    job = command(report_id=report["id"], format="markdown")
    interrupted = []

    def fail_render_commit(session):
        if any(isinstance(row, Command) and row.command_id == job["command_id"]
               and row.result.get("status") == "ready" for row in session.dirty):
            interrupted.append(True)
            raise OperationalError("COMMIT", {}, RuntimeError("synthetic second transaction failure"))

    event.listen(sessions, "before_commit", fail_render_commit)
    try:
        first = client.post(route, json=job)
    finally:
        event.remove(sessions, "before_commit", fail_render_commit)
    assert interrupted == [True]
    assert first.status_code == 503 and first.json()["error"]["code"] == "database_unavailable"
    intact = client.get(f"/api/runs/{run_id}/report")
    assert intact.status_code == 200 and intact.json() == report
    status = client.get(f"/api/commands/{job['command_id']}")
    second = client.post(route, json=command(report_id=report["id"], format="json"))
    if (status.status_code == 200 and status.json()["result"]["status"] == "pending"
            and second.status_code == 429 and second.json()["error"]["code"] == "export_capacity"):
        storage = app.state.settings.artifact_directory
        too_early = maintenance(sessions, storage, now=utcnow() + timedelta(minutes=30))
        assert too_early["interrupted_exports"] == 0
        assert client.get(f"/api/commands/{job['command_id']}").json()["result"]["status"] == "pending"
        late = maintenance(sessions, storage, now=utcnow() + timedelta(minutes=61))
        assert late["interrupted_exports"] == 1
        raise AuditBehaviorFailure(
            "concurrency-durability-10", "The uncompleted render held the owner's only export slot until one-hour maintenance",
        )
    assert second.status_code == 200 and second.json()["status"] == "ready"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="docs-eng-failure-ops-11")
def test_docs_eng_failure_ops_11(application):
    settings = application.state.settings
    artifacts = settings.artifact_directory
    artifacts.mkdir(exist_ok=True)
    control = durability.control_path(artifacts, settings.durability_control_directory)
    durability.mark_failure(application.state.session_factory, "artifact_storage_failed",
                            artifact_directory=artifacts, control_directory=control)
    checked = durability.storage_check(application.state.session_factory, artifacts, clear=True, control_directory=control)
    assert checked["durability_gate_cleared"]
    assert not durability.marker_pending(artifacts, control_directory=control)
    record = json.dumps({"code": "artifact_storage_failed", "timestamp": utcnow().isoformat()})
    for number in range(10_001):
        (control / f"failure_{number:032x}.json").write_text(record, encoding="utf-8")
    assert durability.marker_pending(artifacts, control_directory=control)
    try:
        recovered = durability.storage_check(application.state.session_factory, artifacts, clear=True, control_directory=control)
    except ValueError as error:
        if str(error) == "Durability marker count requires operator review":
            raise AuditBehaviorFailure(
                "docs-eng-failure-ops-11", "Documented recovery rejected a sustained incident with valid durability markers",
            ) from error
        raise
    assert recovered["durability_gate_cleared"]
    assert not durability.marker_pending(artifacts, control_directory=control)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="docs-eng-failure-ops-8")
def test_docs_eng_failure_ops_8(tmp_path, monkeypatch):
    hosted = hosted_settings(tmp_path)
    hosted.validate()
    assert not hosted.development and hosted.hosted_enabled
    monkeypatch.delenv("ROUND_ROBIN_ENV", raising=False)
    inherited = Settings()
    conflicting = type(hosted)(**{**vars(hosted), "development": inherited.development})
    try:
        conflicting.validate()
    except ValueError as error:
        assert "development" in str(error).lower() or "hosted" in str(error).lower()
        return
    if conflicting.development and conflicting.hosted_enabled:
        raise AuditBehaviorFailure(
            "docs-eng-failure-ops-8", "Hosted settings passed validation while implicitly selecting development identity",
        )
    assert not conflicting.development


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="persistence-schema-3")
def test_persistence_schema_3(application, client):
    meeting = create(client)
    old = utcnow() - timedelta(hours=2)
    resource = "upload_expired_for_audit"
    sessions = application.state.session_factory
    with sessions.begin() as session:
        session.add(Upload(id=resource, meeting_id=meeting["id"], owner_id="owner_local", status="temporary",
                           filename="quote.txt", media_type="text/plain", byte_size=30, recipients=[], created_at=old))
        session.add(Command(
            owner_id="owner_local", command_id=str(uuid4()), command_type="upload_text", body_hash="a" * 64,
            resource_id=resource, meeting_id=meeting["id"], result={}, status_code=201, created_at=old,
        ))
        for _ in range(20):
            session.add(Command(
                owner_id="owner_local", command_id=str(uuid4()), command_type="update_draft", body_hash="b" * 64,
                resource_id=meeting["id"], meeting_id=meeting["id"], result={}, status_code=200, created_at=old,
            ))
    statements = []

    def trace(connection, cursor, statement, parameters, context, executemany):
        normalized = " ".join(statement.lower().split())
        if "from commands" in normalized and normalized.startswith("select"):
            statements.append((statement, parameters))

    engine = application.state.engine
    event.listen(engine, "before_cursor_execute", trace)
    try:
        counts = maintenance(sessions, application.state.settings.artifact_directory)
    finally:
        event.remove(engine, "before_cursor_execute", trace)
    assert counts["expired_uploads"] == 1
    with sessions() as session:
        assert session.get(Upload, resource).status == "purged"
        receipt = session.scalars(select(Command).where(Command.resource_id == resource)).one()
        assert receipt.gone
        assert len(session.scalars(select(Command).where(Command.resource_id == meeting["id"])).all()) >= 20
    with engine.connect() as connection:
        plans = [
            str(row[-1]).lower()
            for sql, parameters in statements
            for row in connection.exec_driver_sql(f"EXPLAIN QUERY PLAN {sql}", parameters)
        ]
    if any(plan.startswith("scan commands") for plan in plans):
        raise AuditBehaviorFailure(
            "persistence-schema-3", "Expiring one upload scanned unrelated saved command history",
        )
    assert all("search" in plan for plan in plans)
