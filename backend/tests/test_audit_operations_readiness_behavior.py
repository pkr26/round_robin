"""Offline storage, worker, and decision readiness failure scenarios."""

import asyncio
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import timedelta
import errno
import threading
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError, OperationalError

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import application, client, command, create, start
from backend.tests.test_audit_backup_behavior import _backup
from backend.tests.test_audit_calculation_behavior import _compared_brief, _publish
from backend.tests.test_orchestration import drain, elapse_retry_wait, factory, seed
from round_robin.database.models import Attempt, ExportRecord, Meeting, ReportVersion, Run, Step, utcnow
from round_robin.dispatcher.service import reconcile_once
from round_robin.operations import durability
from round_robin.operations.maintenance import maintenance
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker import tasks
from round_robin.worker.app import celery_app


def _admit_intake(factory, run_id):
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
        step = session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "intake")).one()
        assert step.status == "pending" and session.get(Run, run_id).status == "running"
        return step.id


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="docs-eng-failure-ops-6")
def test_docs_eng_failure_ops_6(factory):
    run_id = seed(factory)
    step_id = _admit_intake(factory, run_id)
    checked = []
    sent = []

    class InvalidPriceTable(KeyError):
        pass

    class BrokenAdapter(SimulatedProvider):
        def conservative_bound(self, request):
            checked.append(request.step_id)
            raise InvalidPriceTable("missing synthetic price row")

        def generate(self, request):
            sent.append(request.step_id)
            return super().generate(request)

    adapters = {vendor: BrokenAdapter(vendor) for vendor in ("openai", "anthropic", "google")}
    for _ in range(4):
        elapse_retry_wait(factory, step_id)
        try:
            tasks.execute_step(step_id, session_factory=factory, adapter_registry=adapters)
        except InvalidPriceTable:
            pass
        reconcile_once(session_factory=factory)

    assert checked and set(checked) == {step_id}
    assert not sent
    with factory() as session:
        step = session.get(Step, step_id)
        run = session.get(Run, run_id)
        assert session.scalar(select(Attempt).where(Attempt.run_id == run_id)) is None
        if len(checked) == 4 and step.infrastructure_claims == 0 and step.status == "pending" and run.status == "running":
            raise AuditBehaviorFailure(
                "docs-eng-failure-ops-6", "The poison request was claimed four times with zero claims recorded",
            )
        assert len(checked) <= 3 and step.status in {"failed", "skipped"}


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="docs-eng-failure-ops-7")
def test_docs_eng_failure_ops_7(factory, monkeypatch):
    elapsed = 0.0
    simulated_lock_delay = 38.0
    original_lock = tasks.lock_work_run
    seen = []

    class ObserveDeadline(SimulatedProvider):
        def generate(self, request):
            seen.append((request.run_id, elapsed, request.timeout_seconds))
            return super().generate(request)

    def delay_one_worker(session, run_id):
        nonlocal elapsed
        if run_id == delayed and elapsed == 0:
            elapsed += simulated_lock_delay
        return original_lock(session, run_id)

    adapters = {"openai": ObserveDeadline("openai")}
    control = seed(factory, suffix="deadline_control")
    control_step = _admit_intake(factory, control)
    assert tasks.execute_step(control_step, session_factory=factory, adapter_registry=adapters)["status"] == "persisted"
    assert seen[0][0] == control and 0 < seen[0][-1] <= 90
    drain(factory)

    delayed = seed(factory, suffix="deadline_delayed")
    step = _admit_intake(factory, delayed)
    monkeypatch.setattr(tasks, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(tasks, "lock_work_run", delay_one_worker)
    result = tasks.execute_step(step, session_factory=factory, adapter_registry=adapters)
    assert elapsed == simulated_lock_delay
    matches = [(spent, timeout) for run, spent, timeout in seen if run == delayed]
    if not matches:
        with factory() as session:
            assert session.scalar(select(Attempt).where(Attempt.run_id == delayed)) is None
        return
    (spent, timeout), = matches
    assert result["status"] == "persisted" and spent == simulated_lock_delay
    available = celery_app.conf.task_soft_time_limit - spent - 25
    assert 0 < available < seen[0][-1]
    if timeout == seen[0][-1] and timeout > available:
        raise AuditBehaviorFailure(
            "docs-eng-failure-ops-7", "The provider got its full timeout after waiting for the worker lock",
        )
    assert 0 < timeout <= available


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="operations-recovery-4")
def test_operations_recovery_4(client, application):
    meeting = create(client)
    other = create(client)
    meeting_id = meeting["id"]
    resource = f"/api/meetings/{meeting_id}"
    deletion = command()
    receipt = f"/api/commands/{deletion['command_id']}"
    storage = application.state.settings.artifact_directory
    sessions = application.state.session_factory
    fault_seen = []

    def reject_delete_commit(session):
        affected = session.get(Meeting, meeting_id)
        if affected is None or affected.deleted_at is not None:
            fault_seen.append(meeting_id)
            raise OperationalError("COMMIT", {}, RuntimeError("synthetic transaction failed"))

    event.listen(sessions, "before_commit", reject_delete_commit)
    try:
        rejected = client.request("DELETE", resource, json=deletion)
    finally:
        event.remove(sessions, "before_commit", reject_delete_commit)
    assert fault_seen == [meeting_id]
    assert rejected.status_code == 503 and rejected.json()["error"]["code"] == "database_unavailable"
    observed = client.get(receipt)
    assert observed.status_code == 404 and observed.json()["error"]["code"] == "command_not_observed"
    assert client.post(f"{receipt}/abandon").json()["status"] == "abandoned"
    reconciling = client.request("DELETE", resource, json=deletion)
    assert reconciling.status_code == 410 and reconciling.json()["error"]["code"] == "command_abandoned"

    changed_title = "Updated calibration supplier comparison"
    saved = client.patch(f"{resource}/draft", json=command(
        brief={**meeting["draft"], "title": changed_title}, expected_revision=meeting["draft_revision"],
    ))
    assert saved.status_code == 200
    assert client.get(f"{resource}/draft").json()["brief"]["title"] == changed_title
    maintenance(sessions, storage)
    assert client.get("/api/meetings/" + other["id"]).status_code == 200
    assert client.get(receipt).json()["outcome"] == "abandoned"
    after = client.get(resource)
    if after.status_code == 410 and after.json()["error"]["code"] == "command_resource_gone":
        raise AuditBehaviorFailure(
            "operations-recovery-4", "Maintenance deleted the meeting after its uncommitted command was abandoned",
        )
    assert after.status_code == 200
    assert client.get(f"{resource}/draft").json()["brief"]["title"] == changed_title


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="operations-recovery-5")
def test_operations_recovery_5(client, application, monkeypatch):
    import os
    from pathlib import Path
    from round_robin.reports.storage import ArtifactStore

    waiting = threading.Event()
    release = threading.Event()
    health_requested = threading.Event()
    blocking_loop = []
    failed_creates = []
    store = ArtifactStore(application.state.settings.artifact_directory)
    original_open = os.open
    assert client.get("/health").status_code == 200

    def wait_for_storage(*args, **kwargs):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            blocking_loop.append(loop)
        waiting.set()
        assert release.wait(timeout=10), "Test did not release the simulated durability lock"

    def failed_private_create(path, flags, *args, **kwargs):
        path = Path(path)
        if path.parent == store.directory and path.name.startswith("export_") and path.name.endswith(".pending") and flags & os.O_CREAT:
            failed_creates.append(path.name)
            raise OSError(errno.EIO, "synthetic private storage write error")
        return original_open(path, flags, *args, **kwargs)

    def storage_write_error():
        store.put(b"Synthetic immutable artifact for durability lock contention")

    def health():
        health_requested.set()
        return client.get("/health")

    monkeypatch.setattr(durability, "mark_failure", wait_for_storage)
    monkeypatch.setattr(os, "open", failed_private_create)
    application.add_api_route("/audit-io-error", storage_write_error, methods=["GET"])
    with ThreadPoolExecutor(max_workers=2) as executor:
        failing = executor.submit(client.get, "/audit-io-error")
        try:
            assert waiting.wait(timeout=5), "Storage failure never reached the durability marker"
            assert len(failed_creates) == 1
            concurrent = executor.submit(health)
            assert health_requested.wait(timeout=5)
            try:
                response = concurrent.result(timeout=1)
                blocked = False
            except TimeoutError:
                blocked = True
        finally:
            release.set()
        assert failing.result(timeout=5).json()["error"]["code"] == "storage_unavailable"
        assert concurrent.result(timeout=5).status_code == 200
    if blocked and blocking_loop:
        raise AuditBehaviorFailure(
            "operations-recovery-5", "The health request finished only after the durability lock was released",
        )
    assert not blocked, "Health was blocked without the durability wait running on the event loop"
    assert response.status_code == 200 and response.json()["status"] == "ok"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="operations-recovery-7")
