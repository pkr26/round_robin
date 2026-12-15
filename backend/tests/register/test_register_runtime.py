"""Register checks: dispatch, admission, durability, budgets and storage growth.

These are class (a1) findings in code that survives every redesign. Each check
drives the real worker, dispatcher, ledger and API against a private database.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
import errno
import json
import os
from pathlib import Path
import threading
import time
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select, text, update

from audit_register import assert_corrected, finding
from register_support import (LOCAL_OWNER, OWNER, PROVIDERS, DeadlineAdviser, HeldProposal, InlineWorker, ScriptedAdviser,  # noqa: F401
                              allow_live_configuration, api_client, bind_dispatcher_main, dispatcher_pass, drain, drive_until,
                              elapse_retry_wait, factory, freeze_active_time, fund, http_advisers, lapse, live_configuration,
                              live_deployment, make_factory, meeting_brief, ref_for, run_live, run_simulated, seed,
                              start_live_meeting, verdict)
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Command, Event, EvidenceRecord, Outbox, ReportVersion, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.dispatcher.service import reconcile_once
from round_robin.operations.durability import mark_failure, storage_check
from round_robin.orchestration.admission import TERMINAL, lock_work_run
from round_robin.orchestration.budget import operations_exposure
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import ProviderFailure, ProviderResult
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker.tasks import execute_step


def deployment_flags(factory) -> dict:
    with factory() as session:
        deployment, _ = lock_policies(session, "owner_operator")
        return dict(deployment.metadata_json)


REPORT_FAULT = "complexity-metrics-1: this report fails its publication check"
#: How run A's report fails: a saved status outside the report contract (the original arrangement); the real publication
#: gate rejecting a real report (probe_1); a plain ValueError from the builder; the gate error after the worker died
#: between its committed receipt and the advance; and a gate error only for status "completed" (probe_3).
REPORT_FAULTS = ("saved_status", "gate_validation_error", "plain_value_error", "gate_error_after_lost_worker", "status_dependent_gate_error")


def report_error(error) -> bool:
    """The error an arrangement injects: the real report gate's ValidationError, or the builder's injected ValueError."""
    from pydantic import ValidationError
    return (isinstance(error, ValidationError) and error.title == "RuntimeDecisionReport") or (type(error) is ValueError and REPORT_FAULT in str(error))


def inject_report_fault(monkeypatch, run_id: str, fault: str) -> None:
    """Make run_id's report fail its publication check as ``fault`` says; every other run publishes normally."""
    from round_robin.orchestration import controller
    from round_robin.schemas.runtime import RuntimeDecisionReport
    real = controller.build_report

    def build_report(run, steps, **options):
        if run.id != run_id:
            return real(run, steps, **options)
        if fault == "plain_value_error":
            raise ValueError(REPORT_FAULT)
        report = real(run, steps, **options)
        if fault == "status_dependent_gate_error":
            if options["status"] != "completed":
                return report
            # The real gate's rule "an empty comparison can publish only an explicit unavailable partial assessment".
            return RuntimeDecisionReport.model_validate({**report, "comparison": []}, context={"run_id": run.id}).model_dump(mode="json")
        # The real gate rejects one issue that names an option outside the comparison (the audit's probe_1).
        source = report["contribution_ids"][0]
        issue = {"id": "objection_" + "a" * 48, "concern": "An option outside this report.", "severity": "minor", "origin": "structured",
                 "option_id": "option_not_in_report", "source_step_id": source, "source_provider": "openai", "source_stage": "proposal",
                 "status": "open", "reference_ids": [], "events": [{"id": "issueevent_" + "b" * 48, "step_id": source, "provider": "openai",
                                                                     "stage": "proposal", "disposition": "opened", "response": "x",
                                                                     "reference_ids": [], "input_hash": "c" * 64}]}
        return RuntimeDecisionReport.model_validate({**report, "issues": [*report["issues"], issue]}, context={"run_id": run.id}).model_dump(mode="json")

    monkeypatch.setattr(controller, "build_report", build_report)


@finding("complexity-metrics-1")
@pytest.mark.parametrize("fault", REPORT_FAULTS)
def test_one_report_error_does_not_stop_dispatch_for_every_run(factory, monkeypatch, fault):
    from round_robin.worker import tasks

    raised, registry = None, None
    if fault == "saved_status":
        poisoned = seed(factory, suffix="poisoned")
        for _ in range(2):
            with factory() as session, session.begin():
                advance_run(session, lock_work_run(session, poisoned))
        with factory.begin() as session:
            # A saved status outside the report contract makes publication raise a ValidationError.
            session.execute(update(Step).where(Step.run_id == poisoned).values(status="succeded"))
            session.get(Run, poisoned).active_started_at = utcnow() - timedelta(seconds=700)
            session.execute(update(Outbox).where(Outbox.run_id == poisoned).values(status="done"))
        healthy = seed(factory, suffix="healthy", owner="owner_other")
    else:
        # Run A is a funded live meeting whose paid audit result arrives just before its report fails.
        allow_live_configuration(monkeypatch)
        poisoned = seed(factory, suffix="poisoned", config=live_configuration())
        fund(factory)
        registry = {provider: ScriptedAdviser(provider, cite_a_passage) for provider in PROVIDERS}
        inject_report_fault(monkeypatch, poisoned, fault)
        if fault == "gate_error_after_lost_worker":
            # The worker dies between its committed receipt and the advance that follows it (absent before the fix).
            monkeypatch.setattr(tasks, "_after_commit", lambda *arguments, **options: None, raising=False)
        audit = drive_until(factory, registry, poisoned, "audit")
        try:
            execute_step(audit, session_factory=factory, adapter_registry=registry)
        except Exception as error:  # the observation: a report error must not escape the paid receipt
            raised = error
        assert raised is None or report_error(raised), f"the audit receipt failed for another reason: {raised!r}"
        healthy = seed(factory, suffix="healthy", owner="owner_other", config=live_configuration())
        fund(factory, "owner_other")
    worker = InlineWorker(factory, registry, waits=40, stuck=poisoned, done=lambda: run_state(factory, healthy)[0] in TERMINAL)
    main = bind_dispatcher_main(monkeypatch, factory, worker)
    stopped_by = None
    try:
        main()
    except Exception as error:  # the observation: the loop must survive
        stopped_by = error
    assert stopped_by is None or report_error(stopped_by), f"the dispatcher stopped for another reason: {stopped_by!r}"
    with factory() as session:
        status, stop_reason = run_state(factory, poisoned)
        attempts = list(session.scalars(select(Attempt).where(Attempt.run_id == poisoned)))
        lost = [attempt.id for attempt in attempts if attempt.status != "succeeded" or session.get(BudgetOperation, attempt.id).status != "settled"]
        diagnostics = [event.payload for event in session.scalars(select(Event).where(Event.run_id == poisoned, Event.event_type == "run.report_publication_blocked"))]
        reasons = {stop_reason, *(report.content["stop_reason"] for report in session.scalars(select(ReportVersion).where(ReportVersion.run_id == poisoned)))}
    assert_corrected(raised is None, f"Run A's report error ({type(raised).__name__}) escaped its paid receipt and rolled it back")
    assert_corrected(not lost, f"Run A's paid receipt was lost: {len(lost)} attempt(s) left authorized or with money reserved")
    assert_corrected(stopped_by is None, f"One run's report error ({type(stopped_by).__name__}) terminated the dispatcher loop")
    assert_corrected("invalid_frozen_inputs" not in reasons, "Run A's report error was published as the owner's invalid frozen inputs")
    assert_corrected((status, stop_reason) == ("failed", "report_publication_blocked"), f"Run A ended {status} ({stop_reason}), not quarantined")
    assert_corrected(len(diagnostics) == 1 and REPORT_FAULT not in json.dumps(diagnostics), "Run A's quarantine wrote no diagnostic event without private text")
    assert_corrected(run_state(factory, healthy)[0] == "completed", "Another owner's queued run was never admitted and completed")


def run_state(factory, run_id: str) -> tuple:
    with factory() as session:
        run = session.get(Run, run_id)
        return run.status, run.stop_reason


def cite_a_passage(provider, request, n):
    """A substantive live proposal or synthesis cites a supplied passage; every other answer is the minimal valid one."""
    return {"reference_ids": [request.evidence[0]["id"]]} if request.stage in {"proposal", "synthesis"} else None


#: The structured objection a proposal raises before stored evidence or a claim that no issue cites becomes unreadable: a
#: minor one citing a passage (probe_verify S2), a minor one naming an option with no reference (probe_2), a material one
#: citing a passage, which forces a correction round so the failure surfaces at the next step's authorization (S2m), and a
#: minor one citing a passage while a stored claim of the run becomes unreadable, so the real claim_packet raises
#: ClaimRejected at finalization (the finding's second trigger).
INTEGRITY_CASES = ("cited_minor", "option_scoped_minor", "cited_material", "unreadable_claim")
LIMITED_REPORT_REASON = "Stored evidence could not be validated and is unavailable in this report."


