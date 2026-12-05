"""Offline saved-report and export reproductions through the application API."""

from datetime import timedelta
from io import BytesIO
import json

import pytest
from pypdf import PdfReader
from sqlalchemy import select

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import application, client, command, create, start
from backend.tests.test_evidence_regressions import complete_brief
from backend.tests.test_orchestration import drain
from round_robin.database.models import EvidenceRecord, ReportVersion
from round_robin.reports import insights


def _publish(client, application, brief=None):
    if brief is None:
        brief = complete_brief().model_dump(mode="json")
    brief = {**brief, "deadline": None}
    response = start(client, create(client, brief))
    assert response.status_code == 202, response.text
    run_id = response.json()["id"]
    drain(application.state.session_factory)
    result = client.get(f"/api/runs/{run_id}/report")
    assert result.status_code == 200, result.text
    report = result.json()
    assert report["execution_status"] == "completed" and report["simulated"]
    return run_id, report


def _export(client, run_id, report, format):
    return client.post(f"/api/runs/{run_id}/exports", json=command(report_id=report["id"], format=format))


def _download(client, export_result):
    assert export_result.status_code == 200, export_result.text
    export = export_result.json()
    assert export["status"] == "ready" and export["download_url"], export
    saved = client.get(export["download_url"])
    assert saved.status_code == 200, saved.text
    return saved


def _pdf_text(content):
    return " ".join(" ".join(page.extract_text().split()) for page in PdfReader(BytesIO(content)).pages)


def _check_saved_report(client, run_id, report):
    unreadable = []
    for endpoint in ("report", f"reports/{report['version']}", "snapshot"):
        response = client.get(f"/api/runs/{run_id}/{endpoint}")
        if response.status_code == 503 and response.json().get("error", {}).get("code") == "saved_result_unavailable":
            unreadable.append(endpoint)
            continue
        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["report"] if endpoint == "snapshot" else body) == report
    export = _export(client, run_id, report, "markdown")
    if export.status_code == 409 and export.json().get("error", {}).get("code") == "report_invalid":
        unreadable.append("markdown export")
    else:
        assert _download(client, export).text.strip()
    return unreadable


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="exports-read-adapters-3")
def test_exports_read_adapters_3(client, application, monkeypatch):
    brief = complete_brief().model_dump(mode="json")
    brief["deadline"] = None
    brief["hard_requirements"] = [row for row in brief["hard_requirements"] if row["metric"] == "total_cost"]
    old_run_id, old_report = _publish(client, application, brief)
    control_run_id, control_report = _publish(client, application, {**brief, "options": brief["options"][:2]})
    assert not _check_saved_report(client, old_run_id, old_report)

    original_comparison = insights.cost_comparison

    def status_quo_as_baseline(required_ids, choices):
        contenders = [choice for choice in choices if choice["role"] != "status_quo"]
        return original_comparison(required_ids, contenders)

    required_ids = set(old_report["hard_requirement_ids"])
    choices = old_report["comparison"]
    assert status_quo_as_baseline(required_ids, choices) != original_comparison(required_ids, choices)
    monkeypatch.setattr(insights, "cost_comparison", status_quo_as_baseline)
    assert not _check_saved_report(client, control_run_id, control_report)
    unreadable = _check_saved_report(client, old_run_id, old_report)
    with application.state.session_factory() as session:
        row = session.get(ReportVersion, old_report["id"])
        assert row.content == old_report, "An upgraded reader must preserve saved bytes"
    if unreadable:
        raise AuditBehaviorFailure("exports-read-adapters-3", f"The new cost policy made these saved surfaces unreadable: {unreadable}")


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="persistence-schema-5")
def test_persistence_schema_5(client, application):
    run_id, report = _publish(client, application)
    assert not _check_saved_report(client, run_id, report)
    replacement = "Accept the first quote immediately"
    assert report["next_action"] != replacement
    # Model a faulty restore that changes the saved display text without changing its recorded publication.
    with application.state.session_factory.begin() as session:
        row = session.get(ReportVersion, report["id"])
        row.content = {**row.content, "next_action": replacement}

    revealed = []
    result = client.get(f"/api/runs/{run_id}/reports/{report['version']}")
    if result.status_code == 200 and result.json()["next_action"] == replacement:
        revealed.append("saved report")
    else:
        assert result.status_code == 503 and result.json()["error"]["code"] == "saved_result_unavailable", result.text
        assert replacement not in result.text
    export = _export(client, run_id, report, "markdown")
    if export.status_code == 200 and replacement in _download(client, export).text:
        revealed.append("markdown export")
    else:
        assert export.status_code == 409 and export.json()["error"]["code"] == "report_invalid", export.text
        assert replacement not in export.text
    if revealed:
        raise AuditBehaviorFailure("persistence-schema-5", f"Altered saved text was returned as an original result: {revealed}")


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="exports-read-adapters-4")
def test_exports_read_adapters_4(client, application):
    run_id, report = _publish(client, application, complete_brief().model_dump(mode="json"))
    assert report["evidence_ids"] and not _check_saved_report(client, run_id, report)
    # Model evidence and publication timestamps coming from clocks with a small skew.
    with application.state.session_factory.begin() as session:
        row = session.get(ReportVersion, report["id"])
        committed_evidence = session.scalars(select(EvidenceRecord).where(
            EvidenceRecord.run_id == run_id, EvidenceRecord.id.in_(report["evidence_ids"]),
        )).all()
        latest_evidence = max(item.created_at for item in committed_evidence)
        assert row.created_at >= latest_evidence
        row.created_at = latest_evidence - timedelta(milliseconds=900)
    unreadable = _check_saved_report(client, run_id, report)
    if unreadable:
        raise AuditBehaviorFailure("exports-read-adapters-4", f"Earlier publication timestamp made scoped evidence unreadable: {unreadable}")


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="exports-read-adapters-1")
def test_exports_read_adapters_1(client, application):
    latin_id, latin_report = _publish(client, application)
    assert _download(client, _export(client, latin_id, latin_report, "pdf")).content.startswith(b"%PDF")

    label = "Dřevostavby Šťastný s.r.o."
    brief = complete_brief().model_dump(mode="json")
    brief["options"][0]["label"] = label
    run_id, report = _publish(client, application, brief)
    assert any(choice["label"] == label for choice in report["comparison"])
    assert "Dřevostavby Šťastný" in _download(client, _export(client, run_id, report, "markdown")).text
    export = _export(client, run_id, report, "pdf")
    assert export.status_code == 200, export.text
    if export.json()["status"] == "failed" and export.json()["error"] == "pdf_font_unsupported":
        raise AuditBehaviorFailure("exports-read-adapters-1", "A Czech supplier name prevented the saved report PDF from rendering")
    pdf = _download(client, export)
    assert label in _pdf_text(pdf.content)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="exports-read-adapters-2")
