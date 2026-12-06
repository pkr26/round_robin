"""Evidence-integrity partials remain readable without weakening journal checks."""

from copy import deepcopy
from dataclasses import replace

import pytest
from sqlalchemy import select

from backend.tests.test_api import application, client, command
from backend.tests.test_audit_backlog_initial import _pending_audit
from backend.tests.test_orchestration import drain, seed
from round_robin.api.auth import require_owner
from round_robin.database.models import Attempt, EvidenceRecord, ExportRecord, ReportVersion, Run
from round_robin.dispatcher import service
from round_robin.fixtures import sample_brief
from round_robin.providers.base import validate_output
from round_robin.providers.simulated import SimulatedProvider
from round_robin.reports.read_adapters import UnreadableReport, read_runtime_report
from round_robin.schemas.contributions import DiscussionObjection
from round_robin.schemas.runtime import RuntimeDecisionReport
from round_robin.worker import tasks


EVIDENCE_MARKER = "Stored evidence could not be validated and is unavailable in this report."
UNASSESSED_MARKER = "Saved contribution and issue details were not assessed for this partial report."


def _report_with_requirement_objection(application, severity, *, corrupt=True):
    application.dependency_overrides[require_owner] = lambda: "owner_test"
    factory = application.state.session_factory
    run_id = seed(factory, brief=sample_brief(horizon=37))
    cited, corrupted = [], []

    class Adapter(SimulatedProvider):
        def generate(self, request):
            result = super().generate(request)
            if request.stage == "proposal" and self.provider == "google":
                if not cited:
                    cited.append(request.evidence[-1]["id"])
                objection = DiscussionObjection(alias="new_objection_8", severity=severity,
                    concern="Confirm operational capacity against the recorded requirement.",
                    requirement_id=request.brief["hard_requirements"][0]["id"], reference_ids=cited)
                output = result.output.model_copy(update={"objections": [objection],
                    "summary": "Confirm capacity against the recorded requirement."})
                validate_output(output, request)
                result = replace(result, output=output)
            if corrupt and request.stage == "audit":
                with factory.begin() as session:
                    row = next(item for item in session.scalars(select(EvidenceRecord).where(
                        EvidenceRecord.run_id == run_id)) if item.id not in cited)
                    row.sha256 = "b" * 64 if row.sha256 != "b" * 64 else "c" * 64
                    corrupted.append(row.id)
            return result

    registry = {name: Adapter(name) for name in ("google", "openai", "anthropic")}
    audit_id = _pending_audit(factory, run_id, registry)
    with factory() as session:
        issues = session.get(Run, run_id).configuration["discussion_issues"]
        assert any(item["severity"] == severity and item["requirement_id"] == "requirement_budget"
                   and item["reference_ids"] == cited for item in issues), (issues, cited)
    assert tasks.execute_step(audit_id, session_factory=factory, adapter_registry=registry)["status"] == "persisted"
    drain(factory, registry)
    service.reconcile_once(session_factory=factory)
    with factory() as session:
        run = session.get(Run, run_id)
        row = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one()
        content = deepcopy(row.content)
        RuntimeDecisionReport.model_validate(content, context={"run_id": run_id})
        assert run.status == "completed_with_limitations"
        if corrupt:
            assert run.stop_reason == "evidence_integrity_failed"
            assert corrupted and corrupted[0] not in cited
            assert content["issues"] == [] and content["evidence_ids"] == [] and content["claim_ids"] == []
            assert EVIDENCE_MARKER in content["main_reasons"] and UNASSESSED_MARKER in content["main_reasons"]
        else:
            assert run.stop_reason != "evidence_integrity_failed" and content["issues"]
        assert not run.configuration.get("report_publication_blocked")
        attempts = [(item.id, item.status, item.completed_at) for item in session.scalars(
            select(Attempt).where(Attempt.run_id == run_id).order_by(Attempt.id))]
        return run_id, row.id, content, attempts, cited[0]