@finding("claims-discussion-6")
@pytest.mark.parametrize("case", INTEGRITY_CASES)
def test_evidence_integrity_fallback_publishes_limited_report(factory, monkeypatch, tmp_path, case):
    from round_robin.database.claim_models import ClaimVersion
    from round_robin.reports.read_adapters import UnreadableReport, read_runtime_report
    from round_robin.schemas.contributions import DiscussionObjection

    state = {"cited": None, "corrupted": None}

    def script(provider, request, n):
        if request.stage == "proposal" and provider == "google":
            state["cited"] = request.evidence[0]["id"]
            option = request.brief["options"][1]["id"]
            objection = DiscussionObjection(alias="new_objection_1", concern="Confirm the delivery terms before choosing.",
                                            severity="material" if case == "cited_material" else "minor",
                                            option_id=option if case == "option_scoped_minor" else None,
                                            reference_ids=[] if case == "option_scoped_minor" else [state["cited"]])
            return {**cite_a_passage(provider, request, n), "objections": [objection.model_dump(mode="json")]}
        if request.stage == "audit" and state["corrupted"] is None:
            with factory.begin() as session:
                if case == "unreadable_claim":
                    # While the paid audit is in flight, a stored claim of the run becomes unreadable.
                    run = session.get(Run, run_id)
                    session.add(ClaimVersion(id="claim_unreadable", run_id=run.id, meeting_id=run.meeting_id, owner_id=run.owner_id,
                                             sha256="0" * 64, content={"PRIVATE_SENTINEL": True}))
                    state["corrupted"] = "claim_unreadable"
                else:
                    # While the paid audit is in flight, a stored passage that no issue cites becomes unreadable.
                    state["corrupted"] = next(item["id"] for item in reversed(request.evidence) if item["id"] != state["cited"])
                    session.execute(text("UPDATE evidence SET content=:raw WHERE id=:id"), {"raw": '{"PRIVATE_SENTINEL":', "id": state["corrupted"]})
        return cite_a_passage(provider, request, n)

    allow_live_configuration(monkeypatch)
    run_id = seed(factory, config=live_configuration())
    fund(factory)
    registry = {provider: ScriptedAdviser(provider, script, cost=Decimal("0.07")) for provider in PROVIDERS}
    raised = None
    for _ in range(40):
        with factory() as session:
            run = session.get(Run, run_id)
            pending = list(session.scalars(select(Step.id).where(Step.run_id == run_id, Step.status == "pending")))
        if run.status not in {"queued", "running"} or raised is not None:
            break
        with factory() as session, session.begin():
            advance_run(session, lock_work_run(session, run_id))
        for step_id in pending:
            elapse_retry_wait(factory, step_id)
            try:
                execute_step(step_id, session_factory=factory, adapter_registry=registry)
            except Exception as error:  # the observation: the fallback must not raise
                raised = error
                break
    assert state["corrupted"] and state["corrupted"] != state["cited"], "an uncited passage or a claim must become unreadable during the audit"
    assert raised is None or report_error(raised), f"the run failed for another reason than its report: {raised!r}"
    readable = None
    with factory() as session:
        run = session.get(Run, run_id)
        assert any(issue.get("origin") == "structured" for issue in run.configuration.get("discussion_issues", [])), "the objection is in the ledger"
        rows = list(session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)))
        reports = [row.content for row in rows]
        if rows:
            # The owner's own reader, which checks the report against the saved obligation journal.
            try:
                readable = read_runtime_report(session, rows[-1])["id"] == rows[-1].id
            except UnreadableReport:
                readable = False
        audit = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "audit", Step.stage_iteration == 0))
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == audit.id)) if audit else None
        ledger = session.get(BudgetOperation, attempt.id) if attempt else None
        committed = sum(event.payload.get("step_id") == (audit.id if audit else None)
                        for event in session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "content.committed")))
    limited = reports[-1] if reports else {}
    with api_client(factory, tmp_path) as client:
        # What the owner opens: the live workspace polls the snapshot.
        opened = {path: client.get(f"/api/runs/{run_id}/{path}") for path in ("report", "snapshot")}
    shown = {path: response.json() if response.status_code == 200 else {} for path, response in opened.items()}
    assert_corrected(raised is None, f"The evidence-integrity fallback raised {type(raised).__name__} instead of publishing")
    assert_corrected(bool(audit and audit.status == "succeeded" and attempt.status == "succeeded" and ledger.status == "settled"
                          and Decimal(ledger.settled_usd) == Decimal("0.07") and committed == 1),
                     "The paid audit result and its settlement were rolled back")
    assert_corrected(len(reports) == 1 and limited["stop_reason"] == "evidence_integrity_failed" and limited["comparison"] == []
                     and limited["evidence_ids"] == [] and limited["claim_ids"] == [] and not limited.get("issues") and limited["readiness"] is None
                     and LIMITED_REPORT_REASON in limited["main_reasons"] and "PRIVATE_SENTINEL" not in json.dumps(limited),
                     "The run did not publish the limited report that interprets no unreadable evidence")
    assert_corrected(readable is True, "The published limited report cannot be read back: read_runtime_report rejects it")
    assert_corrected(shown["report"].get("id") == limited["id"] and (shown["snapshot"].get("report") or {}).get("id") == limited["id"]
                     and shown["snapshot"].get("evidence", "missing") is None,
                     f"The owner cannot open the run: GET report answered {opened['report'].status_code}, GET snapshot {opened['snapshot'].status_code}")
    assert_corrected(all("PRIVATE_SENTINEL" not in response.text for response in opened.values()), "The owner's views expose unreadable saved text")
    assert_corrected((run.status, run.stop_reason) == ("failed", "evidence_integrity_failed") and limited["execution_status"] == "failed",
                     f"The run ended {run.status} ({run.stop_reason}) instead of an honest failed evidence-integrity partial")


#: How a verified post-send result is fenced while its call is in flight (the audit's probe v1_real_pause_paths, S1 and S3):
#: - cleared_before_the_lease: storage fails and the durability marker cannot be written, so only the database pause
#:   (dispatch_locked) is recorded; the operator recovers storage and clears the gate well before the 150 s lease ends
#:   (S1, the original arrangement: a simulated meeting's intake);
#: - paused_past_the_deadline: the same pause lands while a paid live proposal is in flight, and storage stays broken
#:   until the run's lease and active limit have lapsed;
#: - transient_marker_scan_error: a transient OSError in the fail-closed marker scan that only the worker's receipt sees,
#:   with no operator action (S3), while a paid live proposal is in flight.
FENCES = ("cleared_before_the_lease", "paused_past_the_deadline", "transient_marker_scan_error")


class InFlightFence(SimulatedProvider):
    """The simulator's answer, with ``land(provider, request, n)`` run while the call is in flight."""

    def __init__(self, provider, land):
        super().__init__(provider)
        self.land, self.requests = land, []

    def generate(self, request):
        result = super().generate(request)
        self.requests.append(request)
        self.land(self.provider, request, len(self.requests))
        return result


class MarkerScanGlitch:
    """os.scandir that raises one transient OSError for the durability control ``directory`` once armed."""

    def __init__(self, directory):
        self.directory, self.armed, self.real = Path(directory), False, os.scandir

    def __call__(self, path=".", *args, **kwargs):
        if self.armed and Path(path) == self.directory:
            self.armed = False
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return self.real(path, *args, **kwargs)


