"""Policy and provenance checks on disposable records and synthetic transports."""

from dataclasses import replace
from datetime import timedelta
from html import unescape
from io import BytesIO
import json
from uuid import uuid4

from fastapi.testclient import TestClient
from pypdf import PdfReader
import pytest
from sqlalchemy import select

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import application, client, command, create, start
from backend.tests.test_audit_backup_behavior import _backup
from backend.tests.test_audit_saved_report_behavior import _publish
from backend.tests.test_exhaustive_evidence_reuse import parent, preflight as reuse_preflight, start as reuse_start
from backend.tests.test_operations import prepared
from backend.tests.test_orchestration import drain, elapse_retry_wait, factory, seed
from round_robin.database.models import Attempt, BudgetOperation, Command, Run, Step, utcnow
from round_robin.dispatcher.service import reconcile_once
from round_robin.operations import recovery
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.fixtures import sample_brief
from round_robin.providers.base import IntakeChange, validate_output
from round_robin.providers.simulated import SimulatedProvider
from round_robin.reports.exports import render_saved_report
from round_robin.research.reuse import persist_claims
from round_robin.worker.tasks import execute_step


VENDORS = ("openai", "anthropic", "google")


def _get_pending(factory, run_id, stage):
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
        return session.scalars(select(Step).where(
            Step.run_id == run_id, Step.stage == stage, Step.status == "pending",
        ).order_by(Step.id)).all()


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="security-1")
def test_security_1(client, application):
    original = sample_brief().model_dump(mode="json")
    original["options"] = original["options"][:2]
    original["deadline"] = None
    for option in original["options"]:
        option["cost_components"] = option["cost_components"][:1]
    meeting = create(client, original)
    commenced = start(client, meeting)
    assert commenced.status_code == 202
    run_id = commenced.json()["id"]
    new_price = "1137"
    proposed = json.loads(json.dumps(meeting["draft"]))
    proposed["options"][0]["cost_components"][0]["amount"] = new_price
    observed = []

    class CostsForConfirmation(SimulatedProvider):
        def generate(self, request):
            result = super().generate(request)
            if request.stage != "intake":
                return result
            source = next(item for item in request.evidence if item.get("original_alias") == "passage_offer_a")
            change = IntakeChange(
                field="options", proposed_value_json=json.dumps(proposed["options"]),
                reason="Please confirm this proposed installation quote adjustment.", reference_ids=[source["id"]],
            )
            observed.append((request.step_id, source["id"]))
            output = result.output.model_copy(update={"proposed_changes": [change]})
            return replace(result, output=validate_output(output, request), raw_text=output.model_dump_json())

    sessions = application.state.session_factory
    pending = _get_pending(sessions, run_id, "intake")
    intake, = pending
    registry = {name: CostsForConfirmation(name) for name in VENDORS}
    assert execute_step(intake.id, session_factory=sessions, adapter_registry=registry)["status"] == "persisted"
    assert len(observed) == 1
    before = client.get(f"/api/runs/{run_id}/snapshot")
    assert before.status_code == 200
    assert before.json()["run"]["status"] == "awaiting_input"
    offered, = before.json()["proposed_changes"]
    assert offered["reference_ids"] == [observed[0][1]]
    assert json.loads(offered["proposed_value_json"]) == proposed["options"]
    assert before.json()["brief"]["options"][0]["cost_components"][0]["amount"] != new_price

    confirmed = client.post(f"/api/runs/{run_id}/clarifications", json=command(
        expected_run_version=before.json()["run"]["version"], brief=proposed,
    ))
    assert confirmed.status_code == 200, confirmed.text
    drain(sessions, registry)
    after = client.get(f"/api/runs/{run_id}/snapshot")
    assert after.status_code == 200 and after.json()["report"]
    passage = next(
        row for row in after.json()["evidence"] if row.get("original_alias") == "passage_offer_a"
    )
    assert any(item["component"]["amount"] == new_price for item in json.loads(passage["text"]))
    provenance = after.json().get("accepted_intake_suggestions", [])
    if passage.get("origin") == "user_supplied" and not provenance and not passage.get("intake_suggestion"):
        raise AuditBehaviorFailure(
            "security-1", "Confirming a benign model suggestion removed its author and source provenance",
        )
    origin = json.dumps(provenance or passage)
    assert observed[0][0] in origin and observed[0][1] in origin


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="security-4")
def test_security_4(client, application):
    _, report = _publish(client, application)
    synthetic_title = "Calibration schedule from a public supplier"
    source_url = "https://suppliers.example.invalid/calibration-schedule"
    source = {
        "id": "evidence_public_synthetic", "origin": "retrieved", "verification_status": "not_checked",
        "source_title": synthetic_title, "url": source_url, "locator": "Appendix B",
        "text": "The synthetic source uses a three-day maintenance window.", "sha256": "a" * 64,
    }
    markdown, _ = render_saved_report(report, "markdown", title="Original calibration comparison", sources=[source])
    pdf, _ = render_saved_report(report, "pdf", title="Original calibration comparison", sources=[source])
    texts = [
        unescape(markdown.decode()).replace("\\.", ".").replace("\\-", "-"),
        " ".join(" ".join(page.extract_text().split()) for page in PdfReader(BytesIO(pdf)).pages),
    ]
    assert all(synthetic_title in output and "three" in output for output in texts)
    if all("suppliers.example.invalid" not in output for output in texts):
        raise AuditBehaviorFailure(
            "security-4", "The exported credit used the page title while omitting all source URL and domain information",
        )
    assert all(source_url in output for output in texts)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="gap-flagged-lows-1")