@pytest.mark.parametrize("severity", ["minor", "material"])
@pytest.mark.parametrize("consumer", ["reader", "api", "exports"])
def test_evidence_integrity_partial_is_readable_through_each_consumer(application, client, severity, consumer):
    run_id, report_id, content, attempts, _ = _report_with_requirement_objection(application, severity)
    factory = application.state.session_factory
    if consumer == "reader":
        with factory() as session:
            row = session.get(ReportVersion, report_id)
            assert read_runtime_report(session, row) == content
    elif consumer == "api":
        for suffix in ("report", f"reports/{content['version']}", "snapshot"):
            response = client.get(f"/api/runs/{run_id}/{suffix}")
            assert response.status_code == 200, response.text
            payload = response.json()["report"] if suffix == "snapshot" else response.json()
            assert payload == content
            if suffix == "snapshot":
                assert response.json()["evidence"] is None
    else:
        for format in ("json", "markdown", "pdf"):
            response = client.post(f"/api/runs/{run_id}/exports", json=command(report_id=report_id, format=format))
            assert response.status_code == 200, response.text
            exported = response.json()
            assert exported["status"] == "ready" and exported["report_version"] == content["version"]
            downloaded = client.get(exported["download_url"])
            assert downloaded.status_code == 200 and downloaded.content
            if format == "json":
                assert downloaded.json() == content
            elif format == "markdown":
                assert EVIDENCE_MARKER in downloaded.text.replace("\\.", ".")
            else:
                assert downloaded.content.startswith(b"%PDF-")
    with factory() as session:
        assert session.get(ReportVersion, report_id).content == content
        assert [(item.id, item.status, item.completed_at) for item in session.scalars(
            select(Attempt).where(Attempt.run_id == run_id).order_by(Attempt.id))] == attempts


@pytest.mark.parametrize("tamper", ["ordinary_stop_reason", "missing_evidence_marker", "missing_unassessed_marker", "evidence_reference"])
def test_limited_redaction_exception_requires_its_exact_integrity_shape(application, client, tamper):
    run_id, report_id, content, _, valid_evidence = _report_with_requirement_objection(application, "material")
    forged = deepcopy(content)
    if tamper == "ordinary_stop_reason":
        forged["stop_reason"] = "independent_audit_incomplete_or_negative"
    elif tamper == "missing_evidence_marker":
        forged["main_reasons"].remove(EVIDENCE_MARKER)
    elif tamper == "missing_unassessed_marker":
        forged["main_reasons"].remove(UNASSESSED_MARKER)
    else:
        forged["evidence_ids"] = [valid_evidence]
    RuntimeDecisionReport.model_validate(forged, context={"run_id": run_id})
    factory = application.state.session_factory
    with factory.begin() as session:
        row = session.get(ReportVersion, report_id)
        row.content = forged
    with factory() as session:
        with pytest.raises(UnreadableReport):
            read_runtime_report(session, session.get(ReportVersion, report_id))
    response = client.get(f"/api/runs/{run_id}/report")
    assert response.status_code == 503, response.text
    response = client.post(f"/api/runs/{run_id}/exports", json=command(report_id=report_id, format="json"))
    assert response.status_code == 409 and response.json()["error"]["code"] == "report_invalid"
    with factory() as session:
        assert session.scalar(select(ExportRecord.id).where(ExportRecord.run_id == run_id)) is None


def test_ordinary_limited_report_still_rejects_omitted_journal_obligations(application, client):
    run_id, report_id, content, _, _ = _report_with_requirement_objection(application, "material", corrupt=False)
    factory = application.state.session_factory
    with factory() as session:
        assert read_runtime_report(session, session.get(ReportVersion, report_id)) == content
    content["issues"] = []
    RuntimeDecisionReport.model_validate(content, context={"run_id": run_id})
    with factory.begin() as session:
        session.get(ReportVersion, report_id).content = content
    with factory() as session:
        with pytest.raises(UnreadableReport):
            read_runtime_report(session, session.get(ReportVersion, report_id))
    response = client.get(f"/api/runs/{run_id}/report")
    assert response.status_code == 503, response.text