@finding("concurrency-durability-1")
@pytest.mark.parametrize("fence", FENCES)
def test_a_fenced_post_send_result_cannot_wedge_the_admission_slot(factory, monkeypatch, tmp_path, fence):
    from round_robin.dispatcher import service
    artifacts, control = tmp_path / "artifacts", factory.kw["info"]["durability_control_directory"]
    artifacts.mkdir()
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("a regular file, so the marker directory beneath it cannot be created")
    glitch = MarkerScanGlitch(control)
    monkeypatch.setattr(os, "scandir", glitch)
    live = fence != "cleared_before_the_lease"
    stage, fenced = ("proposal" if live else "intake"), {}

    def land(provider, request, n):
        """The fence lands while run A's first paid call of ``stage`` is in flight; a live answer cites a passage."""
        if request.run_id == stuck and request.stage == stage and not fenced:
            fenced["step"] = request.step_id
            if fence == "transient_marker_scan_error":
                glitch.armed = True
            else:
                mark_failure(factory, "artifact_storage_failed", artifact_directory=artifacts, control_directory=blocked / "control")
        return cite_a_passage(provider, request, n) if live else None

    if live:
        allow_live_configuration(monkeypatch)
    stuck = seed(factory, suffix="a", config=live_configuration() if live else None)
    queued = seed(factory, suffix="b", owner="owner_other", config=live_configuration() if live else None)
    for owner in (OWNER, "owner_other"):
        fund(factory, owner)
    registry = {provider: ScriptedAdviser(provider, land, cost=Decimal("0.07")) if live else InFlightFence(provider, land) for provider in PROVIDERS}
    raised, reconcile_run = [], service._reconcile_run

    def traced(session, run):
        try:
            return reconcile_run(session, run)
        except Exception as error:
            raised.append(f"{run.id}: {type(error).__name__}({error})")
            raise

    monkeypatch.setattr(service, "_reconcile_run", traced)
    dispatcher_pass(factory, registry, passes=3)
    assert fenced, f"the fence must land while run A's first paid {stage} call is in flight"
    with factory() as session:
        after_receipt = session.get(Step, fenced["step"])
    if fence == "cleared_before_the_lease":
        # The operator recovers storage and clears the gate well before the 150 s lease ends.
        storage_check(factory, artifacts, clear=True, control_directory=control)
    dispatcher_pass(factory, registry, passes=3)
    # Time passes: run A's 150 s leases and its 600 s active limit lapse.
    lapse(factory, stuck)
    dispatcher_pass(factory, registry, passes=5)
    with factory() as session:
        run = session.get(Run, stuck)
        status, stop_reason = run.status, run.stop_reason
        authorized = session.scalar(select(func.count()).select_from(Step).where(Step.run_id == stuck, Step.status == "authorized"))
        step = session.get(Step, fenced["step"])
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step.id))
        ledger = session.get(BudgetOperation, attempt.id)
        kept = step.result_json is not None and attempt.response_json == step.result_json and ledger.status == "settled"
    if fence == "paused_past_the_deadline":
        # Only now does the operator recover storage, clear the gate and unlock spending.
        storage_check(factory, artifacts, clear=True, control_directory=control)
        fund(factory)
    dispatcher_pass(factory, registry, passes=12)
    sent = sum(request.step_id == step.id for adviser in registry.values() for request in adviser.requests)
    other = run_state(factory, queued)
    assert_corrected(status != "running", f"The run stays running past its active limit with {authorized} step(s) left 'authorized', holding the only admission slot")
    assert_corrected(not raised, f"The reconciler raised on every pass instead of reaching run A's deadline: {raised[:2]}")
    assert_corrected(after_receipt.status != "authorized" and after_receipt.lease_owner is None and after_receipt.lease_expires_at is None
                     and step.status == after_receipt.status, f"The receipt left the fenced step {after_receipt.status} with its lease")
    if fence != "transient_marker_scan_error":
        assert_corrected(step.status == "succeeded" and kept, "The pause discarded the identity-verified paid result instead of keeping it")
    if fence == "paused_past_the_deadline":
        assert_corrected(stop_reason == "active_deadline_exceeded", f"Run A ended {status} ({stop_reason}) instead of at its deadline")
    assert_corrected(sent == 1, f"The fenced step was sent {sent} times")
    assert_corrected(other == ("completed", "protocol_complete"),
                     f"Another owner's queued meeting ended {other[0]} ({other[1]}) instead of being admitted and completing")


class PaidFake(SimulatedProvider):
    """A billed, non-simulated answer; an unrelated storage failure lands while it is in flight."""

    def __init__(self, provider, during_call=None):
        super().__init__(provider)
        self.during_call = during_call

    def conservative_bound(self, request):
        request.packet()
        return Decimal("0.05")

    def generate(self, request):
        base = super().generate(request)
        if self.during_call:
            self.during_call()
        return ProviderResult(base.output, Decimal("0.0123"), {"input_tokens": 3000, "output_tokens": 900}, False, self.provider, "operator-model", provider_request_id="req_paid_1")


def elapse_republication(factory) -> None:
    """Let the dispatcher's 15-second republication delay pass for work that was delivered but not executed."""
    with factory.begin() as session:
        for item in session.scalars(select(Outbox).where(Outbox.status == "published")):
            item.published_at = utcnow() - timedelta(seconds=16)


@finding("docs-eng-failure-ops-2")
def test_an_unrelated_storage_error_never_fails_meetings_or_the_deployment(factory, monkeypatch, tmp_path):
    from round_robin.reports.storage import ArtifactStore

    # 1. One export hits the per-process file-descriptor limit (EMFILE); then another owner writes.
    exports = make_factory(tmp_path / "exports")
    finished = run_simulated(exports, suffix="deo2_export")
    with api_client(exports, tmp_path / "export_app") as client, monkeypatch.context() as patch:
        report = client.get(f"/api/runs/{finished.run_id}/report").json()
        patch.setattr(ArtifactStore, "put", lambda self, content: (_ for _ in ()).throw(OSError(errno.EMFILE, "Too many open files")))
        export = client.post(f"/api/runs/{finished.run_id}/exports", json={"command_id": str(uuid4()), "report_id": report["id"], "format": "markdown"})
        ready = client.get("/ready")
    with api_client(exports, tmp_path / "export_app", owner="owner_other") as other:
        written = other.post("/api/meetings", json={"command_id": str(uuid4()), "brief": meeting_brief().model_dump(mode="json")}).status_code
    gate_tripped = bool(deployment_flags(exports).get("durability_compromised"))
    exports.kw["bind"].dispose()
    assert (export.status_code, export.json()["status"], export.json()["error"]) == (200, "failed", "export_storage_failed")

    # 2. A storage failure lands while a paid live call is in flight.
    allow_live_configuration(monkeypatch)
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    fund(factory, limit="5")
    running, queued = seed(factory, suffix="running", config=live_configuration()), seed(factory, suffix="queued", config=live_configuration())
    for run_id in (running, queued):
        with factory() as session, session.begin():
            advance_run(session, lock_work_run(session, run_id))
    with factory() as session:
        step_id = session.scalar(select(Step.id).where(Step.run_id == running, Step.status == "pending"))
    # The marker lands in this deployment's own control directory, as an export route records it.
    hook = lambda: mark_failure(factory, "artifact_storage_failed", artifact_directory=artifacts)
    execute_step(step_id, session_factory=factory, adapter_registry={"openai": PaidFake("openai", hook)})
    reconcile_once(session_factory=factory)
    with factory() as session:
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
        outcomes = {run_id: (session.get(Run, run_id).status, session.get(Run, run_id).stop_reason) for run_id in (running, queued)}

    # 3. The operator recovers: storage-check --clear and, three dispatcher passes later, unlocks spending (fund stands in
    # for spend-lock --unlock; backend/tests/test_durability_pause.py runs the real operator commands).
    storage_check(factory, artifacts, clear=True, control_directory=factory.kw["info"]["durability_control_directory"])
    registry = {provider: ScriptedAdviser(provider, cite_a_passage, cost=Decimal("0.07")) for provider in PROVIDERS}
    dispatcher_pass(factory, registry, passes=3)
    between = {run_id: run_state(factory, run_id) for run_id in (running, queued)}
    calls_between = sum(len(adviser.requests) for adviser in registry.values())
    fund(factory, limit="5")
    for _ in range(4):
        elapse_republication(factory)
        dispatcher_pass(factory, registry, passes=8)
    final = {run_id: run_state(factory, run_id) for run_id in (running, queued)}
    with factory() as session:
        sends = session.scalar(select(func.count()).select_from(Attempt).where(Attempt.step_id == step_id))

    assert_corrected(not gate_tripped and ready.status_code == 200,
                     f"One export hitting EMFILE trips the deployment-wide durability gate (/ready {ready.status_code})")
    assert_corrected(attempt.response_json.get("content_discarded") is not True, "The in-flight paid result is discarded because unrelated storage failed")
    assert_corrected(not any(status == "failed" for status, _ in outcomes.values()),
                     f"Every running and queued meeting is permanently failed, not paused: {outcomes}")
    assert_corrected(written == 201, f"After one export hit EMFILE, another owner's write was refused (HTTP {written})")
    assert_corrected(not any(status in TERMINAL for status, _ in between.values()) and calls_between == 0,
                     f"Between storage-check --clear and spend-lock --unlock the meetings ended or made {calls_between} call(s): {between}")
    assert_corrected(set(final.values()) == {("completed", "protocol_complete")} and sends == 1,
                     f"After recovery the meetings ended {final} and the in-flight step was sent {sends} time(s), not resumed and completed")


class DeadlineRecorder(SimulatedProvider):
    """Records the deadline each request is handed (the kit's probes/audit/units/docs-eng-failure-ops/probes/probe_task_deadline.py)."""

    def __init__(self, provider):
        super().__init__(provider)
        self.timeouts = []

    def generate(self, request):
        self.timeouts.append(request.timeout_seconds)
        return super().generate(request)


class InterruptedBody(httpx.SyncByteStream):
    """A response whose headers arrived and whose body is then interrupted (the verifier's verify_f7_deadline_identity.py)."""

    def __init__(self, error):
        self.error = error

    def __iter__(self):
        yield b'{"id": "resp_partial", "output": ['
        raise self.error