def test_gap_flagged_lows_1(parent):
    app, _, previous, _, selections, evidence, _, _ = parent
    recommendation = "Prior review favored the calibration vendor with on-site support."
    sessions = app.state.session_factory
    with sessions.begin() as session:
        run = session.get(Run, previous["id"])
        proposal = Step(id="step_prior_recommendation", run_id=run.id, stage="proposal",
                        role_slot_id="recommendation", status="succeeded", provider="google")
        session.add(proposal)
        session.flush()
        prior, = persist_claims(session, run, proposal, {"claims": [{
            "alias": "new_claim_2", "proposition": recommendation, "kind": "recommendation",
            "evidence_status": "not_checked", "reference_ids": [evidence["id"]],
        }]}, {evidence["id"]})["claims"]
        prior_selection = {"id": prior["id"], "kind": "claim", "version": prior["version"], "sha256": prior["sha256"]}

    with TestClient(app) as client:
        quoted = reuse_preflight(client, parent, [*selections, prior_selection])
        if quoted.status_code in {409, 422}:
            assert "recommendation" in quoted.text.lower()
            return
        assert quoted.status_code == 200
        started, _ = reuse_start(client, parent, quoted.json())
        assert started.status_code == 202, started.text
        child_id = started.json()["id"]

    proposals = []

    class ObserveOpenings(SimulatedProvider):
        def generate(self, request):
            if request.run_id == child_id and request.stage == "proposal":
                proposals.append(request.packet())
            return super().generate(request)

    drain(sessions, {name: ObserveOpenings(name) for name in VENDORS})
    assert len(proposals) == 3 and all(not packet["peer_outputs"] for packet in proposals)
    assert all(any(claim["kind"] == "fact" for claim in packet["claims"]) for packet in proposals)
    if all(recommendation in json.dumps(packet["claims"]) for packet in proposals):
        raise AuditBehaviorFailure(
            "gap-flagged-lows-1", "Every supposedly independent opening received the prior meeting's recommendation",
        )
    assert all(recommendation not in json.dumps(packet["claims"]) for packet in proposals)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="gap-flagged-lows-2")
