import base64
from dataclasses import replace
from datetime import timedelta
import errno
from io import BytesIO
from uuid import uuid4

import httpx
from PIL import Image
from pydantic import ValidationError
import pytest
from sqlalchemy import select, text

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import create as create_meeting, start
from backend.tests.test_artifacts_api import artifacts
from backend.tests.test_orchestration import drain, elapse_retry_wait, factory, seed
from backend.tests.test_visual import visual_app
from backend.tests.test_visual_review_regressions import configure, create, execute, prepare
from round_robin.database.models import Attempt, ReportVersion, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.dispatcher import service
from round_robin.orchestration import controller
from round_robin.orchestration.admission import lock_work_run
from round_robin.providers.images import HTTPImageProvider
from round_robin.providers.simulated import SimulatedProvider
from round_robin.reports.read_adapters import read_runtime_report
from round_robin.reports.storage import ArtifactStore
from round_robin.schemas.contributions import DiscussionObjection
from round_robin.worker.tasks import execute_step


def _pending_audit(factory, run_id, registry=None):
    for _ in range(12):
        with factory.begin() as session:
            controller.advance_run(session, lock_work_run(session, run_id))
            pending = list(session.scalars(select(Step).where(Step.run_id == run_id, Step.status == "pending")))
        for step in pending:
            if step.stage == "audit":
                return step.id
            elapse_retry_wait(factory, step.id)
            result = execute_step(step.id, session_factory=factory, adapter_registry=registry)
            assert result["status"] == "persisted"
    pytest.fail("A healthy simulated run did not reach the audit stage")


@pytest.mark.audit_case("complexity-metrics-1")
def test_complexity_metrics_1(factory, monkeypatch):
    impaired = seed(factory, suffix="impaired")
    audit_id = _pending_audit(factory, impaired)
    build_report = controller.build_report

    class RejectedReport(ValueError):
        pass

    def reject_one_report(run, *args, **kwargs):
        if run.id == impaired:
            raise RejectedReport("synthetic publication error")
        return build_report(run, *args, **kwargs)

    monkeypatch.setattr(controller, "build_report", reject_one_report)
    worker_error = False
    try:
        execute_step(audit_id, session_factory=factory)
    except RejectedReport:
        worker_error = True

    healthy = seed(factory, suffix="healthy")
    with factory.begin() as session:
        step = session.get(Step, audit_id)
        if step.lease_expires_at:
            step.lease_expires_at = utcnow() - timedelta(seconds=1)
    try:
        service.reconcile_once(session_factory=factory)
    except RejectedReport:
        raise AuditBehaviorFailure("complexity-metrics-1", "One rejected report stopped reconciliation for all meetings") from None

    drain(factory)
    with factory() as session:
        assert session.get(Run, healthy).status == "completed"
        receipt = session.scalar(select(Attempt).where(Attempt.step_id == audit_id))
        if worker_error or receipt is None or receipt.completed_at is None:
            raise AuditBehaviorFailure("complexity-metrics-1", "Report publication undid the completed audit receipt")


@pytest.mark.audit_case("claims-discussion-6")
def test_claims_discussion_6(factory):
    run_id = seed(factory)
    cited = []
    corrupted = []

    class EvidenceFault(SimulatedProvider):
        def generate(self, request):
            result = super().generate(request)
            if request.stage == "proposal" and self.provider == "google":
                cited.append(request.evidence[0]["id"])
                objection = DiscussionObjection(
                    alias="new_objection_1", severity="minor",
                    concern="Confirm the cited delivery terms before choosing.", reference_ids=cited,
                )
                result = replace(result, output=result.output.model_copy(update={"objections": [objection]}))
            elif request.stage == "audit":
                target = next(item["id"] for item in request.evidence if item["id"] not in cited)
                with factory.begin() as session:
                    update = session.execute(text("UPDATE evidence SET content=:content WHERE id=:id"),
                                             {"content": '{"unreadable":', "id": target})
                    assert update.rowcount == 1
                corrupted.append(target)
            return result

    registry = {name: EvidenceFault(name) for name in ("openai", "anthropic", "google")}
    audit_id = _pending_audit(factory, run_id, registry)
    assert len(cited) == 1
    try:
        execute_step(audit_id, session_factory=factory, adapter_registry=registry)
    except ValidationError as error:
        assert corrupted and corrupted[0] != cited[0]
        if any("Discussion issue is outside the report contribution/reference scope" in item["msg"]
               for item in error.errors()):
            raise AuditBehaviorFailure("claims-discussion-6", "Unreadable unrelated evidence left an invalid objection in the report") from None
        raise

    service.reconcile_once(session_factory=factory)
    with factory() as session:
        report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id))
        assert corrupted and corrupted[0] != cited[0]
        assert report is not None
        assert report.content["stop_reason"] == "evidence_integrity_failed"
        assert report.content["readiness"] != "ready_to_choose"
        assert read_runtime_report(session, report)["stop_reason"] == "evidence_integrity_failed"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="concurrency-durability-1")