@finding("docs-eng-failure-ops-7")
def test_a_late_task_shortens_or_yields_its_call_and_an_interrupted_call_keeps_its_request_id(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from celery.exceptions import SoftTimeLimitExceeded
    from round_robin.providers.http import HTTPProvider
    from round_robin.worker import tasks
    from round_robin.worker.app import celery_app
    # The model-call task's soft time limit (its own, or the app's default), and the receipt's persistence and cleanup
    # (FAILURE_HANDLING.md "Ordinary model-call deadline": the task's remaining soft time minus 20 s and 5 s).
    soft = getattr(tasks.execute_task, "soft_time_limit", None) or celery_app.conf.task_soft_time_limit
    margin = 25
    # A monotonic clock the check moves: the claim's eligibility check advances it, as a lock wait on the deployment row would.
    clock, delays = [1_000.0], []
    monkeypatch.setattr(tasks, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=time.sleep))
    real_check = tasks.check_eligible

    def slow_claim(session, run, **options):
        if not options.get("receipt") and delays:
            clock[0] += delays.pop()
        return real_check(session, run, **options)

    monkeypatch.setattr(tasks, "check_eligible", slow_claim)

    def intake(suffix, config=None, funded=False):
        """A meeting of its own, in a database of its own, at its intake step."""
        factory = make_factory(tmp_path / suffix)
        run_id = seed(factory, suffix=suffix, config=config)
        if funded:
            fund(factory)
        with factory.begin() as session:
            advance_run(session, lock_work_run(session, run_id))
        with factory() as session:
            step_id = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))
        assert step_id is not None
        return factory, run_id, step_id

    # A claim that used all but 60 s of the task's own time (30 s against the audited 115-second soft limit).
    factory, _, step_id = intake("late")
    delays.append(soft - margin - 60)
    registry = {provider: DeadlineRecorder(provider) for provider in PROVIDERS}
    execute_step(step_id, session_factory=factory, adapter_registry=registry)
    handed = registry["openai"].timeouts
    assert len(handed) == 1
    assert_corrected(handed[0] <= 60, f"After a {soft - margin - 60:g} s claim the provider is handed {handed[0]:g} s: the {soft} s soft limit "
                                      "lands inside the call, and the receipt loses its persistence time")
    # A claim that left 10 s: nothing is authorized or sent, and the step waits for a fresh task.
    factory, run_id, step_id = intake("too_late")
    delays.append(soft - margin - 10)
    registry = {provider: DeadlineRecorder(provider) for provider in PROVIDERS}
    outcome = execute_step(step_id, session_factory=factory, adapter_registry=registry)
    with factory() as session:
        attempts = session.scalar(select(func.count()).select_from(Attempt).where(Attempt.run_id == run_id))
        step = session.get(Step, step_id)
    assert_corrected(not registry["openai"].timeouts and attempts == 0 and (step.status, step.calls) == ("pending", 0),
                     f"With 10 s of the task left the call is still authorized and sent: {outcome}, {attempts} attempt(s), step {step.status}")
    # Celery's soft limit fires inside the real adapter after the response headers arrived.
    allow_live_configuration(monkeypatch)
    factory, _, step_id = intake("interrupted", config=live_configuration(), funded=True)
    adapter_configuration = {"mode": "live", "funded": True, "anthropic_api_version": "2026-10-21",
                             "models": {provider: "operator-pinned" for provider in PROVIDERS},
                             "capabilities": {provider: {"structured_text": True, "context_window_tokens": 400000} for provider in PROVIDERS},
                             "pricing": {provider: {"version": "synthetic-prices", "input_usd_per_million": "2", "output_usd_per_million": "10",
                                                    "billable_output_bound_tokens": 8192, "reasoning_exposure_bounded": True} for provider in PROVIDERS}}

    def interrupted(request):
        return httpx.Response(200, headers={"x-request-id": "req_seen_in_headers"}, stream=InterruptedBody(SoftTimeLimitExceeded()))

    registry = {provider: HTTPProvider(provider, adapter_configuration, transport=httpx.MockTransport(interrupted), api_key="synthetic-key") for provider in PROVIDERS}
    execute_step(step_id, session_factory=factory, adapter_registry=registry)
    with factory() as session:
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
    assert attempt is not None and attempt.status == "unknown"
    assert_corrected(attempt.provider_request_id == "req_seen_in_headers",
                     f"A soft-limit interrupt inside generate() drops the request ID the headers gave (provider_request_id={attempt.provider_request_id!r}), "
                     "so the unknown exposure cannot be reconciled from the provider's receipt")


@finding("orchestration-control-2")
@pytest.mark.parametrize("elapsed", [240.0, 245.0])
@pytest.mark.parametrize("path", ["dispatcher_pass", "sibling_receipt"])
def test_the_cutoff_never_skips_a_runs_own_sent_proposals(factory, path, elapsed):
    """The finding's two paths to the cutoff, with the default 600/190 s budget and the three proposals still in flight
    at 240 and 245 s of active time (the audit's probes S1 and A): a dispatcher pass, and the advance that one proposal's
    own receipt runs while its two siblings are still in flight (the audit's probe W1, with no dispatcher pass)."""
    configuration = run_configuration(Settings(), "simulated")
    configuration["limits"] = {**configuration["limits"], "active_seconds": 600}
    run_id = seed(factory, config=configuration)
    gates = {provider: threading.Event() for provider in ("openai", "anthropic", "google")}

    class Gated(SimulatedProvider):
        def generate(self, request):
            if request.stage == "proposal":
                gates[self.provider].wait(60)
            return super().generate(request)

    registry = {provider: Gated(provider) for provider in gates}
    with factory() as session, session.begin():
        advance_run(session, lock_work_run(session, run_id))
    with factory() as session:
        (intake,) = session.scalars(select(Step.id).where(Step.run_id == run_id, Step.status == "pending"))
    execute_step(intake, session_factory=factory, adapter_registry=registry)
    with factory() as session, session.begin():
        advance_run(session, lock_work_run(session, run_id))
    with factory() as session:
        proposals = list(session.scalars(select(Step.id).where(Step.run_id == run_id, Step.stage == "proposal", Step.status == "pending")))
    assert len(proposals) == 3
    threads = [threading.Thread(target=execute_step, args=(step_id,), kwargs={"session_factory": factory, "adapter_registry": registry}) for step_id in proposals]
    for thread in threads:
        thread.start()
    try:
        deadline, authorized = time.monotonic() + 30, 0
        while time.monotonic() < deadline:
            with factory() as session:
                authorized = session.scalar(select(func.count()).select_from(Attempt).where(Attempt.run_id == run_id, Attempt.status == "authorized"))
            if authorized == 3:
                break
            time.sleep(0.05)
        assert authorized == 3, f"arrangement: all three proposals must be sent and in flight before the cutoff runs ({authorized} authorized)"
        with factory.begin() as session:
            run = lock_work_run(session, run_id)
            run.active_seconds, run.active_started_at = elapsed, utcnow()
        if path == "dispatcher_pass":
            reconcile_once(session_factory=factory)
        else:
            # One proposal returns first: its receipt advances the run while its two siblings are still in flight.
            with factory() as session:
                first = session.get(Step, proposals[0]).provider
            gates[first].set()
            threads[0].join(60)
            assert not threads[0].is_alive()
            with factory() as session:
                in_flight = session.scalar(select(func.count()).select_from(Attempt).where(Attempt.run_id == run_id, Attempt.status == "authorized"))
            assert in_flight == 2, f"arrangement: the first receipt must advance the run while both siblings are in flight ({in_flight})"
    finally:
        for gate in gates.values():
            gate.set()
        for thread in threads:
            thread.join(60)
    drain(factory, registry)
    with factory() as session:
        run = session.get(Run, run_id)
        proposal_steps = list(session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal")))
        skipped = [step.error_code for step in proposal_steps if step.status == "skipped"]
        outcomes = sorted((step.provider, step.status) for step in proposal_steps)
        discarded = sorted(attempt.provider for attempt in session.scalars(select(Attempt).where(Attempt.run_id == run_id))
                           if isinstance(attempt.response_json, dict) and attempt.response_json.get("content_discarded"))
    assert_corrected(not skipped, f"With {600 - elapsed:g} s left, the cutoff counted the run's own in-flight proposals and skipped them: {skipped}")
    assert_corrected(run.status == "completed", f"The meeting failed ({run.stop_reason}) after its paid proposals were discarded")
    assert_corrected(outcomes == [(provider, "succeeded") for provider in sorted(gates)] and not discarded,
                     f"Paid proposals were thrown away: proposals {outcomes}, content discarded for {discarded}")


@finding("worker-dispatch-5")
def test_no_paid_call_is_sent_with_a_deadline_it_cannot_meet(monkeypatch, tmp_path):
    """The finding's three parts (IMPROVEMENT_PLAN 7.4 fix #14): (a) proposals claimed with 216 to 230 s of the default
    600 s left, which the worker sent with deadlines of 1 to 15 s (the audit's probe p06); (b) a manual Retry offered when
    the retried call could only get seconds (probe_retry_offer and probe_c); (c) an operator file with 250 s of active
    time (probe_a)."""
    from dataclasses import replace

    from fastapi.testclient import TestClient
    from pydantic import ValidationError
    from round_robin.app import create_app
    from round_robin.orchestration.budget import remaining_active
    from round_robin.orchestration.policies import retryable_steps
    from round_robin.schemas.provider_configuration import ProviderConfiguration
    from test_provider_configuration import synthetic_configuration

    # (a) A live meeting whose earlier stages ran long reaches its proposals with 216 to 230 s left: the mandatory tail
    # (190 s) and the persistence margin (25 s) leave each proposal 1 to 15 s, which no proposal can meet.
    allow_live_configuration(monkeypatch)
    unmet = []
    for remaining in (216.0, 223.0, 230.0):
        db = make_factory(tmp_path / f"proposals_{remaining:g}")
        run_id = seed(db, suffix="short", config=live_configuration())
        fund(db)
        advisers = {provider: DeadlineAdviser(provider, bound="0.30") for provider in PROVIDERS}
        drive_until(db, advisers, run_id, "proposal")
        with db() as session:
            proposals = list(session.scalars(select(Step.id).where(Step.run_id == run_id, Step.stage == "proposal")))
        assert len(proposals) == 3
        for step_id in proposals:
            freeze_active_time(db, run_id, remaining)
            execute_step(step_id, session_factory=db, adapter_registry=advisers)
        with db() as session:
            steps = [(step.provider, step.status, step.error_code, step.calls)
                     for step in session.scalars(select(Step).where(Step.id.in_(proposals)).order_by(Step.provider))]
            reserved = [operation.reserved_usd for operation in session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id))
                        if isinstance(operation.metadata_json, dict) and operation.metadata_json.get("step_id") in proposals]
        db.kw["bind"].dispose()
        sent = sorted(round(seconds, 2) for adviser in advisers.values() for stage, seconds in adviser.deadlines if stage == "proposal")
        if sent or reserved or any(step[1:] != ("skipped", "deadline_infeasible", 0) for step in steps):
            unmet.append(f"{remaining:g} s left: deadlines {sent} s, reservations {reserved} USD, steps {steps}")
    assert_corrected(not unmet, "Proposals were authorized and sent with deadlines no proposal can meet, each booked as unknown at its "
                                f"full bound: {'; '.join(unmet)}")

    # (b) A synthesis, then an audit, runs out its whole 240 s stage timeout and leaves 150 s and 60 s. No automatic retry
    # fits and the meeting ends with limitations. A manual Retry would send the retried call with what is left less the
    # stage's tail and margin, 30 s and 35 s, under the 60 s that a synthesis or an audit needs.
    offered = []
    for stage, claimed_with in (("synthesis", 390.0), ("audit", 300.0)):
        db = make_factory(tmp_path / f"retry_{stage}")
        run_id = seed(db, suffix=f"retry_{stage}")
        advisers = {provider: DeadlineAdviser(provider, factory=db, run_id=run_id, runs_out=stage) for provider in PROVIDERS}
        step_id = drive_until(db, advisers, run_id, stage)
        freeze_active_time(db, run_id, claimed_with)
        execute_step(step_id, session_factory=db, adapter_registry=advisers)
        drain(db, advisers)
        with db() as session:
            run = session.get(Run, run_id)
            step = session.get(Step, step_id)
            left, eligible = remaining_active(run), [item.stage for item in retryable_steps(session, run)]
        assert run.status == "completed_with_limitations" and (step.status, step.error_code) == ("failed", "timeout"), (run.status, step.status, step.error_code)
        with api_client(db, tmp_path / f"api_{stage}") as client:
            snapshot = client.get(f"/api/runs/{run_id}/snapshot").json()
            response = client.post(f"/api/runs/{run_id}/retries", json={"command_id": str(uuid4()), "expected_run_version": snapshot["run"]["version"], "stage": stage})
        db.kw["bind"].dispose()
        accepted = response.status_code == 200
        if eligible or snapshot["retry_eligible"] or accepted:
            offered.append(f"{stage} with {left:g} s left: Retry offered for {eligible or snapshot['retryable_stages']}, POST /retries {response.status_code}")
    assert_corrected(not offered, f"A manual Retry was offered and accepted when the retried call could only get seconds: {'; '.join(offered)}")

    # (c) An operator file with 250 s of active time and the default 190 s tail: refused at configuration, and so at
    # preflight, with the active-time rule as its reason.
    configuration = synthetic_configuration()
    configuration["limits"]["active_seconds"] = 250
    try:
        ProviderConfiguration.model_validate(configuration)
        reason = None
    except ValidationError as error:
        reason = str(error)
    path = tmp_path / "providers-250.json"
    path.write_text(json.dumps(configuration))
    settings = replace(Settings(), provider_config_file=path, paid_access_enabled=True, artifact_directory=tmp_path / "artifacts-250")
    application = create_app(f"sqlite:///{tmp_path / 'short-budget.db'}", settings=settings, initialize=True)
    with TestClient(application) as client:
        meeting = client.post("/api/meetings", json={"command_id": str(uuid4()), "brief": meeting_brief().model_dump(mode="json")}).json()
        quote = client.post(f"/api/meetings/{meeting['id']}/preflight", json={"command_id": str(uuid4()), "expected_draft_revision": 1, "mode": "live"})
    application.state.session_factory.kw["bind"].dispose()
    code = quote.json().get("error", {}).get("code") if quote.status_code != 200 else None
    assert_corrected(reason is not None and "Active time must hold" in reason and quote.status_code == 422 and code == "provider_configuration_invalid",
                     f"An operator file with 250 s of active time is accepted (configuration error {reason!r}; preflight {quote.status_code} {code})")


