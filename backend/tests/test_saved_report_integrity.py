"""Verify saved report and contribution integrity through normal local reads."""

import pytest
from sqlalchemy import select

from backend.tests.test_api import application, client, command
from backend.tests.test_audit_saved_report_behavior import _download, _export, _publish
from round_robin.database.models import Attempt, Event, ReportVersion, Run, Step
from round_robin.database.services import canonical_hash


@pytest.mark.parametrize("seal_damage", [
    "digest_replaced", "seal_missing", "cutover_changed", "cutover_missing", "cutoff_rewritten",
])
def test_published_report_rejects_changed_text_even_if_digest_changes(client, application, seal_damage):
    run_id, report = _publish(client, application)
    export = _export(client, run_id, report, "json")
    assert _download(client, export).json() == report

    changed_text = "Synthetic text added after the report was saved"
    with application.state.session_factory.begin() as session:
        row = session.get(ReportVersion, report["id"])
        row.content = {**row.content, "next_action": changed_text}
        published = session.scalar(select(Event).where(
            Event.run_id == run_id, Event.sequence == row.event_cutoff,
        ))
        assert published.event_type == "report.published"
        payload = dict(published.payload)
        if seal_damage == "digest_replaced":
            digest = canonical_hash(row.content)
            payload["content_sha256"] = digest
            if hasattr(row, "content_sha256"):
                row.content_sha256 = digest
        else:
            payload.pop("content_sha256", None)
            if hasattr(row, "content_sha256"):
                row.content_sha256 = row.content_mac = None
                run = session.get(Run, run_id)
                if seal_damage == "cutover_changed":
                    run.integrity_start_sequence = run.event_sequence + 1
                if seal_damage == "cutover_missing":
                    run.integrity_start_sequence = run.integrity_start_mac = None
            if seal_damage == "cutoff_rewritten":
                row.event_cutoff = 0
                row.content = {**row.content, "event_cutoff": 0, "contribution_ids": [], "claim_ids": []}
        published.payload = payload

    for path in ("report", f"reports/{report['version']}", "snapshot"):
        response = client.get(f"/api/runs/{run_id}/{path}")
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "saved_result_unavailable"
        assert changed_text not in response.text
    response = _export(client, run_id, report, "markdown")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "report_invalid"
    assert _download(client, export).json() == report


def test_messages_reject_altered_contribution_and_saved_report_stays_frozen(client, application):
    run_id, report = _publish(client, application)
    messages_url = f"/api/runs/{run_id}/messages"
    response = client.get(messages_url)
    assert response.status_code == 200

    changed_text = "Synthetic contribution changed after commitment"
    with application.state.session_factory.begin() as session:
        step = session.scalar(select(Step).where(
            Step.run_id == run_id, Step.stage == "proposal", Step.status == "succeeded",
        ).order_by(Step.id).limit(1))
        assert step.id in report["contribution_ids"]
        assert any(item["id"] == step.id and item["contribution"] == step.result_json
                   for item in response.json()["items"])
        attempt = session.get(Attempt, step.result_json["attempt_id"])
        assert attempt.response_json == step.result_json
        value = {**step.result_json, "output": {**step.result_json["output"], "summary": changed_text}}
        step.result_json = attempt.response_json = value

    response = client.get(messages_url)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "saved_result_unavailable"
    assert changed_text not in response.text
    assert client.get(f"/api/runs/{run_id}/report").json() == report


def test_reassessed_report_has_its_own_integrity_receipt(client, application):
    run_id, original = _publish(client, application)
    url = f"/api/runs/{run_id}/assessments"
    view = client.get(url)
    assert view.status_code == 200
    target = next(item for item in view.json()["targets"] if item["target_type"] == "requirement")
    response = client.post(url, json=command(
        expected_run_version=view.json()["run_version"], result="unknown",
        attestation="Synthetic owner observation for the selected requirement.",
        **{key: target[key] for key in ("target_type", "option_id", "requirement_id", "target_hash", "reference_ids")},
    ))
    assert response.status_code == 201
    version = response.json()["report_version"]
    assert version == original["version"] + 1
    updated = client.get(f"/api/runs/{run_id}/reports/{version}")
    assert updated.status_code == 200
    assert updated.json()["evidence_assessments"]

    with application.state.session_factory.begin() as session:
        row = session.get(ReportVersion, updated.json()["id"])
        event = session.scalar(select(Event).where(
            Event.run_id == run_id, Event.sequence == row.event_cutoff,
        ))
        assert event.event_type == "report.reassessed"
        row.content = {**row.content, "next_action": "Synthetic altered reassessment text"}

    assert client.get(f"/api/runs/{run_id}/reports/{version}").status_code == 503
    assert client.get(f"/api/runs/{run_id}/reports/{original['version']}").json() == original