def test_gap_flagged_lows_2(application, client, tmp_path, monkeypatch):
    initial = create(client)
    control = tmp_path / "control_snapshot"
    assert _backup(application, control)["status"] == "backup_saved"
    settled = tmp_path / "settled_snapshot"
    assert _backup(application, settled)["status"] == "backup_saved"
    limit = (settled / "snapshot.json").stat().st_size + 128
    monkeypatch.setattr(recovery, "MAX_SNAPSHOT_BYTES", limit)
    assert _backup(application, tmp_path / "small_healthy_snapshot")["status"] == "backup_saved"
    sessions = application.state.session_factory
    # Cover a migrated disposal backlog as stored records. No HTTP load is generated.
    with sessions.begin() as session:
        session.add_all([
            Command(owner_id="owner_local", command_id=str(uuid4()), command_type="abandoned",
                    body_hash="0" * 64, result={}, status_code=410, gone=True)
            for _ in range(3)
        ])
    try:
        result = _backup(application, tmp_path / "valid_backlog_snapshot")
    except recovery.OperationError as error:
        assert "restoration size" in str(error)
    else:
        assert result["status"] in {"backup_saved", "backup_skipped", "backup_too_large"}
    healthy = client.get("/ready")
    retained = client.get(f"/api/meetings/{initial['id']}")
    assert retained.status_code == 200
    attempt = client.post("/api/meetings", json=command(brief=initial["draft"]))
    if (healthy.status_code == 503 and healthy.json()["reason"] == "durability_compromised"
            and attempt.status_code == 503 and attempt.json()["error"]["code"] == "durability_compromised"):
        raise AuditBehaviorFailure(
            "gap-flagged-lows-2", "Older abandonment receipts crossing a synthetic snapshot cap closed deployment writes",
        )
    assert healthy.status_code == 200 and attempt.status_code == 201


def _lost_after_authorization(factory, pending):
    started = []

    class WorkerExit(SimulatedProvider):
        def generate(self, request):
            started.append(request.step_id)
            raise SystemExit("synthetic process loss after authorization")

    for step in pending:
        elapse_retry_wait(factory, step.id)
        with pytest.raises(SystemExit, match="synthetic process loss"):
            execute_step(step.id, session_factory=factory, adapter_registry={step.provider: WorkerExit(step.provider)})
    assert started == [step.id for step in pending]
    with factory.begin() as session:
        records = session.scalars(select(Attempt).where(Attempt.step_id.in_(started))).all()
        assert len(records) == len(started) and all(attempt.status == "authorized" for attempt in records)
        for step in pending:
            session.get(Step, step.id).lease_expires_at = utcnow() - timedelta(seconds=2)
        attempts = {attempt.id for attempt in records}
    reconcile_once(session_factory=factory)
    with factory() as session:
        for attempt_id in attempts:
            record = session.get(Attempt, attempt_id)
            assert record.status == "unknown" and session.get(BudgetOperation, attempt_id).status == "unknown"
    return attempts


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="worker-dispatch-7")
def test_worker_dispatch_7(factory):
    run_id = seed(factory)
    intake = _get_pending(factory, run_id, "intake")
    assert len(intake) == 1
    lost = _lost_after_authorization(factory, intake)
    drain(factory)
    with factory() as session:
        run = session.get(Run, run_id)
        step = session.get(Step, intake[0].id)
        observed = {item.id for item in session.scalars(select(Attempt).where(Attempt.run_id == run_id))}
        if (run.status == "failed" and run.stop_reason == "intake_unavailable"
                and step.error_code == "worker_lost_after_authorization" and observed == lost):
            raise AuditBehaviorFailure(
                "worker-dispatch-7", "Losing the first intake executor ended the meeting without a fresh, separately authorized attempt",
            )
        assert run.status == "completed" and lost < observed


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="gap-flagged-lows-3")
def test_gap_flagged_lows_3(factory):
    run_id = seed(factory)
    intake, = _get_pending(factory, run_id, "intake")
    assert execute_step(intake.id, session_factory=factory)["status"] == "persisted"
    proposals = _get_pending(factory, run_id, "proposal")
    assert len(proposals) == 3
    retained = proposals[0]
    assert execute_step(retained.id, session_factory=factory)["status"] == "persisted"
    lost = _lost_after_authorization(factory, proposals[1:])
    drain(factory)

    with factory() as session:
        saved = session.get(Run, run_id)
        assert all(session.get(Attempt, attempt_id).status == "unknown" for attempt_id in lost)
        if saved.status in {"failed", "completed_with_limitations"} and saved.stop_reason == "insufficient_independent_proposals":
            assert session.get(Step, retained.id).status == "succeeded"
            raise AuditBehaviorFailure(
                "gap-flagged-lows-3", "Two interrupted proposal workers lost quorum without offering a newly reserved recovery call",
            )
        assert saved.status == "completed"
