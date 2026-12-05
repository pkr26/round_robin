"""A rejected report is local to its run and cannot undo accepted work."""

from dataclasses import replace
from datetime import timedelta
import json
from types import SimpleNamespace
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from backend.tests.test_audit_backlog_initial import _pending_audit
from backend.tests.test_orchestration import drain, factory, seed
from round_robin.database.models import Attempt, BudgetOperation, Event, ReportVersion, Run, Step, utcnow
from round_robin.dispatcher import service
from round_robin.orchestration import controller
from round_robin.providers.simulated import SimulatedProvider
from round_robin.research.claims import ClaimRejected
from round_robin.schemas.contributions import DiscussionObjection
from round_robin.worker import tasks


PRIVATE_SENTINEL = "private report input sentinel"


def _publication_error(kind):
    if kind == "validation":
        try:
            TypeAdapter(int).validate_python(PRIVATE_SENTINEL)
        except ValidationError as error:
            return error
    return {"value": ValueError, "runtime": RuntimeError, "domain": ClaimRejected}[kind](PRIVATE_SENTINEL)


@pytest.mark.parametrize("kind", ["value", "runtime", "validation", "domain"])
def test_rejected_report_keeps_receipt_and_other_meeting_progress(factory, monkeypatch, caplog, kind):
    impaired = seed(factory, suffix="rejected")
    audit_id = _pending_audit(factory, impaired)
    original = controller.build_report
    rejected = []
    error = _publication_error(kind)

    def reject_one(run, *args, **kwargs):
        if run.id == impaired:
            rejected.append(kwargs["stop_reason"])
            raise error
        return original(run, *args, **kwargs)

    monkeypatch.setattr(controller, "build_report", reject_one)
    with factory() as session:
        original_fence = session.get(Run, impaired).execution_fence
    outcome = tasks.execute_step(audit_id, session_factory=factory)
    assert outcome["status"] == "persisted"
    assert len(rejected) == 1
    assert rejected[0] != "invalid_frozen_inputs"

    with factory() as session:
        run = session.get(Run, impaired)
        step = session.get(Step, audit_id)
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == audit_id)).one()
        ledger = session.get(BudgetOperation, attempt.id)
        assert (run.status, run.stage, run.stop_reason) == ("failed", "finished", "report_publication_blocked")
        assert run.execution_fence > original_fence and run.active_started_at is None
        assert run.report_version == 0
        assert step.status == "succeeded" and step.result_json["output"]
        assert attempt.status == "succeeded" and attempt.completed_at is not None
        assert attempt.response_json and ledger.status == "settled"
        assert not run.configuration.get("saved_state_unavailable")
        events = list(session.scalars(select(Event).where(Event.run_id == impaired)))
        assert sum(item.event_type == "content.committed" and item.payload.get("step_id") == audit_id for item in events) == 1
        assert not any(item.event_type == "report.published" for item in events)
        assert PRIVATE_SENTINEL not in json.dumps([item.payload for item in events])
        stable = (run.version, run.execution_fence)

    healthy = seed(factory, suffix="healthy")
    for _ in range(3):
        service.reconcile_once(session_factory=factory)
        service.dispatch_once(session_factory=factory, sender=lambda *_: None)
    drain(factory)
    with factory() as session:
        assert session.get(Run, healthy).status == "completed"
        run = session.get(Run, impaired)
        assert (run.version, run.execution_fence) == stable
        assert len(list(session.scalars(select(Event.id).where(Event.run_id == impaired, Event.event_type == "run.report_publication_blocked")))) == 1
        assert session.scalar(select(ReportVersion.id).where(ReportVersion.run_id == impaired)) is None
    assert rejected and len(rejected) == 1
    assert PRIVATE_SENTINEL not in caplog.text


