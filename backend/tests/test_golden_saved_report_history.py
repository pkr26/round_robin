"""Golden saved-report reads from the archived simulated publication."""

from datetime import datetime
import json
from pathlib import Path

import pytest
from sqlalchemy import String, cast, select

from backend.tests.test_api import application, client, command
from round_robin.database.models import Draft, Event, EvidenceRecord, Meeting, Owner, PreflightRecord, ReportVersion, Run
from round_robin.database.services import canonical_hash
from round_robin.reports import insights, readiness
from round_robin.reports.exports import markdown_literal


ROOT = Path(__file__).resolve().parents[2]
FRONTEND_FIXTURES = ROOT / "frontend/tests/fixtures"
AUDIT_SNAPSHOT = ROOT / "docs/evidence/code-review-second-pass-2026-11-16/evidence/client-second-history-snapshot.json"


@pytest.fixture
def historical_publication(application):
    captured = json.loads((FRONTEND_FIXTURES / "runtime-snapshot.json").read_bytes())
    audit = json.loads(AUDIT_SNAPSHOT.read_bytes())
    snapshot = captured["snapshot"]
    report = snapshot["report"]
    run = snapshot["run"]
    meeting = captured["meeting"]
    # The second-history client probe changed display identities. The original
    # capture preserves the identities that its unchanged evidence and events use.
    assert audit["evidence"] == snapshot["evidence"]
    assert audit["events"] == snapshot["events"]
    publication, = [event for event in audit["events"] if event["event_type"] == "report.published"]
    assert publication["payload"]["report_id"] == report["id"]
    assert publication["payload"]["version"] == report["version"]
    assert publication["sequence"] == report["event_cutoff"] == audit["event_cutoff"]
    assert publication["run_id"] == report["run_id"] == run["id"]
    assert all(event["run_id"] == run["id"] for event in audit["events"])
    assert all(source["run_id"] == run["id"] and source["owner_id"] == "owner_local" for source in audit["evidence"])

    created = datetime.fromisoformat(run["created_at"])
    expires = datetime.fromisoformat(run["initial_admission_expires_at"])
    published = datetime.fromisoformat(publication["timestamp"])
    preflight_id = "preflight_historical_fixture"
    configuration = {"mode": run["execution_mode"], "questions": snapshot["questions"]}
    # The archived API response omits database-only envelope fields.
    with application.state.session_factory.begin() as session:
        session.add(Owner(id="owner_local"))
        session.flush()
        session.add(Meeting(
            id=meeting["id"], owner_id="owner_local", title=meeting["title"],
            created_at=datetime.fromisoformat(meeting["created_at"]),
            updated_at=datetime.fromisoformat(meeting["updated_at"]),
        ))
        session.flush()
        session.add(Draft(meeting_id=meeting["id"], revision=meeting["draft_revision"], payload=meeting["draft"]))
        session.add(PreflightRecord(
            id=preflight_id, meeting_id=meeting["id"], owner_id="owner_local",
            draft_revision=meeting["draft_revision"], draft_hash=canonical_hash(meeting["draft"]),
            configuration_hash=canonical_hash(configuration), payload={},
            created_at=created, expires_at=expires, consumed_by_run_id=run["id"],
        ))
        session.flush()
        session.add(Run(
            id=run["id"], meeting_id=meeting["id"], owner_id="owner_local",
            parent_run_id=run["parent_run_id"], preflight_id=preflight_id, status=run["status"],
            stage=run["stage"], version=run["version"], input_snapshot=snapshot["brief"],
            configuration=configuration, initial_admission_expires_at=expires,
            first_admitted_at=datetime.fromisoformat(run["first_admitted_at"]),
            active_seconds=run["active_seconds"], event_sequence=snapshot["event_cutoff"],
            report_version=run["report_version"], stop_reason=run["stop_reason"],
            created_at=created, updated_at=published,
        ))
        session.flush()
        session.add(ReportVersion(
            id=report["id"], run_id=report["run_id"], version=report["version"],
            event_cutoff=report["event_cutoff"], content=report, created_at=published,
        ))
        session.add_all(
            EvidenceRecord(
                id=source["id"], run_id=source["run_id"], meeting_id=meeting["id"],
                owner_id=source["owner_id"], content=source, sha256=source["sha256"],
                created_at=datetime.fromisoformat(source["verified_at"]),
            )
            for source in audit["evidence"]
        )
        session.add_all(
            Event(
                id=f"event_historical_{event['sequence']}", run_id=event["run_id"],
                sequence=event["sequence"], event_type=event["event_type"],
                payload=event["payload"], schema_version=event["schema_version"],
                created_at=datetime.fromisoformat(event["timestamp"]),
            )
            for event in audit["events"]
        )
        if hasattr(ReportVersion, "content_sha256"):
            from backend.tests import saved_report_fixtures
            mark_history = getattr(saved_report_fixtures, "mark_existing_records_pre_cutover", None)
            if mark_history is not None:
                session.flush()
                mark_history(session, session.get(Run, run["id"]))
    return snapshot