def test_concurrency_durability_1(factory):
    run_id = seed(factory)
    with factory.begin() as session:
        controller.advance_run(session, lock_work_run(session, run_id))
        step = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "intake"))
        step_id = step.id
        owner = session.get(Run, run_id).owner_id
    sends = []

    class PauseAfterSend(SimulatedProvider):
        def generate(self, request):
            sends.append(request.stage)
            result = super().generate(request)
            with factory.begin() as session:
                deployment, _ = lock_policies(session, owner)
                deployment.metadata_json = {**deployment.metadata_json, "dispatch_locked": True}
            return result

    execute_step(step_id, session_factory=factory, adapter_registry={"openai": PauseAfterSend("openai")})
    assert sends == ["intake"]
    with factory.begin() as session:
        receipt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
        assert receipt.completed_at is not None
        deployment, _ = lock_policies(session, owner)
        deployment.metadata_json = {**deployment.metadata_json, "dispatch_locked": False}
        step = session.get(Step, step_id)
        if step.lease_expires_at:
            step.lease_expires_at = utcnow() - timedelta(seconds=1)
        session.get(Run, run_id).active_started_at = utcnow() - timedelta(minutes=12)

    waiting = seed(factory, suffix="waiting")
    service.reconcile_once(session_factory=factory)
    with factory() as session:
        if session.get(Run, run_id).status == "running":
            raise AuditBehaviorFailure("concurrency-durability-1", "Settled in-flight receipt left the run occupying its slot past deadline")
    drain(factory)
    with factory() as session:
        assert session.get(Run, waiting).status == "completed"
        assert len(list(session.scalars(select(Attempt).where(Attempt.step_id == step_id)))) == 1


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="budget-admission-2")
def test_budget_admission_2(visual_app, monkeypatch, tmp_path):
    app, client, meeting, _ = visual_app
    configuration = configure(app, monkeypatch, tmp_path)

    def run_text_meeting():
        response = start(client, create_meeting(client))
        assert response.status_code in {200, 201, 202}
        drain(app.state.session_factory)
        with app.state.session_factory() as session:
            run = session.get(Run, response.json()["id"])
            return run.status, run.stop_reason

    assert run_text_meeting() == ("completed", "protocol_complete")
    design = create(client, meeting)
    quote = prepare(client, design, "generate")
    assert quote["blockers"] == []
    queued = client.post(f"/api/design-sessions/{design['id']}/improvements", json={
        "command_id": str(uuid4()), "expected_revision": design["revision"],
        "preflight_id": quote["id"], "intent": "Use the frozen brief",
    })
    assert queued.status_code == 202
    sent = []
    png = BytesIO()
    Image.new("RGB", (1024, 1024), "green").save(png, format="PNG")

    def delete_during_generation(request):
        sent.append(request.method)
        response = client.request("DELETE", f"/api/meetings/{meeting['id']}", json={"command_id": str(uuid4())})
        assert response.status_code == 200
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png.getvalue()).decode()}]})

    adapter = HTTPImageProvider("openai", configuration, api_key="synthetic",
                                transport=httpx.MockTransport(delete_during_generation))
    execute(app, queued.json()["accepted_operation_ids"][0], "openai", adapter)
    assert sent == ["POST"]

    app.state.identity_provider = lambda request: "owner_unrelated"
    status, reason = run_text_meeting()
    if reason == "insufficient_independent_proposals":
        raise AuditBehaviorFailure("budget-admission-2", "Deleting the generating design prevented a separate owner's text meeting")
    assert (status, reason) == ("completed", "protocol_complete")


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="docs-eng-failure-ops-2")
def test_docs_eng_failure_ops_2(artifacts, monkeypatch):
    _, client, _, run_id, report = artifacts
    assert client.get("/ready").status_code == 200

    def fail_write(*args, **kwargs):
        raise OSError(errno.EMFILE, "synthetic file-descriptor exhaustion")

    with monkeypatch.context() as patch:
        patch.setattr(ArtifactStore, "put", fail_write)
        result = client.post(f"/api/runs/{run_id}/exports", json={
            "command_id": str(uuid4()), "report_id": report["id"], "format": "json",
        })
    assert result.status_code == 200
    assert result.json()["status"] == "failed"
    assert result.json()["download_url"] is None
    ready = client.get("/ready")
    if ready.status_code == 503 and ready.json().get("reason") == "durability_compromised":
        raise AuditBehaviorFailure("docs-eng-failure-ops-2", "A single export exhausting descriptors blocked the deployment")
    assert ready.status_code == 200
    assert client.get(f"/api/runs/{run_id}/report").json() == report
    retried = client.post(f"/api/runs/{run_id}/exports", json={
        "command_id": str(uuid4()), "report_id": report["id"], "format": "json",
    })
    assert retried.status_code == 200
    assert retried.json()["status"] == "ready"