#: What the third of three proposals meets at its claim in the finding (worker-dispatch-3): one of the four daily and
#: monthly caps, of the deployment or of the owner, left at an edge that holds the first two proposals' reservations but
#: not the third's, or a transient failure to read the operator file (EMFILE) at that claim.
CAP_EDGE_DENIALS = ("deployment_daily_budget_exhausted", "deployment_monthly_budget_exhausted", "owner_daily_budget_exhausted",
                    "owner_monthly_budget_exhausted", "frozen_configuration_unavailable")


def _to_proposals(application, client, advisers) -> tuple[str, dict]:
    """Start a live meeting through the API and run it to its proposals: admitted, its intake answered, three pending."""
    factory = application.state.session_factory
    run_id = start_live_meeting(client)
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
    with factory() as session:
        intake = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))
    assert execute_step(intake, session_factory=factory, adapter_registry=advisers)["status"] == "persisted"
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
    with factory() as session:
        proposals = {step.provider: step.id for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal", Step.status == "pending"))}
    assert sorted(proposals) == sorted(PROVIDERS), proposals
    return run_id, proposals


def _cap_edge_pilot(directory, monkeypatch) -> tuple[Decimal, dict]:
    """The verifier's pilot (its probe's _measure): a meeting of the same deployment, in a database of its own, at its
    proposals. Returns what that meeting itself counts against a cap there (its finish hold and its settled intake) and
    each proposal's conservative bound, as the worker computes it."""
    from fastapi.testclient import TestClient
    from round_robin.worker.tasks import build_request

    application, configuration = live_deployment(directory, monkeypatch)
    advisers = http_advisers(configuration)
    factory = application.state.session_factory
    with TestClient(application) as client:
        run_id, proposals = _to_proposals(application, client, advisers)
    session = factory()
    try:
        run = session.get(Run, run_id)
        bounds = {provider: Decimal(str(advisers[provider].conservative_bound(build_request(session, run, session.get(Step, step_id)))))
                  for provider, step_id in proposals.items()}
        own = operations_exposure(list(session.scalars(select(BudgetOperation))), period="daily")
    finally:
        session.rollback()
        session.close()
        factory.kw["bind"].dispose()
    return own, bounds


@finding("worker-dispatch-3")
def test_cap_denied_proposal_keeps_paid_siblings(tmp_path, monkeypatch):
    """The finding's arrangement (the audit's probe p03 and the verifier's scenario A): a live meeting started through the
    real API on a real operator file, in a deployment whose own usage (or its owner's) earlier today leaves a daily or
    monthly cap holding the meeting's finish hold and intake, two proposal reservations and half of the third. The openai
    and anthropic proposals are sent and in flight, as two prefork workers hold them, when the google proposal claims. The
    same with a transient failure to read the operator file at that claim instead. Nothing is stubbed but the vendors'
    transport (http_advisers) and, for that failure, one read of the operator file on the test's thread."""
    from concurrent.futures import ThreadPoolExecutor
    from decimal import ROUND_DOWN

    from fastapi.testclient import TestClient
    from round_robin.orchestration import configuration as frozen_configuration

    own, bounds = _cap_edge_pilot(tmp_path / "pilot", monkeypatch)
    assert own > 0 and sorted(bounds) == sorted(PROVIDERS) and all(bound > 0 for bound in bounds.values()), (own, bounds)
    cap = Decimal("20")
    earlier = (cap - own - bounds["openai"] - bounds["anthropic"] - bounds["google"] / 2).quantize(Decimal("0.000001"), rounding=ROUND_DOWN)
    real_read, unreadable = frozen_configuration.read_operator_configuration, []

    def read(path):
        # Only the third claim, on this thread, meets the failure: a held proposal's heartbeat reads the file too.
        if unreadable and threading.current_thread() is threading.main_thread():
            unreadable.pop()
            raise OSError(errno.EMFILE, "Too many open files")
        return real_read(path)

    monkeypatch.setattr(frozen_configuration, "read_operator_configuration", read)
    problems = []
    for denial in CAP_EDGE_DENIALS:
        capped = denial.removesuffix("_budget_exhausted") if denial.endswith("_budget_exhausted") else None
        scope, period = capped.split("_") if capped else (None, None)
        application, configuration = live_deployment(tmp_path / denial, monkeypatch, caps={f"{capped}_usd": str(cap)} if capped else None)
        factory = application.state.session_factory
        if capped:
            # Another owner's meetings earlier today for a deployment cap, the same owner's for an owner cap.
            with factory.begin() as session:
                session.add(BudgetOperation(id="earlier_today", owner_id=LOCAL_OWNER if scope == "owner" else "owner_elsewhere", run_id=None,
                                            kind="model", status="settled", reserved_usd=str(earlier), settled_usd=str(earlier),
                                            authorized_at=utcnow(), metadata_json={}))
        advisers = http_advisers(configuration)
        release = threading.Event()
        held = {provider: HeldProposal(advisers[provider], release) for provider in ("openai", "anthropic")}
        with TestClient(application) as client:
            run_id, proposals = _to_proposals(application, client, advisers)
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = {provider: executor.submit(execute_step, proposals[provider], session_factory=factory, adapter_registry={**advisers, **held})
                           for provider in held}
                try:
                    assert all(adviser.sent.wait(30) for adviser in held.values()), "arrangement: both proposals must be sent"
                    with factory() as session:
                        in_flight = {provider: session.get(Step, proposals[provider]).status for provider in held}
                    assert in_flight == {"openai": "authorized", "anthropic": "authorized"}, in_flight
                    if not capped:
                        unreadable.append(denial)
                    third = execute_step(proposals["google"], session_factory=factory, adapter_registry=advisers)
                    assert not unreadable, "arrangement: the third claim must read the operator file"
                    with factory() as session:
                        run = session.get(Run, run_id)
                        right_after = (run.status, run.stop_reason)
                        peak = list(session.scalars(select(BudgetOperation)))
                finally:
                    release.set()
                siblings = {provider: future.result(timeout=60)["status"] for provider, future in futures.items()}
            drain(factory, advisers)
            report = client.get(f"/api/runs/{run_id}/report").json()
        with factory() as session:
            run = session.get(Run, run_id)
            google = session.get(Step, proposals["google"])
            google_attempts = session.scalar(select(func.count()).select_from(Attempt).where(Attempt.step_id == google.id))
            attempts = list(session.scalars(select(Attempt).where(Attempt.run_id == run_id)))
            discarded = sorted(f"{session.get(Step, attempt.step_id).stage} {attempt.provider}" for attempt in attempts
                               if isinstance(attempt.response_json, dict) and attempt.response_json.get("content_discarded"))
            kept = sorted(step.provider for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal", Step.status == "succeeded")))
            finals = sorted(step.stage for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.stage.in_(["synthesis", "audit"]), Step.status == "succeeded")))
            operations = list(session.scalars(select(BudgetOperation)))
        factory.kw["bind"].dispose()
        if capped:
            # Spend stays within the cap at the third claim, the meeting's peak reservation, and after it.
            for rows in (peak, operations):
                counted = [row for row in rows if scope == "deployment" or row.owner_id == LOCAL_OWNER]
                assert operations_exposure(counted, period=period) <= cap, (denial, operations_exposure(counted, period=period))
        expected = ({"status": "policy_skipped", "code": denial}, ("running", None), {"openai": "persisted", "anthropic": "persisted"},
                    ("skipped", denial, 0, 0), ["anthropic", "openai"], ["audit", "synthesis"], [],
                    ("completed_with_limitations", "protocol_complete"), ("completed_with_limitations", True, "reported"))
        observed = (third, right_after, siblings, (google.status, google.error_code, google.calls, google_attempts), kept, finals, discarded,
                    (run.status, run.stop_reason), (report.get("execution_status"), report.get("recommendation") is not None, (report.get("usage") or {}).get("status")))
        if observed != expected:
            problems.append(f"{denial}: the third proposal's claim returned {third} and left the run {right_after}; the in-flight proposals' "
                            f"receipts were {siblings}; proposal google is {google.status} ({google.error_code}) with {google.calls} call(s); "
                            f"proposals kept {kept}, final roles {finals}, paid content discarded for {discarded}; the meeting ended "
                            f"{run.status} ({run.stop_reason}) and its report reads {observed[-1]}")
    assert_corrected(not problems, "A proposal refused by a daily or monthly cap, or by a transient read of the operator file, ended its meeting "
                                   f"and discarded the proposals already sent and paid for: {'; '.join(problems)}")