def test_failed_retry_publication_preserves_previous_immutable_report(factory, monkeypatch):
    from round_robin.api.events import retry
    from round_robin.configuration import Settings
    from round_robin.providers.base import ProviderFailure
    from round_robin.schemas.application import RetryStage

    class AuditUnavailableOnce(SimulatedProvider):
        unavailable = True

        def generate(self, request):
            if request.stage == "audit" and self.unavailable:
                self.unavailable = False
                raise ProviderFailure("provider_unavailable", retryable=False, may_have_sent=False)
            return super().generate(request)

    run_id = seed(factory)
    registry = {name: AuditUnavailableOnce(name) for name in ("openai", "anthropic", "google")}
    drain(factory, registry)
    with factory() as session:
        run = session.get(Run, run_id)
        assert run.status == "completed_with_limitations"
        old = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one()
        old_identity, old_content = old.id, old.content
        old_version, expected_version = run.report_version, run.version

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(settings=Settings())), state=SimpleNamespace())
    with factory() as session:
        retry(run_id, RetryStage(command_id=uuid4(), expected_run_version=expected_version, stage="audit"), request, owner="owner_test", session=session)

    def rejected(*_args, **_kwargs):
        raise ValueError(PRIVATE_SENTINEL)

    monkeypatch.setattr(controller, "build_report", rejected)
    drain(factory, registry)
    with factory() as session:
        run = session.get(Run, run_id)
        assert run.status == "failed" and run.stop_reason == "report_publication_blocked"
        assert run.report_version == old_version
        reports = list(session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)))
        assert len(reports) == 1 and reports[0].id == old_identity
        assert reports[0].content == old_content


def test_status_sensitive_publication_failure_is_not_retried_as_invalid_inputs(factory, monkeypatch):
    run_id = seed(factory)
    audit_id = _pending_audit(factory, run_id)
    original = controller.build_report
    calls = []

    def reject_only_original_status(run, *args, **kwargs):
        calls.append((run.status, kwargs["stop_reason"]))
        if kwargs["stop_reason"] == "protocol_complete":
            raise ValueError(PRIVATE_SENTINEL)
        return original(run, *args, **kwargs)

    monkeypatch.setattr(controller, "build_report", reject_only_original_status)
    tasks.execute_step(audit_id, session_factory=factory)
    with factory() as session:
        run = session.get(Run, run_id)
        assert run.stop_reason == "report_publication_blocked"
        assert not run.configuration.get("invalid_frozen_inputs")
        assert session.scalar(select(ReportVersion.id).where(ReportVersion.run_id == run_id)) is None
    assert calls == [("completed", "protocol_complete")]


@pytest.mark.parametrize("entrypoint", ["advance_task", "finalize_task"])
def test_cancellation_report_failure_retains_committed_cancellation(factory, monkeypatch, entrypoint):
    run_id = seed(factory)
    audit_id = _pending_audit(factory, run_id)
    with factory.begin() as session:
        run = session.get(Run, run_id)
        run.status, run.stop_reason = "cancel_requested", "user_cancellation"
        run.execution_fence += 1
        old_report_version = run.report_version
        contributions = {step.id: step.result_json for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.status == "succeeded"))}

    def reject(*_args, **_kwargs):
        raise RuntimeError(PRIVATE_SENTINEL)

    monkeypatch.setattr(controller, "build_report", reject)
    monkeypatch.setattr(tasks, "SessionLocal", factory)
    getattr(tasks, entrypoint)(run_id)
    with factory() as session:
        run = session.get(Run, run_id)
        assert run.status == "cancelled" and run.stop_reason == "user_cancellation"
        assert run.report_version == old_report_version
        assert session.scalar(select(ReportVersion.id).where(ReportVersion.run_id == run_id)) is None
        assert {identity: session.get(Step, identity).result_json for identity in contributions} == contributions
        assert session.get(Step, audit_id).result_json is None


@pytest.mark.parametrize("entrypoint", ["advance_task", "finalize_task"])
def test_database_publication_failure_is_unconfirmed_and_can_recover(factory, monkeypatch, entrypoint):
    run_id = seed(factory)
    _pending_audit(factory, run_id)
    original = controller.build_report

    def unavailable(*_args, **_kwargs):
        raise SQLAlchemyError(PRIVATE_SENTINEL)

    monkeypatch.setattr(controller, "build_report", unavailable)
    monkeypatch.setattr(tasks, "SessionLocal", factory)
    if entrypoint == "advance_task":
        # Complete the last stage without publishing so advancement reaches the
        # same publication boundary as explicit finalization.
        with factory.begin() as session:
            run = session.get(Run, run_id)
            run.active_started_at = utcnow() - timedelta(minutes=12)
    result = getattr(tasks, entrypoint)(run_id)
    assert result == {"status": "database_outcome_unconfirmed"}
    with factory() as session:
        run = session.get(Run, run_id)
        assert run.status == "running" and run.stop_reason is None
        assert run.report_version == 0
        assert session.scalar(select(ReportVersion.id).where(ReportVersion.run_id == run_id)) is None
    monkeypatch.setattr(controller, "build_report", original)
    tasks.finalize_task(run_id)
    with factory() as session:
        assert session.get(Run, run_id).report_version == 1


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit])
def test_publication_guard_does_not_swallow_process_interrupt(factory, monkeypatch, interrupt):
    run_id = seed(factory)
    audit_id = _pending_audit(factory, run_id)

    def interrupted(*_args, **_kwargs):
        raise interrupt()

    monkeypatch.setattr(controller, "build_report", interrupted)
    with pytest.raises(interrupt):
        tasks.execute_step(audit_id, session_factory=factory)
    with factory() as session:
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == audit_id)).one()
        assert attempt.completed_at is not None
        assert session.get(Step, audit_id).status == "succeeded"
        assert session.get(Run, run_id).stop_reason != "report_publication_blocked"