def _download_export(client, run_path, report, export_format):
    exported = client.post(
        f"{run_path}/exports", json=command(report_id=report["id"], format=export_format),
    )
    assert exported.status_code == 200, exported.text
    result = exported.json()
    assert result["status"] == "ready" and result["download_url"], result
    assert result["report_id"] == report["id"] and result["report_version"] == report["version"]
    download = client.get(result["download_url"])
    assert download.status_code == 200, download.text
    return download


def test_archived_publication_survives_current_policy_changes(application, client, historical_publication, monkeypatch):
    archived = historical_publication
    report = archived["report"]
    expected = json.loads((FRONTEND_FIXTURES / "historical-runtime-report.json").read_bytes())
    assert (expected["id"], expected["run_id"]) == (report["id"], report["run_id"])
    run_path = f"/api/runs/{report['run_id']}"
    current_path = f"{run_path}/report"
    version_path = f"{run_path}/reports/{report['version']}"
    snapshot_path = f"{run_path}/snapshot"
    claims_path = f"{run_path}/claims"
    history_path = f"/api/meetings/{archived['run']['meeting_id']}/runs"
    stored_json = select(cast(ReportVersion.content, String)).where(ReportVersion.id == report["id"])
    with application.state.session_factory() as session:
        old_json = session.execute(stored_json).scalar_one()
    assert json.loads(old_json) == report

    response = client.get(current_path)
    assert response.status_code == 200, response.text
    assert response.json() == expected
    original_markdown = _download_export(client, run_path, report, "markdown")

    def reject_current_policy(*args, **kwargs):
        raise ValueError("The current assessment policy no longer accepts these inputs")

    monkeypatch.setattr(readiness, "derive_readiness", reject_current_policy)
    monkeypatch.setattr(insights, "cost_comparison", reject_current_policy)

    for path in (current_path, version_path):
        response = client.get(path)
        assert response.status_code == 200, response.text
        assert response.json() == expected

    response = client.get(history_path)
    assert response.status_code == 200, response.text
    saved_run, = response.json()["items"]
    assert saved_run["id"] == report["run_id"]
    assert saved_run["report_version"] == report["version"]
    assert saved_run["readiness"] == report["readiness"]

    response = client.get(snapshot_path)
    assert response.status_code == 200, response.text
    snapshot = response.json()
    assert snapshot["run"] == saved_run
    assert snapshot["report"] == expected
    for saved, source in zip(snapshot["evidence"], archived["evidence"], strict=True):
        assert {key: saved[key] for key in source} == source
        assert all(value is None for key, value in saved.items() if key not in source)
    assert snapshot["events"] == archived["events"]
    assert snapshot["event_cutoff"] == archived["event_cutoff"]

    response = client.get(claims_path)
    assert response.status_code == 200, response.text
    assert response.json() == {"items": report["claim_ids"]} == {"items": []}

    json_export = _download_export(client, run_path, report, "json")
    assert json_export.headers["content-type"] == "application/json"
    assert json_export.json() == expected
    markdown = _download_export(client, run_path, report, "markdown")
    assert markdown.headers["content-type"].startswith("text/markdown")
    assert markdown.content == original_markdown.content
    assert markdown.text.startswith(f"# {archived['brief']['title']}\n")
    assert f"Decision readiness at assessment: {markdown_literal(report['readiness'])}" in markdown.text
    assert f"## Next action\n{markdown_literal(report['next_action'])}" in markdown.text
    assert all(f"SHA-256 {source['sha256']}" in markdown.text for source in archived["evidence"])

    monkeypatch.setattr(application.state, "identity_provider", lambda request: "owner_other", raising=False)
    for path in (history_path, current_path, version_path, snapshot_path, claims_path, json_export.request.url.path, markdown.request.url.path):
        assert client.get(path).status_code == 404, path
    with application.state.session_factory() as session:
        assert session.execute(stored_json).scalar_one() == old_json