def _back_one_day(factory) -> None:
    """Move every ledger row one day into the past, which is how the period windows see the next morning (the audit's probes)."""
    with factory.begin() as session:
        for operation in session.scalars(select(BudgetOperation)):
            operation.authorized_at = operation.authorized_at - timedelta(days=1)


@finding("budget-admission-1")
def test_unknown_spend_counts_in_its_own_period_only(factory, monkeypatch, tmp_path):
    """Each amount counts in the UTC day and month it was authorized in; unresolved exposure is bounded by the open-liability
    cap instead of being carried into every later window; error responses a vendor's billing rules do not charge, and
    connections that were never made, cost nothing; and a vendor's statement for a closed period releases what no receipt
    can (the audit's fix #15; docs/adr/0011)."""
    def script(provider, request, n):
        if request.stage == "proposal" and provider == "google":
            return ProviderFailure("timeout", retryable=False, may_have_sent=True)
        if request.stage == "intake":
            return None
        reference = ref_for(request, "option_a")
        return {"recommendation_option_id": "option_a", "reference_ids": [reference]}

    # (a) The audit's arrangement: a sent proposal times out, so what it cost is unknown.
    meeting = run_live(factory, monkeypatch, script, suffix="ba1")
    with factory() as session:
        operations = list(session.scalars(select(BudgetOperation)))
    unknown = [operation for operation in operations if operation.status == "unknown"]
    assert unknown, [operation.status for operation in operations]
    later = max(operation.authorized_at for operation in unknown) + timedelta(days=2)
    carried = operations_exposure(unknown, now=later, period="daily")
    assert_corrected(carried == 0, f"USD {carried} of unknown exposure from an earlier day still counts against today's daily cap")
    next_month = operations_exposure(unknown, now=max(operation.authorized_at for operation in unknown) + timedelta(days=40), period="monthly")
    assert_corrected(next_month == 0, f"USD {next_month} of unknown exposure from an earlier month still counts against this month's cap")
    own = sum((Decimal(operation.reserved_usd) for operation in unknown), Decimal("0"))
    assert operations_exposure(unknown, now=unknown[0].authorized_at, period="daily") == own

    # (b) Liveness: with a USD 0.70 daily cap, a meeting needs USD 0.55 of it at its peak (its 0.40 finish hold, a 0.10 call
    # and its settled calls), so carrying each day's unknown 0.10 into the next stopped every meeting from the second day.
    fund(factory, limit="0.70")
    registry = {provider: ScriptedAdviser(provider, script) for provider in PROVIDERS}
    outcomes = []
    for day in range(1, 7):
        _back_one_day(factory)
        run_id = seed(factory, suffix=f"ba1_day{day}", config=live_configuration())
        drain(factory, registry)
        with factory() as session:
            run = session.get(Run, run_id)
            outcomes.append((day, run.status, run.stop_reason))
    denied = [outcome for outcome in outcomes if outcome[1] not in {"completed", "completed_with_limitations"} or "budget" in outcome[2]]
    assert_corrected(not denied, f"Meetings are refused because earlier days' unknown exposure fills today's cap: {denied}")

    # (c) Error feeders: a Google error response with Google's own error body is not billed (aistudio.google.com/docs/billing),
    # and a connection that was never made sent nothing.
    from backend.tests.test_providers import configuration, packet
    from round_robin.providers.http import HTTPProvider

    def failure(provider, answer):
        adapter = HTTPProvider(provider, configuration(provider), transport=httpx.MockTransport(answer), api_key="synthetic-key")
        with pytest.raises(ProviderFailure) as raised:
            adapter.generate(packet())
        return raised.value

    def overloaded(request):
        return httpx.Response(503, json={"error": {"code": 503, "message": "The model is overloaded.", "status": "UNAVAILABLE"}})

    def refused(request):
        raise httpx.ConnectError("synthetic connection refused", request=request)

    google = failure("google", overloaded)
    assert google.code == "transient" and google.retryable
    assert_corrected(getattr(google, "not_billed", False) is True, "A Google 503 with Google's error body, which Google does not bill, is booked as unknown exposure")
    unsent = failure("openai", refused)
    assert unsent.code == "connection_failure"
    assert_corrected(unsent.may_have_sent is False, "A connection that was never made is booked as possibly sent, so as unknown exposure")

    # (d) The open liability counts every unresolved amount once, and the vendor's final statement for the closed day
    # releases the unknown proposal that no per-request receipt can (it has no provider request identity).
    from round_robin.operations.recovery import book_statement
    from round_robin.orchestration.budget import open_liability
    with factory() as session:
        everything = list(session.scalars(select(BudgetOperation)))
        unresolved = [operation for operation in everything if operation.status in {"reserved", "unknown", "held"}]
        first = session.get(BudgetOperation, unknown[0].id)
        day = first.authorized_at.date().isoformat()
        google_calls = set(session.scalars(select(Attempt.id).where(Attempt.provider == "google")))
        same_day = [operation for operation in unresolved if operation.authorized_at.date().isoformat() == day and operation.id in google_calls]
    assert open_liability(everything) == sum((Decimal(operation.reserved_usd) for operation in unresolved), Decimal("0")) > 0
    statement = tmp_path / "google-statement.json"
    statement.write_text(json.dumps({"provider": "google", "period": day, "final": True, "statement_id": "synthetic-google-statement",
                                     "total_usd": "0", "usage_evidence": {"source": "synthetic vendor statement"}}))
    booked = book_statement(factory, provider="google", period=day, statement=statement)
    with factory() as session:
        after = list(session.scalars(select(BudgetOperation)))
        released = session.get(BudgetOperation, first.id)
    assert_corrected(released.status == "settled" and booked["booked"] == len(same_day) and open_liability(after) == open_liability(everything) - sum(
        (Decimal(operation.reserved_usd) for operation in same_day), Decimal("0")), f"The vendor's statement for {day} did not release its unknown calls: {booked}")