@pytest.mark.parametrize("failed_phase", ["reconcile", "dispatch", "image_reconcile", "image_dispatch"])
def test_dispatch_loop_isolates_each_ordinary_phase_failure(monkeypatch, caplog, failed_phase):
    from round_robin.operations import maintenance
    from round_robin.worker import image_tasks

    calls = []

    class StopAfterTwoTurns:
        turns = 0

        def is_set(self):
            return self.turns == 2

        def set(self):
            self.turns = 2

        def wait(self, _seconds):
            self.turns += 1

    stop = StopAfterTwoTurns()
    monkeypatch.setattr(service.threading, "Event", lambda: stop)
    monkeypatch.setattr(service.signal, "signal", lambda *_: None)
    monkeypatch.setattr(service.time, "monotonic", lambda: 100)
    monkeypatch.setattr(maintenance, "maintenance", lambda *_: None)

    def phase(name):
        def perform():
            calls.append(name)
            if name == failed_phase:
                raise RuntimeError(PRIVATE_SENTINEL)
        return perform

    monkeypatch.setattr(service, "reconcile_once", phase("reconcile"))
    monkeypatch.setattr(service, "dispatch_once", phase("dispatch"))
    monkeypatch.setattr(image_tasks, "reconcile_image_operations", phase("image_reconcile"))
    monkeypatch.setattr(image_tasks, "dispatch_pending_image_operations", phase("image_dispatch"))
    service.main()
    assert calls == ["reconcile", "dispatch", "image_reconcile", "image_dispatch"] * 2
    assert PRIVATE_SENTINEL not in caplog.text


@pytest.mark.parametrize("scope", ["cited", "option", "target"])
def test_unreferenced_bad_evidence_publishes_redacted_objection_report(factory, scope):
    run_id = seed(factory)
    referenced = []
    corrupted = []

    class UnrelatedEvidenceFault(SimulatedProvider):
        def generate(self, request):
            result = super().generate(request)
            if request.stage == "proposal" and self.provider == "anthropic":
                evidence_id = request.evidence[0]["id"]
                referenced.append(evidence_id)
                fields = {"reference_ids": [evidence_id]} if scope == "cited" else {"option_id": request.brief["options"][0]["id"]} if scope == "option" else {"target_reference_id": evidence_id}
                objection = DiscussionObjection(alias="new_objection_1", severity="minor", concern="Confirm this obligation.", **fields)
                result = replace(result, output=result.output.model_copy(update={"objections": [objection]}))
            elif request.stage == "audit":
                other = next(item["id"] for item in request.evidence if item["id"] not in referenced)
                with factory.begin() as session:
                    changed = session.execute(text("UPDATE evidence SET content=:content WHERE id=:id"), {"content": '{"private":', "id": other})
                    assert changed.rowcount == 1
                corrupted.append(other)
            return result

    registry = {name: UnrelatedEvidenceFault(name) for name in ("openai", "anthropic", "google")}
    audit_id = _pending_audit(factory, run_id, registry)
    outcome = tasks.execute_step(audit_id, session_factory=factory, adapter_registry=registry)
    assert outcome["status"] == "persisted" and corrupted and referenced
    assert corrupted[0] not in referenced
    with factory() as session:
        report = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one().content
        assert report["stop_reason"] == "evidence_integrity_failed"
        assert report["recommendation"] is None and report["readiness"] is None
        assert report["comparison"] == [] and report["calculations"] == []
        assert report["claim_ids"] == [] and report["evidence_ids"] == []
        assert report.get("discussion_issues", []) == []
        assert audit_id in report["contribution_ids"]
        assert "evidence" in report["readiness_unavailable_reason"].lower()
        assert "saved decision inputs cannot be validated" not in report["readiness_unavailable_reason"].lower()