def test_exports_read_adapters_2(client, application):
    question = "Which supplier can keep the calibration workshop open"
    brief = {**complete_brief().model_dump(mode="json"), "question": question}
    run_id, report = _publish(client, application, brief)
    snapshot = client.get(f"/api/runs/{run_id}/snapshot")
    assert snapshot.status_code == 200 and snapshot.json()["brief"]["question"] == question
    assert report["comparison"]
    markdown = _download(client, _export(client, run_id, report, "markdown")).text
    pdf = _download(client, _export(client, run_id, report, "pdf")).content
    absent = [kind for kind, output in (("Markdown", markdown), ("PDF", _pdf_text(pdf))) if question not in output]
    if absent:
        raise AuditBehaviorFailure("exports-read-adapters-2", f"The export omitted the decision question: {absent}")


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="exports-read-adapters-5")
def test_exports_read_adapters_5(client, application):
    run_id, report = _publish(client, application)
    assert report["decision_insights"]["sensitivity"], "The saved report must have cost sensitivity information"
    markdown = _download(client, _export(client, run_id, report, "markdown")).text
    pdf = _download(client, _export(client, run_id, report, "pdf")).content
    outputs = {"Markdown": markdown, "PDF": _pdf_text(pdf)}
    assert all(report["comparison"][0]["label"] in document for document in outputs.values())
    raw_json = [name for name, document in outputs.items() if '"cost_frontier_option_ids":' in document]
    if raw_json:
        raise AuditBehaviorFailure("exports-read-adapters-5", f"Machine field names were printed as an owner-facing sensitivity assessment: {raw_json}")
    assert all("sensitivity" in document.lower() or "margin" in document.lower() for document in outputs.values())


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="exports-read-adapters-6")
def test_exports_read_adapters_6(client, application):
    label = "Calibrated Amber label system"
    brief = complete_brief().model_dump(mode="json")
    brief["options"][0]["label"] = label
    run_id, report = _publish(client, application, brief)
    sources = client.get(f"/api/runs/{run_id}/sources")
    assert sources.status_code == 200, sources.text
    matching = [source for source in sources.json()["items"] if label in source["text"]]
    assert matching and all(source["id"] in report["evidence_ids"] for source in matching)

    markdown = _download(client, _export(client, run_id, report, "markdown")).text
    assert all(source["sha256"] in markdown for source in matching), "The Markdown control must show the same saved sources"
    exported = _download(client, _export(client, run_id, report, "json")).json()
    serialized = json.dumps(exported, ensure_ascii=False)
    if exported == report and any(json.dumps(source["text"], ensure_ascii=False) not in serialized for source in matching):
        raise AuditBehaviorFailure("exports-read-adapters-6", "The JSON export omitted the exact passage shown in the Markdown export")
    assert all(json.dumps(source["text"], ensure_ascii=False) in serialized for source in matching)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="security-3")
def test_security_3(client, application):
    """A replayable command receipt should not copy other signed attestations."""
    from round_robin.database.models import Command

    run_id, _ = _publish(client, application)
    endpoint = f"/api/runs/{run_id}/assessments"
    view = client.get(endpoint)
    assert view.status_code == 200, view.text
    targets = [target for target in view.json()["targets"] if target["target_type"] == "requirement"]
    assert len(targets) >= 2
    earlier = "I checked the signed dimensional tolerance on the fixture drawing."
    receipts = []
    version = view.json()["run_version"]
    for target, note in zip(targets[:2], [earlier, "I checked the synthetic delivery confirmation."], strict=True):
        body = command(
            expected_run_version=version, result="unknown", attestation=note,
            **{key: target[key] for key in ("target_type", "option_id", "requirement_id", "target_hash", "reference_ids")},
        )
        response = client.post(endpoint, json=body)
        assert response.status_code == 201, response.text
        replay = client.post(endpoint, json=body)
        assert replay.status_code == 201 and replay.json() == response.json()
        version = response.json()["run_version"]
        with application.state.session_factory() as session:
            receipt = session.get(Command, ("owner_local", body["command_id"]))
            assert receipt is not None
            receipts.append(json.dumps(receipt.result))

    if earlier in receipts[0] and earlier in receipts[1]:
        raise AuditBehaviorFailure("security-3", "A later receipt stores the text of a separate earlier attestation")
    assert earlier not in receipts[1]