@finding("persistence-schema-2")
def test_an_oversized_backup_alerts_instead_of_locking_the_deployment(factory, tmp_path, monkeypatch):
    from round_robin.operations import recovery

    run_simulated(factory, suffix="ps2")
    monkeypatch.setattr(recovery, "MAX_SNAPSHOT_BYTES", 1024)
    artifacts = tmp_path / "private"
    artifacts.mkdir()
    try:
        recovery.backup(factory.kw["bind"], artifacts, tmp_path / "backup", tmp_path / "manifest.jsonl", control_directory=tmp_path / "durability-control")
    except recovery.OperationError:
        pass
    with api_client(factory, tmp_path) as client:
        created = client.post("/api/meetings", json={"command_id": str(uuid4()), "brief": meeting_brief().model_dump(mode="json")})
    assert_corrected(created.status_code == 201, f"An oversized routine backup locks every write ({created.status_code} {created.json().get('detail', {})})")


#: Plain words, so Markdown escaping in an export leaves them intact.
TAMPERED = "TAMPERED sign the contract today"


def _answered_objection(provider, request, n):
    """The audit probes' meeting: a material objection that the synthesis and the audit only answer."""
    reference = min(request.allowed_reference_ids) if request.allowed_reference_ids else None
    if request.stage == "proposal" and provider == "openai":
        return {"objections": [{"alias": "new_objection_1", "concern": "Installation inclusion needs independent review.", "severity": "material",
                                "reference_ids": [reference]}]}
    if request.stage in {"synthesis", "audit"} and request.open_objections:
        return {"objection_responses": [{"objection_id": item["id"], "disposition": "answered", "response": "The supplied passage addresses the requirement.",
                                         "reference_ids": [reference]} for item in request.open_objections if item["severity"] == "material"]}
    return None


def _plain_sha256(value) -> str:
    return __import__("hashlib").sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def _recompute_unkeyed_digests(session, run_id):
    """What a writer who can edit the database but does not hold the key does next: recompute every plain SHA-256 that the
    run's rows and journal events carry (none before persistence-schema-5's fix), as the audit's coordinated edits did."""
    steps = {step.id: step for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.result_json.is_not(None)))}
    for step in steps.values():
        if getattr(step, "result_sha256", None) is not None:
            step.result_sha256 = _plain_sha256(step.result_json)
    reports = {row.id: row for row in session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id))}
    for row in reports.values():
        if getattr(row, "content_sha256", None) is not None:
            row.content_sha256 = _plain_sha256(row.content)
    for event in session.scalars(select(Event).where(Event.run_id == run_id)):
        payload = event.payload if isinstance(event.payload, dict) else {}
        if "result_sha256" in payload and payload.get("step_id") in steps:
            event.payload = {**payload, "result_sha256": _plain_sha256(steps[payload["step_id"]].result_json)}
        if "content_sha256" in payload and payload.get("report_id") in reports:
            event.payload = {**payload, "content_sha256": _plain_sha256(reports[payload["report_id"]].content)}


def _forge(case):
    """One of the audit's direct SQL edits of saved state (probe_report_integrity, f5_integrity_probe,
    probe_unverified_decision_fields, probe_journal_downgrade and _full), as a function of (session, run_id)."""
    def report(session, run_id):
        return session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id))

    def prose(session, run_id):
        row = report(session, run_id)
        content = json.loads(json.dumps(row.content))
        content["tradeoff"] = "TAMPERED tradeoff text that no adviser wrote."
        content["next_action"] = TAMPERED
        content["main_reasons"] = ["TAMPERED reason"]
        if content.get("recommendation"):
            content["recommendation"]["summary"] = "TAMPERED: choose the most expensive supplier immediately."
        row.content = content

    def subtotals(session, run_id):
        row = report(session, run_id)
        content = json.loads(json.dumps(row.content))
        option = next(item for item in content["comparison"] if item["known_subtotal"] is not None)
        calculation = next(item for item in content["calculations"] if item["id"] == option["calculation_id"])
        option["known_subtotal"] = calculation["known_subtotal"] = "0.01"
        option["label"] = TAMPERED
        row.content = content

    def legacy_tags(session, run_id):
        row = report(session, run_id)
        content = json.loads(json.dumps(row.content))
        content.pop("algorithm_policy_version", None)
        content.pop("evidence_ids", None)
        content["next_action"] = TAMPERED
        row.content = content

    def contribution(session, run_id):
        step = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "synthesis", Step.status == "succeeded"))
        result = json.loads(json.dumps(step.result_json))
        result["output"]["summary"] = TAMPERED
        step.result_json = result

    def evidence(session, run_id):
        row = report(session, run_id)
        source = session.get(EvidenceRecord, row.content["evidence_ids"][0])
        content = json.loads(json.dumps(source.content))
        content["text"] = TAMPERED
        content["source_title"] = TAMPERED
        content["sha256"] = source.sha256 = __import__("hashlib").sha256(TAMPERED.encode()).hexdigest()
        source.content = content

    def resolved(session, run_id, *, journal: bool):
        """Forge 'resolved' on the objection the audit only answered, behind one of the reader's old escape hatches."""
        row = report(session, run_id)
        content = json.loads(json.dumps(row.content))
        issue = next(item for item in content["issues"] if item["concern"].startswith("Installation inclusion"))
        final = issue["events"][-1]
        issue["status"], final["disposition"] = "resolved", "resolved"
        content["assessment"]["unresolved_critical_defect"] = False
        events = list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "discussion.obligation_recorded")))
        if journal:
            for event in events:  # Hatch 1: a report with no journal was taken for one saved before the journal existed.
                session.delete(event)
        else:
            for event in events:
                if event.payload["event"]["id"] == final["id"]:
                    payload = json.loads(json.dumps(event.payload))
                    payload["event"]["disposition"] = "resolved"
                    event.payload = payload
            step = session.get(Step, final["step_id"])
            result = json.loads(json.dumps(step.result_json))
            for response in result["output"]["objection_responses"]:
                if response["objection_id"] == issue["id"]:
                    response["disposition"] = "resolved"
            step.result_json = result
            for committed in session.scalars(select(Step).where(Step.run_id == run_id, Step.result_json.is_not(None))):
                # Hatch 2: a contribution without its attempt identity was taken for one saved before attempts existed.
                committed.result_json = {key: value for key, value in committed.result_json.items() if key != "attempt_id"}
        row.content = content

    return {"prose": prose, "subtotals": subtotals, "legacy_tags": legacy_tags, "contribution": contribution, "evidence": evidence,
            "journal_hatch": lambda session, run_id: resolved(session, run_id, journal=True),
            "attempt_hatch": lambda session, run_id: resolved(session, run_id, journal=False)}[case]


FORGERIES = ("prose", "subtotals", "legacy_tags", "contribution", "evidence", "journal_hatch", "attempt_hatch")


@finding("persistence-schema-5")
def test_an_altered_saved_report_or_contribution_is_refused_on_read_and_on_export(factory, tmp_path):
    """A direct SQL edit of a saved report's decision fields, of a committed contribution or of the evidence a report cites,
    even with every unkeyed digest recomputed and through the reader's old escape hatches, is never served or exported as
    the original: every read checks the publication seal first (persistence-schema-5)."""
    meetings = {case: run_simulated(factory, _answered_objection, suffix=f"ps5_{case}").run_id for case in ("control", *FORGERIES)}
    with factory() as session:
        for run_id in meetings.values():
            row = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id))
            assert row is not None and any(item["status"] == "answered_pending_review" for item in row.content["issues"])
    for case in FORGERIES:
        with factory.begin() as session:
            _forge(case)(session, meetings[case])
            _recompute_unkeyed_digests(session, meetings[case])
    served = {}
    with api_client(factory, tmp_path) as client:
        control = client.get(f"/api/runs/{meetings['control']}/report")
        assert control.status_code == 200, control.text
        for case in FORGERIES:
            run_id = meetings[case]
            shown = []
            for path in ("report", "snapshot", "messages"):
                response = client.get(f"/api/runs/{run_id}/{path}")
                assert response.status_code in {200, 503}, (case, path, response.text)
                forged_status = '"status":"resolved"' in response.text.replace(" ", "") and case.endswith("hatch")
                if response.status_code == 200 and (TAMPERED in response.text or forged_status):
                    shown.append(path)
            with factory() as session:
                report_id = session.scalar(select(ReportVersion.id).where(ReportVersion.run_id == run_id))
            export = client.post(f"/api/runs/{run_id}/exports", json={"command_id": str(uuid4()), "report_id": report_id, "format": "markdown"})
            assert export.status_code in {200, 409}, (case, export.text)
            if export.status_code == 200 and export.json()["download_url"]:
                body = client.get(export.json()["download_url"]).text
                if TAMPERED in body or case.endswith("hatch") and "Status: resolved" in body:
                    shown.append("export")
            if shown:
                served[case] = shown
    assert_corrected(not served, f"Altered saved state is served and exported as the original: {served}")


