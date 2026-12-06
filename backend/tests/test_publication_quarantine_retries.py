"""Publication quarantine cannot be reopened through paid stage retries."""

from copy import deepcopy
from datetime import timedelta

import pytest
from sqlalchemy import select

from backend.tests.test_api import application, client, command
from backend.tests.test_orchestration import drain, seed
from round_robin.api.auth import require_owner
from round_robin.database import record_integrity
from round_robin.database.models import Attempt, BudgetOperation, Command, Event, ReportVersion, Run, Step, utcnow
from round_robin.dispatcher import service
from round_robin.orchestration import controller
from round_robin.providers.base import ProviderFailure
from round_robin.providers.simulated import SimulatedProvider


PRIVATE = "private publication retry regression input"


def _registry(failed_stage):
    class UnavailableOnce(SimulatedProvider):
        unavailable = True

        def generate(self, request):
            if request.stage == failed_stage and self.unavailable:
                self.unavailable = False
                raise ProviderFailure("provider_unavailable", retryable=False, may_have_sent=False)
            return super().generate(request)

    return {name: UnavailableOnce(name) for name in ("openai", "anthropic", "google")}


def _reject_publication(monkeypatch, run_id, failure_point):
    if failure_point == "builder":
        original = controller.build_report

        def reject(run, *args, **kwargs):
            if run.id == run_id:
                raise ValueError(PRIVATE)
            return original(run, *args, **kwargs)

        monkeypatch.setattr(controller, "build_report", reject)
    else:
        original = record_integrity.append_event

        def reject(session, run, kind, payload):
            if run.id == run_id and kind == "report.published":
                raise LookupError(PRIVATE)
            return original(session, run, kind, payload)

        monkeypatch.setattr(record_integrity, "append_event", reject)


def _saved_state(factory, run_id):
    with factory() as session:
        run = session.get(Run, run_id)
        return {
            "run": (run.status, run.stage, run.version, run.execution_fence, run.recovery_generation, run.report_version),
            "configuration": deepcopy(run.configuration),
            "attempts": [(row.id, row.status, row.completed_at, row.settled_usd, row.usage_certainty)
                         for row in session.scalars(select(Attempt).where(Attempt.run_id == run_id).order_by(Attempt.id))],
            "operations": [(row.id, row.status, row.reserved_usd, row.settled_usd, deepcopy(row.metadata_json))
                           for row in session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id).order_by(BudgetOperation.id))],
            "reports": [(row.id, row.version, deepcopy(row.content))
                        for row in session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id).order_by(ReportVersion.version))],
        }


@pytest.mark.parametrize("failed_stage", ["synthesis", "audit"])
@pytest.mark.parametrize("failure_point", ["builder", "published_event"])
def test_publication_quarantine_rejects_retry_without_new_authorization(application, client, monkeypatch, failed_stage, failure_point):
    application.dependency_overrides[require_owner] = lambda: "owner_test"
    factory = application.state.session_factory
    run_id = seed(factory)
    registry = _registry(failed_stage)
    _reject_publication(monkeypatch, run_id, failure_point)
    drain(factory, registry)
    before = _saved_state(factory, run_id)
    assert before["run"][:2] == ("failed", "finished")
    assert before["configuration"]["report_publication_blocked"] is True
    with factory() as session:
        failed = session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == failed_stage)).one()
        assert (failed.status, failed.error_code, failed.calls) == ("failed", "provider_unavailable", 1)
    snapshot = client.get(f"/api/runs/{run_id}/snapshot")
    assert snapshot.status_code == 200, snapshot.text
    payload = command(expected_run_version=before["run"][2], stage=failed_stage)
    response = client.post(f"/api/runs/{run_id}/retries", json=payload)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "retry_ineligible"
    assert snapshot.json()["retry_eligible"] is False
    assert snapshot.json()["retryable_stages"] == []
    assert _saved_state(factory, run_id) == before
    with factory() as session:
        assert session.scalar(select(Command.command_id).where(Command.command_id == payload["command_id"])) is None

    healthy = seed(factory, suffix="healthy")
    for _ in range(3):
        service.reconcile_once(session_factory=factory)
    drain(factory)
    with factory() as session:
        assert session.get(Run, healthy).status == "completed"
        assert session.get(Run, run_id).status == "failed"
        assert len(list(session.scalars(select(Event).where(Event.run_id == run_id,
            Event.event_type == "run.report_publication_blocked")))) == 1
    assert _saved_state(factory, run_id) == before


@pytest.mark.parametrize("reopened_status", ["queued", "running", "cancel_requested"])
@pytest.mark.parametrize("prior_report", [False, True])
def test_active_saved_quarantine_is_fenced_again_and_keeps_prior_report(application, client, monkeypatch, reopened_status, prior_report):
    application.dependency_overrides[require_owner] = lambda: "owner_test"
    factory = application.state.session_factory
    run_id = seed(factory)
    registry = _registry("audit")
    if prior_report:
        drain(factory, registry)
        with factory() as session:
            run = session.get(Run, run_id)
            version = run.version
            assert run.status == "completed_with_limitations" and run.report_version == 1
        response = client.post(f"/api/runs/{run_id}/retries", json=command(expected_run_version=version, stage="audit"))
        assert response.status_code == 200, response.text
    _reject_publication(monkeypatch, run_id, "published_event")
    drain(factory, registry)
    before = _saved_state(factory, run_id)
    assert before["run"][0] == "failed" and before["configuration"]["report_publication_blocked"] is True
    assert len(before["reports"]) == int(prior_report)

    # A deployment can encounter an already reopened state saved by an earlier
    # version. Its terminal step receipts are preserved; no new call is needed
    # to prove that repeated publication failure must fence that active run.
    with factory.begin() as session:
        run = session.get(Run, run_id)
        run.status, run.stage = reopened_status, "audit"
        run.stop_reason = "user_cancellation" if reopened_status == "cancel_requested" else None
        run.active_started_at = utcnow() if reopened_status != "queued" else None
        if reopened_status == "running":
            run.active_seconds = 601
        run.resumption_expires_at = utcnow() + timedelta(minutes=30)
        run.version += 1
        active_version, active_fence = run.version, run.execution_fence
    healthy = seed(factory, suffix="healthy")
    for _ in range(3):
        service.reconcile_once(session_factory=factory)
    drain(factory)
    after = _saved_state(factory, run_id)
    assert after["run"][0] == ("cancelled" if reopened_status == "cancel_requested" else "failed")
    assert after["run"][1] == "finished"
    assert after["run"][2] == active_version + 1
    assert after["run"][3] == active_fence + 1
    assert after["attempts"] == before["attempts"]
    assert after["operations"] == before["operations"]
    assert after["reports"] == before["reports"]
    with factory() as session:
        assert session.get(Run, healthy).status == "completed"
        events = list(session.scalars(select(Event).where(Event.run_id == run_id,
            Event.event_type == "run.report_publication_blocked")))
        assert len(events) == 2
        assert PRIVATE not in str([row.payload for row in events])