def test_operations_recovery_7(client, application, tmp_path):
    private_title = "Synthetic calibration quote retained after deletion"
    meeting = create(client)
    revised = client.patch(f"/api/meetings/{meeting['id']}/draft", json=command(
        brief={**meeting["draft"], "title": private_title}, expected_revision=meeting["draft_revision"],
    ))
    assert revised.status_code == 200
    latest = client.get(f"/api/meetings/{meeting['id']}")
    assert latest.status_code == 200 and latest.json()["title"] == private_title
    started = start(client, latest.json())
    assert started.status_code == 202
    sessions = application.state.session_factory
    drain(sessions)
    run_id = started.json()["id"]
    report = client.get(f"/api/runs/{run_id}/report")
    assert report.status_code == 200
    result = client.post(
        f"/api/runs/{run_id}/exports", json=command(report_id=report.json()["id"], format="markdown"),
    )
    assert result.status_code == 200 and result.json()["status"] == "ready"
    exported = result.json()
    with sessions() as session:
        artifact_name = session.get(ExportRecord, exported["id"]).path
    artifact = application.state.settings.artifact_directory / artifact_name
    assert private_title.encode() in artifact.read_bytes()

    deleted = client.request("DELETE", f"/api/meetings/{meeting['id']}", json=command())
    assert deleted.status_code == 200 and deleted.json()["access_revoked"] is True
    assert client.get(exported["download_url"]).status_code == 410
    destination = tmp_path / "after_deletion"
    assert _backup(application, destination)["status"] == "backup_saved"
    archived = destination / "artifacts" / artifact_name
    if artifact.is_file() and archived.is_file() and private_title.encode() in archived.read_bytes():
        raise AuditBehaviorFailure(
            "operations-recovery-7", "A backup taken after successful meeting deletion retained the deleted export",
        )
    assert not archived.exists()


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="persistence-schema-6")
def test_persistence_schema_6(factory):
    run_id = seed(factory)
    _admit_intake(factory, run_id)
    try:
        with factory.begin() as session:
            run = session.get(Run, run_id)
            run.status = "runing"  # Model a typo in a new persistence writer.
            run.active_started_at = utcnow() - timedelta(minutes=30)
    except IntegrityError:
        with factory() as session:
            assert session.get(Run, run_id).status == "running"
        return

    for _ in range(3):
        reconcile_once(session_factory=factory)
    with factory() as session:
        saved = session.get(Run, run_id)
        report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id))
        if saved.status == "runing" and saved.stop_reason is None and report is None:
            raise AuditBehaviorFailure(
                "persistence-schema-6", "A misspelled status committed and recovery left the run unsettled past its deadline",
            )
        assert saved.status in {"failed", "cancelled"} and saved.stop_reason


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="calculation-readiness-1")
def test_calculation_readiness_1():
    brief = _compared_brief()
    brief["options"] = brief["options"][:2]
    verdicts = {"option_a": "pass", "option_b": "pass"}
    frontier = _publish(brief, synthesis=verdicts, audit=verdicts, owner_verdicts=verdicts)
    rival = _publish(brief, synthesis=verdicts, audit=verdicts, owner_verdicts=verdicts, chosen="option_b")
    assert frontier["readiness"] == "ready_to_choose"
    assert not rival["simulated"] and rival["assessment"]["audit_succeeded"]
    assert rival["decision_insights"]["cost_frontier_option_ids"] == ["option_a"]
    assert rival["decision_insights"]["dominated_option_ids"] == ["option_b"]
    if rival["readiness"] == "ready_to_choose" and rival["recommendation"]["option_id"] == "option_b":
        raise AuditBehaviorFailure(
            "calculation-readiness-1", "A report certified the more expensive offer with an equivalent requirement scope",
        )
    recommendation = rival["recommendation"]
    assert rival["readiness"] != "ready_to_choose" or recommendation["option_id"] == "option_a"
