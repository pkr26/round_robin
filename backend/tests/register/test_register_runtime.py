"""Register checks: dispatch, admission, durability, budgets and storage growth.

These are class (a1) findings in code that survives every redesign. Each check
drives the real worker, dispatcher, ledger and API against a private database.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
import errno
import json
import threading
import time
from uuid import uuid4

from sqlalchemy import func, select, update

from audit_register import assert_corrected, finding
from register_support import (OWNER, allow_live_configuration, api_client, dispatcher_pass, drain, factory, fund,  # noqa: F401
                              live_configuration, make_factory, meeting_brief, ref_for, run_dispatcher_main, run_live, run_simulated,
                              seed, verdict)
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Command, Outbox, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.dispatcher.service import reconcile_once
from round_robin.operations.durability import mark_failure, storage_check
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import operations_exposure
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import ProviderFailure, ProviderResult
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker.tasks import execute_step


def deployment_flags(factory) -> dict:
    with factory() as session:
        deployment, _ = lock_policies(session, "owner_operator")
        return dict(deployment.metadata_json)


@finding("complexity-metrics-1")
def test_one_report_error_does_not_stop_dispatch_for_every_run(factory, monkeypatch):
    poisoned = seed(factory, suffix="poisoned")
    for _ in range(2):
        with factory() as session, session.begin():
            advance_run(session, lock_work_run(session, poisoned))
    with factory.begin() as session:
        # A saved status outside the report contract makes publication raise a ValueError.
        session.execute(update(Step).where(Step.run_id == poisoned).values(status="succeded"))
        session.get(Run, poisoned).active_started_at = utcnow() - timedelta(seconds=700)
        session.execute(update(Outbox).where(Outbox.run_id == poisoned).values(status="done"))
    healthy = seed(factory, suffix="healthy")
    try:
        published = run_dispatcher_main(monkeypatch, factory, waits=3)
        stopped_by = None
    except Exception as error:  # the observation: the loop must survive
        published, stopped_by = [], type(error).__name__
    assert_corrected(stopped_by is None, f"One run's report error ({stopped_by}) terminated the dispatcher loop")
    assert_corrected(any(argument == healthy for _, argument in published), "Another owner's queued run was never dispatched")


class InFlightDurabilityFailure(SimulatedProvider):
    """While the first call is in flight, storage fails and the durability marker cannot be written."""

    def __init__(self, provider, trigger):
        super().__init__(provider)
        self.trigger = trigger

    def generate(self, request):
        result = super().generate(request)
        if self.trigger:
            trigger, self.trigger = self.trigger, None
            trigger()
        return result


@finding("concurrency-durability-1")
def test_a_fenced_post_send_result_cannot_wedge_the_admission_slot(factory, tmp_path):
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("a regular file, so the marker directory beneath it cannot be created")
    trigger = lambda: mark_failure(factory, "artifact_storage_failed", artifact_directory=artifacts, control_directory=blocked / "control")
    registry = {provider: InFlightDurabilityFailure(provider, trigger if provider == "openai" else None) for provider in ("openai", "anthropic", "google")}
    stuck = seed(factory, suffix="a")
    dispatcher_pass(factory, registry, passes=3)
    with factory() as session:
        assert session.scalar(select(Attempt).where(Attempt.run_id == stuck)) is not None
    assert registry["openai"].trigger is None, "the storage failure must land while the first paid call is in flight"
    # The operator recovers storage and clears the gate well before the 150 s lease ends.
    storage_check(factory, artifacts, clear=True, control_directory=tmp_path / "control")
    dispatcher_pass(factory, registry, passes=3)
    with factory.begin() as session:
        for step in session.scalars(select(Step).where(Step.run_id == stuck, Step.status == "authorized")):
            step.lease_expires_at = utcnow() - timedelta(seconds=1)
        session.get(Run, stuck).active_started_at = utcnow() - timedelta(seconds=700)
    dispatcher_pass(factory, registry, passes=5)
    with factory() as session:
        run = session.get(Run, stuck)
        status, authorized = run.status, session.scalar(select(func.count()).select_from(Step).where(Step.run_id == stuck, Step.status == "authorized"))
    assert_corrected(status != "running", f"The run stays running past its active limit with {authorized} step(s) left 'authorized', holding the only admission slot")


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


@finding("docs-eng-failure-ops-2")
def test_an_unrelated_storage_error_never_fails_meetings_or_the_deployment(factory, monkeypatch, tmp_path):
    from round_robin.reports.storage import ArtifactStore

    # 1. One export hits the per-process file-descriptor limit (EMFILE).
    exports = make_factory(tmp_path / "exports")
    finished = run_simulated(exports, suffix="deo2_export")
    with api_client(exports, tmp_path / "export_app") as client, monkeypatch.context() as patch:
        report = client.get(f"/api/runs/{finished.run_id}/report").json()
        patch.setattr(ArtifactStore, "put", lambda self, content: (_ for _ in ()).throw(OSError(errno.EMFILE, "Too many open files")))
        client.post(f"/api/runs/{finished.run_id}/exports", json={"command_id": str(uuid4()), "report_id": report["id"], "format": "markdown"})
        ready = client.get("/ready")
    gate_tripped = bool(deployment_flags(exports).get("durability_compromised"))
    exports.kw["bind"].dispose()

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

    assert_corrected(not gate_tripped and ready.status_code == 200,
                     f"One export hitting EMFILE trips the deployment-wide durability gate (/ready {ready.status_code})")
    assert_corrected(attempt.response_json.get("content_discarded") is not True, "The in-flight paid result is discarded because unrelated storage failed")
    assert_corrected(not any(status == "failed" for status, _ in outcomes.values()),
                     f"Every running and queued meeting is permanently failed, not paused: {outcomes}")


@finding("orchestration-control-2")
def test_the_cutoff_never_skips_a_runs_own_sent_proposals(factory):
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
    deadline, authorized = time.monotonic() + 30, 0
    while time.monotonic() < deadline:
        with factory() as session:
            authorized = session.scalar(select(func.count()).select_from(Attempt).where(Attempt.run_id == run_id, Attempt.status == "authorized"))
        if authorized == 3:
            break
        time.sleep(0.05)
    if authorized != 3:  # release the gated proposals before failing the arrangement
        for gate in gates.values():
            gate.set()
        for thread in threads:
            thread.join(60)
    assert authorized == 3, f"arrangement: all three proposals must be sent and in flight before the cutoff runs ({authorized} authorized)"
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        run.active_seconds, run.active_started_at = 245.0, utcnow()
    reconcile_once(session_factory=factory)
    for gate in gates.values():
        gate.set()
    for thread in threads:
        thread.join(60)
    drain(factory, registry)
    with factory() as session:
        run = session.get(Run, run_id)
        skipped = [step.error_code for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal")) if step.status == "skipped"]
    assert_corrected(not skipped, f"With 355 s left, the cutoff counted the run's own in-flight proposals and skipped them: {skipped}")
    assert_corrected(run.status == "completed", f"The meeting failed ({run.stop_reason}) after its paid proposals were discarded")


@finding("budget-admission-1")
def test_unknown_spend_counts_in_its_own_period_only(factory, monkeypatch):
    def script(provider, request, n):
        if request.stage == "proposal" and provider == "google":
            return ProviderFailure("timeout", retryable=False, may_have_sent=True)
        if request.stage == "intake":
            return None
        reference = ref_for(request, "option_a")
        return {"recommendation_option_id": "option_a", "reference_ids": [reference]}

    meeting = run_live(factory, monkeypatch, script, suffix="ba1")
    with factory() as session:
        operations = list(session.scalars(select(BudgetOperation)))
    unknown = [operation for operation in operations if operation.status == "unknown"]
    assert unknown, [operation.status for operation in operations]
    later = max(operation.authorized_at for operation in unknown) + timedelta(days=2)
    carried = operations_exposure(unknown, now=later, period="daily")
    assert_corrected(carried == 0, f"USD {carried} of unknown exposure from an earlier day still counts against today's daily cap")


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