@finding("security-3")
def test_attestation_receipts_do_not_grow_with_history(factory, monkeypatch, tmp_path):
    def script(provider, request, n):
        if request.stage == "intake":
            return None
        a = ref_for(request, "option_a")
        return {"recommendation_option_id": "option_a", "reference_ids": [a], "constraints": [verdict("option_a", "requirement_goal", "pass", a)]}

    meeting = run_live(factory, monkeypatch, script, suffix="s3")
    sizes = []
    with api_client(factory, tmp_path) as client:
        for index in range(12):
            view = client.get(f"/api/runs/{meeting.run_id}/assessments").json()
            target = next(item for item in view["targets"] if item["target_type"] == "requirement" and item["option_id"] == "option_a")
            command_id = str(uuid4())
            response = client.post(f"/api/runs/{meeting.run_id}/assessments", json={
                "command_id": command_id, "expected_run_version": view["run_version"], "target_type": "requirement", "option_id": "option_a",
                "requirement_id": target["requirement_id"], "target_hash": target["target_hash"], "reference_ids": target["reference_ids"][:1],
                "result": "pass" if index % 2 == 0 else "fail", "valid_until": None,
                "attestation": f"Attestation number {index}: I checked the exact supplied scope myself."})
            assert response.status_code == 201, response.text
            with factory() as session:
                sizes.append(len(json.dumps(session.get(Command, (OWNER, command_id)).result)))
    assert_corrected(sizes[-1] <= 2 * sizes[0], f"Each attestation receipt copies every earlier record: {sizes[0]} bytes grow to {sizes[-1]} after 12")


@finding("gap-flagged-lows-2")
def test_abandon_tombstones_for_unseen_commands_are_bounded(factory, tmp_path):
    from round_robin.operations.maintenance import maintenance

    with api_client(factory, tmp_path) as client:
        for _ in range(30):
            assert client.post(f"/api/commands/{uuid4()}/abandon").status_code == 200
    artifacts = tmp_path / "private"
    artifacts.mkdir(exist_ok=True)
    maintenance(factory, artifacts, now=utcnow() + timedelta(days=400))
    with factory() as session:
        remaining = session.scalar(select(func.count()).select_from(Command).where(Command.command_type == "abandoned"))
    assert_corrected(remaining < 30, f"{remaining} abandon tombstones for never-seen command ids remain forever; nothing prunes them")


# --- orchestration-control-8: a protocol release never fails a meeting in flight ---------------------------------------

def _release_outcome(factory, client, run_id: str) -> dict:
    """What a meeting ended with, as compared between a deployment with and without a protocol release."""
    with factory() as session:
        run = session.get(Run, run_id)
        steps = sorted((step.stage, step.stage_iteration, step.provider, step.status, step.error_code or "")
                       for step in session.scalars(select(Step).where(Step.run_id == run_id)))
        report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id).order_by(ReportVersion.version.desc()).limit(1))
        attempts = list(session.scalars(select(Attempt).where(Attempt.run_id == run_id)))
        calls = len(attempts)
        discarded = sum(isinstance(attempt.response_json, dict) and attempt.response_json.get("content_discarded") is True for attempt in attempts)
    content = report.content if report else {}
    read = client.get(f"/api/runs/{run_id}/report")
    return {"status": run.status, "stop_reason": run.stop_reason, "steps": steps, "provider_calls": calls, "discarded_results": discarded,
            "recommendation": (content.get("recommendation") or {}).get("option_id"), "obligations": len(content.get("issues", [])),
            "report_read": read.status_code}


def _meetings_across_a_release(factory, tmp_path, release=None) -> dict:
    """Meeting A waits for the owner's answers, meeting B is in its proposals and meeting C is queued behind it when
    ``release`` (if any) is deployed, during B's third adviser's paid proposal call, as in the kit's probe B. The owner
    then answers A through POST /clarifications. Meeting F is started after the release. Returns their outcomes."""
    awaiting = seed(factory, brief=meeting_brief().model_copy(update={"horizon_months": None}), suffix="oc8_a")
    drain(factory)
    with factory() as session:
        assert session.get(Run, awaiting).status == "awaiting_input", "meeting A's intake asks for the horizon"
    running, queued = seed(factory, suffix="oc8_b"), seed(factory, suffix="oc8_c")
    deployed = []

    class DeployDuringCall(SimulatedProvider):
        def generate(self, request):
            result = super().generate(request)
            if release is not None and request.run_id == running and request.stage == "proposal" and not deployed:
                deployed.append(release())
            return result

    registry = {"openai": SimulatedProvider("openai"), "anthropic": SimulatedProvider("anthropic"), "google": DeployDuringCall("google")}
    drain(factory, registry)
    assert deployed or release is None, "the release was deployed during meeting B's proposals"
    with api_client(factory, tmp_path) as client:
        with factory() as session:
            version = session.get(Run, awaiting).version
        answer = client.post(f"/api/runs/{awaiting}/clarifications", json={"command_id": str(uuid4()), "expected_run_version": version,
                                                                             "brief": meeting_brief().model_dump(mode="json")})
        assert answer.status_code == 200, answer.text
        drain(factory, registry)
        started_after = seed(factory, suffix="oc8_f")
        drain(factory, registry)
        outcomes = {label: _release_outcome(factory, client, run_id)
                    for label, run_id in (("A, awaiting the owner's answers", awaiting), ("B, in its proposals", running), ("C, queued", queued))}
        with factory() as session:
            pinned = session.get(Run, started_after).configuration["discussion_policy"]
        after = _release_outcome(factory, client, started_after)
    return {"in_flight": outcomes, "started_after": after, "pinned_after": pinned}


@finding("orchestration-control-8")
@pytest.mark.parametrize("release", ["profile", "profile_and_openings"])
def test_deploy_compatibility_every_meeting_finishes_the_protocol_version_it_pinned(factory, monkeypatch, tmp_path, release):
    """A protocol release is deployed while meeting A awaits the owner's answers, meeting B's third proposal call is in
    flight and meeting C is queued (backend/tests/protocol_releases.py): the kit's edit of the experiment-only
    bounded_debate profile, alone ("profile") or with opening rules that open one more obligation for every contribution
    ("profile_and_openings"). Each meeting must end exactly as it ends without the release, with every paid result kept
    and its report readable, and a meeting started afterwards runs the released version; a descriptor naming an unknown
    version, or a released version with a wrong digest, is still refused before any call. Ports the kit's
    probe_policy_hash_deploy.py and probe_f8_policy_deploy_api.py (orchestration-control-8)."""
    from backend.tests.protocol_releases import RELEASED_VERSION, deploy_protocol_release, registry_available
    openings = release == "profile_and_openings"
    control_factory = make_factory(tmp_path / "control")
    try:
        control = _meetings_across_a_release(control_factory, tmp_path / "control-api")
    finally:
        control_factory.kw["bind"].dispose()
    assert all(item["status"] == "completed" and item["report_read"] == 200 for item in control["in_flight"].values()), control
    released = _meetings_across_a_release(factory, tmp_path, release=lambda: deploy_protocol_release(monkeypatch.setattr, openings=openings))
    changed = {label: {key: f"{control['in_flight'][label][key]!r} without the release, {outcome[key]!r} with it"
                       for key in outcome if outcome[key] != control["in_flight"][label][key]}
               for label, outcome in released["in_flight"].items()}
    changed = {label: difference for label, difference in changed.items() if difference}
    assert_corrected(not changed, f"A protocol release that edits only the experiment-only bounded_debate profile"
                                  f"{' and the opening rules' if openings else ''} changed or failed meetings in flight: {changed}")
    after, before = released["started_after"], control["started_after"]
    assert_corrected(registry_available() and released["pinned_after"]["version"] == RELEASED_VERSION
                     and after["status"] in {"completed", "completed_with_limitations"} and after["report_read"] == 200
                     and (after["obligations"] > before["obligations"] if openings else after == before),
                     f"A meeting started after the release does not run the released version: pinned {released['pinned_after']}, "
                     f"ended {after}, without the release {before}")
    from round_robin.orchestration import protocol
    unknown = {**protocol.policy_descriptor(), "version": "bounded-independent-review-v0-unknown"}
    tampered = {**protocol.policy_descriptor(version=protocol.LEGACY_POLICY_VERSION), "sha256": "0" * 64}
    refused = {}
    for label, descriptor in (("unknown version", unknown), ("wrong digest", tampered)):
        run_id = seed(factory, suffix=f"oc8_{label.split()[0]}", config={**run_configuration(Settings(), "simulated"), "discussion_policy": descriptor})
        drain(factory)
        with factory() as session:
            run = session.get(Run, run_id)
            calls = session.scalar(select(func.count()).select_from(Attempt).where(Attempt.run_id == run_id))
            refused[label] = (run.status, run.stop_reason, calls)
    assert_corrected(all(outcome == ("failed", "discussion_policy_incompatible", 0) for outcome in refused.values()),
                     f"A descriptor naming an unknown version or a wrong digest is no longer refused before any call: {refused}")
