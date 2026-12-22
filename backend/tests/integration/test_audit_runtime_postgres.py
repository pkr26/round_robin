"""Scheduler row locking under immediate successful PostgreSQL delivery."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import importlib
import json

from fastapi.testclient import TestClient
import pytest

from sqlalchemy import func, select, text, update

from backend.tests.integration.test_postgres_api import postgres_app
from backend.tests.test_audit_runtime_fixes import exercise_waiting_advances
from backend.tests.test_orchestration import seed
from backend.tests.test_api import command, create, start
from backend.tests.test_provider_configuration import synthetic_configuration
from round_robin.database.models import BudgetOperation, Outbox, ReportVersion, Run, Step, utcnow
from round_robin.database.services import enqueue, lock_policies
from round_robin.dispatcher.service import reconcile_once
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import open_liability, operations_exposure
from round_robin.orchestration.controller import advance_run
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker.tasks import execute_step


def test_immediate_broker_delivery_deduplicates_waiting_advances(postgres_app, monkeypatch):
    exercise_waiting_advances(postgres_app.state.session_factory, monkeypatch, synchronous_sender=True)


def test_competing_advance_producers_retain_one_durable_intention(postgres_app):
    factory = postgres_app.state.session_factory
    run_id = seed(factory)
    def produce(_):
        with factory.begin() as session:
            enqueue(session, lock_work_run(session, run_id))
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(produce, range(12)))
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(Outbox).where(Outbox.kind == "advance")) == 1


def test_expired_retry_funds_do_not_block_a_fresh_accepted_run(postgres_app, tmp_path, monkeypatch):
    """The original API -> worker-loss -> period-rollover budget failure."""
    now = [utcnow()]
    for name in ("api.preflight", "api.events", "orchestration.admission", "orchestration.budget",
            "orchestration.configuration", "orchestration.controller", "orchestration.circuits",
            "orchestration.policies", "worker.tasks", "dispatcher.service", "database.services"):
        module = importlib.import_module("round_robin." + name)
        if hasattr(module, "utcnow"):
            monkeypatch.setattr(module, "utcnow", lambda: now[0])
    config = synthetic_configuration()
    config["aggregate_funding"].update(owner_daily_usd="0.60", owner_monthly_usd="0.60")
    path = tmp_path / "providers.json"
    path.write_text(json.dumps(config))
    settings = replace(postgres_app.state.settings, provider_config_file=path, paid_access_enabled=True)
    postgres_app.state.settings = settings
    monkeypatch.setattr("round_robin.orchestration.configuration.settings", settings)
    factory = postgres_app.state.session_factory

    class LostSynthesis(SimulatedProvider):
        def conservative_bound(self, request):
            return Decimal("0.02")
        def generate(self, request):
            if request.stage == "synthesis":
                raise SystemExit("Synthetic worker loss after durable authorization")
            return replace(super().generate(request), cost_usd=Decimal("0.01"))

    registry = {provider: LostSynthesis(provider) for provider in ("openai", "anthropic", "google")}
    with TestClient(postgres_app) as client:
        meeting = create(client)
        with factory.begin() as session:
            for policy in lock_policies(session, "owner_local"):
                policy.spending_locked, policy.limit_usd = False, "10"
                policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}
        quote = client.post(f"/api/meetings/{meeting['id']}/preflight", json=command(expected_draft_revision=1, mode="live"))
        assert quote.status_code == 200 and not quote.json()["blockers"], quote.text
        accepted = start(client, meeting, quote.json())
        assert accepted.status_code == 202, accepted.text
        run_id = accepted.json()["id"]
        crashed = False
        for _ in range(20):
            with factory.begin() as session:
                advance_run(session, lock_work_run(session, run_id))
            with factory() as session:
                pending = list(session.scalars(select(Step.id).where(Step.run_id == run_id, Step.status == "pending")))
            for step_id in pending:
                try:
                    execute_step(step_id, session_factory=factory, adapter_registry=registry)
                except SystemExit:
                    crashed = True
                    break
            if crashed:
                break
        assert crashed
        now[0] += timedelta(seconds=151)
        reconcile_once(session_factory=factory)
        with factory() as session:
            assert session.get(Run, run_id).status == "completed_with_limitations"
            assert session.get(BudgetOperation, f"finish_{run_id}").reserved_usd == "0.38"
            original_report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id)).content
        now[0] += timedelta(days=2)
        reconcile_once(session_factory=factory)
        with factory() as session:
            assert session.get(BudgetOperation, f"finish_{run_id}").status == "released"
            operations = list(session.scalars(select(BudgetOperation)))
            # The lost synthesis's unknown 0.02 stays unresolved, in the open liability, but counts only in its own day
            # (budget-admission-1).
            assert operations_exposure(operations, now=now[0], period="daily") == Decimal("0")
            assert open_liability(operations) == Decimal("0.02")
            assert session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id)).content == original_report
        config["expires_at"] = (now[0] + timedelta(hours=1)).isoformat()
        path.write_text(json.dumps(config))
        fresh_meeting = create(client)
        quote = client.post(f"/api/meetings/{fresh_meeting['id']}/preflight", json=command(expected_draft_revision=1, mode="live"))
        assert quote.status_code == 200 and not quote.json()["blockers"], quote.text
        fresh = start(client, fresh_meeting, quote.json())
        assert fresh.status_code == 202, fresh.text
        with factory.begin() as session:
            advance_run(session, lock_work_run(session, fresh.json()["id"]))
        with factory() as session:
            assert session.get(Run, fresh.json()["id"]).status == "running"
            operations = list(session.scalars(select(BudgetOperation)))
            assert operations_exposure(operations, now=now[0], period="daily") == Decimal("0.40")
            assert open_liability(operations) == Decimal("0.42")


def test_one_runs_saved_dispatch_state_never_stops_dispatch_or_republication(postgres_app):
    """complexity-metrics-1 (persistence-schema-1) on PostgreSQL: valid JSON of an unexpected shape in one run's saved
    dispatch controls stopped dispatch_once and the reconciler's republication for every meeting, on every pass."""
    # The module, not its names: before the fix this fails where the defect does, in the first dispatch_once below.
    from round_robin.dispatcher import service

    factory = postgres_app.state.session_factory
    poisoned = seed(factory, suffix="poisoned")
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, poisoned))
    other = seed(factory, suffix="other")
    with factory.begin() as session:
        run = session.get(Run, poisoned)
        run.configuration = {**run.configuration, "step_dispatch": []}
        session.execute(update(Outbox).where(Outbox.run_id == poisoned, Outbox.kind == "advance").values(status="done"))
        item = session.scalar(select(Outbox.id).where(Outbox.run_id == poisoned, Outbox.kind == "execute"))
    sent, before = [], utcnow()
    assert service.dispatch_once(session_factory=factory, sender=lambda kind, argument: sent.append((kind, argument))) == 1
    assert service.dispatch_once(session_factory=factory, sender=lambda kind, argument: sent.append((kind, argument))) == 0
    assert sent == [("advance", other)]
    with factory() as session:
        status, due = session.execute(select(Outbox.status, Outbox.due_at).where(Outbox.id == item)).one()
        assert status == "pending" and due >= before + service.RETRY_AFTER_ERROR
    # Every delivery is lost: the reconciler still republishes the other meeting's work and leaves this item waiting.
    with factory.begin() as session:
        session.execute(update(Outbox).values(status="published", published_at=utcnow() - timedelta(seconds=60)))
    before = utcnow()
    reconcile_once(session_factory=factory)
    with factory() as session:
        assert session.scalar(select(Outbox.status).where(Outbox.run_id == other)) == "pending"
        status, due = session.execute(select(Outbox.status, Outbox.due_at).where(Outbox.id == item)).one()
        assert status == "pending" and due >= before + service.RETRY_AFTER_ERROR
        assert session.get(Run, poisoned).status == "running"
    # Once the poisoned run has finished, its item is retired unsent.
    with factory.begin() as session:
        session.execute(update(Run).where(Run.id == poisoned).values(status="failed"))
        session.execute(update(Outbox).where(Outbox.id == item).values(due_at=utcnow() - timedelta(seconds=1)))
    service.dispatch_once(session_factory=factory, sender=lambda kind, argument: sent.append((kind, argument)))
    with factory() as session:
        assert session.scalar(select(Outbox.status).where(Outbox.id == item)) == "done"
    # Only the other meeting's advance was ever sent, again after its republication; the poisoned work never was.
    assert sent == [("advance", other), ("advance", other)]


@pytest.mark.parametrize("shape", ["list", "string"])
def test_a_running_run_whose_configuration_is_not_a_mapping_stops_and_another_owners_meeting_completes(postgres_app, monkeypatch, shape):
    """complexity-metrics-1 (round-2 review) on PostgreSQL, whose JSON column stores any valid JSON. The quarantine
    merged its flag into the run's saved configuration and raised TypeError on a list or a string, so the run stayed
    running with the one admission slot and every other owner's meeting expired in the queue."""
    from backend.tests.test_run_isolation import CONFIGURATION_SHAPES, drive, other_owners_meeting, save_configuration
    from round_robin.database.models import Event
    from round_robin.fixtures import sample_brief
    from round_robin.orchestration.controller import PUBLICATION_BLOCKED, UNEXPECTED_CONFIGURATION
    from round_robin.schemas.briefs import DraftBrief

    factory = postgres_app.state.session_factory
    poisoned = seed(factory, suffix="poisoned", brief=DraftBrief.model_validate({**sample_brief().model_dump(mode="json"), "deadline": "2099-12-15"}))
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, poisoned))
    other, value = other_owners_meeting(factory, "other"), CONFIGURATION_SHAPES[shape]
    with factory.begin() as session:
        save_configuration(session, poisoned, value)
    with factory() as session:
        assert session.get(Run, poisoned).configuration == value  # the database kept the unexpected shape as it is
    drive(factory, monkeypatch, poisoned, other)
    with factory() as session:
        run = session.get(Run, poisoned)
        assert (run.status, run.stop_reason, run.report_version) == ("failed", PUBLICATION_BLOCKED, 0)
        assert run.configuration == {UNEXPECTED_CONFIGURATION: value, PUBLICATION_BLOCKED: True}
        events = list(session.scalars(select(Event.payload).where(Event.run_id == poisoned, Event.event_type == "run.report_publication_blocked")))
        assert [(payload["where"], payload["error_type"]) for payload in events] == [("dispatcher reconciler", "AttributeError")]
        completed = session.get(Run, other)
        assert (completed.owner_id, completed.status, completed.report_version) == ("owner_other", "completed", 1)


@pytest.mark.parametrize("scope", ["unscoped", "option_scoped", "cited"])
def test_the_evidence_fallback_report_reads_back_on_postgres(postgres_app, monkeypatch, scope):
    """claims-discussion-6 on PostgreSQL, whose JSON column stores valid JSON of the wrong shape as readily as a good
    passage. An uncited passage becomes unreadable while the paid audit is in flight and the discussion ledger holds a
    structured objection. The run fails with the limited report, and its owner can open it with the evidence withheld;
    the earlier revision of this fix published it as completed_with_limitations, which the reader rejects (503)."""
    from backend.tests.register import register_support as live
    from round_robin.api.auth import require_owner
    from round_robin.reports.read_adapters import read_runtime_report
    from round_robin.schemas.contributions import DiscussionObjection

    factory = postgres_app.state.session_factory
    sentinel, state = "PRIVATE_SENTINEL_PG", {"audited": False}

    def script(provider, request, n):
        cited = {"reference_ids": [request.evidence[0]["id"]]} if request.stage in {"proposal", "synthesis"} else None
        if request.stage == "proposal" and provider == "google":
            objection = DiscussionObjection(alias="new_objection_1", concern="Confirm the delivery terms before choosing.", severity="minor",
                                            option_id=request.brief["options"][1]["id"] if scope == "option_scoped" else None,
                                            reference_ids=[request.evidence[0]["id"]] if scope == "cited" else [])
            return {**cited, "objections": [objection.model_dump(mode="json")]}
        if request.stage == "audit" and not state["audited"]:
            state["audited"] = True
            target = next(item["id"] for item in reversed(request.evidence) if item["id"] != request.evidence[0]["id"])
            with factory.begin() as session:
                session.execute(text("UPDATE evidence SET content=CAST(:raw AS JSON) WHERE id=:id"), {"raw": json.dumps({sentinel: 1}), "id": target})
        return cited

    live.allow_live_configuration(monkeypatch)
    run_id = live.seed(factory, config=live.live_configuration())
    live.fund(factory)
    registry = {provider: live.ScriptedAdviser(provider, script, cost=Decimal("0.07")) for provider in live.PROVIDERS}
    for _ in range(40):
        with factory() as session:
            run = session.get(Run, run_id)
            pending = list(session.scalars(select(Step.id).where(Step.run_id == run_id, Step.status == "pending")))
        if run.status not in {"queued", "running"}:
            break
        with factory.begin() as session:
            advance_run(session, lock_work_run(session, run_id))
        for step_id in pending:
            live.elapse_retry_wait(factory, step_id)
            execute_step(step_id, session_factory=factory, adapter_registry=registry)
    assert state["audited"]
    with factory() as session:
        run = session.get(Run, run_id)
        assert len(run.configuration.get("discussion_issues", [])) == 1
        row = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id))
        read_back = read_runtime_report(session, row)
    postgres_app.dependency_overrides[require_owner] = lambda: live.OWNER
    with TestClient(postgres_app) as client:
        report = client.get(f"/api/runs/{run_id}/report")
        snapshot = client.get(f"/api/runs/{run_id}/snapshot")
    assert (run.status, run.stop_reason, run.report_version) == ("failed", "evidence_integrity_failed", 1)
    assert read_back["id"] == row.id and read_back["execution_status"] == "failed" and read_back["issues"] == []
    assert report.status_code == 200 and report.json()["id"] == row.id
    assert snapshot.status_code == 200 and snapshot.json()["report"]["id"] == row.id and snapshot.json()["evidence"] is None
    assert sentinel not in report.text + snapshot.text


def test_a_pause_that_lands_mid_call_keeps_the_paid_result_and_frees_the_admission_slot_on_postgres(postgres_app, monkeypatch, tmp_path):
    """concurrency-durability-1 on PostgreSQL. While run A's paid proposal is in flight, storage fails and the durability
    marker cannot be written, so only the database pause is recorded. The receipt keeps the paid result and settles its
    step. While storage stays broken, A ends at its deadline; once the operator clears the gate and unlocks spending,
    another owner's queued meeting is admitted and completes. Before the fix the step stayed authorized with its result
    discarded, and after its lease the reconciler raised on every pass, so A stayed running and held the slot."""
    from pathlib import Path

    from backend.tests.register import register_support as live
    from round_robin.database.models import Attempt
    from round_robin.dispatcher import service
    from round_robin.operations.durability import control_path, mark_failure, storage_check

    factory = postgres_app.state.session_factory
    artifacts = Path(factory.kw["info"]["artifact_directory"])
    artifacts.mkdir(parents=True, exist_ok=True)
    control = control_path(artifacts, factory.kw["info"]["durability_control_directory"])
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("a regular file, so the marker directory beneath it cannot be created")
    fenced = {}

    def script(provider, request, n):
        if request.run_id == run_a and request.stage == "proposal" and not fenced:
            fenced["step"] = request.step_id
            mark_failure(factory, "artifact_storage_failed", artifact_directory=artifacts, control_directory=blocked / "control")
        return {"reference_ids": [request.evidence[0]["id"]]} if request.stage in {"proposal", "synthesis"} else None

    raised, reconcile_run = [], service._reconcile_run

    def traced(session, run):
        try:
            return reconcile_run(session, run)
        except Exception as error:
            raised.append(f"{run.id}: {type(error).__name__}({error})")
            raise

    monkeypatch.setattr(service, "_reconcile_run", traced)
    live.allow_live_configuration(monkeypatch)
    run_a = live.seed(factory, suffix="a", config=live.live_configuration())
    run_b = live.seed(factory, suffix="b", owner="owner_other", config=live.live_configuration())
    for owner in (live.OWNER, "owner_other"):
        live.fund(factory, owner)
    registry = {provider: live.ScriptedAdviser(provider, script, cost=Decimal("0.07")) for provider in live.PROVIDERS}
    live.dispatcher_pass(factory, registry, passes=3)
    assert fenced, "the pause must land while one of run A's paid proposals is in flight"
    with factory() as session:
        step = session.get(Step, fenced["step"])
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step.id))
        assert (step.status, step.lease_owner, step.lease_expires_at) == ("succeeded", None, None)
        assert attempt.response_json == step.result_json and session.get(BudgetOperation, attempt.id).status == "settled"
    live.lapse(factory, run_a)
    live.dispatcher_pass(factory, registry, passes=3)
    with factory() as session:
        run = session.get(Run, run_a)
        assert run.status in {"completed_with_limitations", "failed"} and run.stop_reason == "active_deadline_exceeded"
        assert session.get(Run, run_b).status == "queued"
    storage_check(factory, artifacts, clear=True, control_directory=control)
    live.fund(factory)
    live.dispatcher_pass(factory, registry, passes=12)
    sent = sum(request.step_id == fenced["step"] for adviser in registry.values() for request in adviser.requests)
    with factory() as session:
        other = session.get(Run, run_b)
        assert (other.status, other.stop_reason) == ("completed", "protocol_complete")
    assert not raised and sent == 1


@pytest.mark.parametrize("status", ["authorized", "unknown"])
def test_a_purge_tombstone_never_touches_text_admission_and_frees_image_capacity_at_its_bound_on_postgres(postgres_app, monkeypatch, status):
    """budget-admission-2 on PostgreSQL, where saved times come back with their time zone. A deleted design's image call,
    in flight at deletion or left unknown by a lost worker, stays behind as a tombstone without its kind or lease. Before
    fix #5 it made text capacity infinite, so another owner's meeting skipped every proposal and failed. Now text
    admission never reads it, and the image worker counts it only until one lease after the call's authorization, as
    recorded by its ledger row, which keeps its money."""
    from datetime import timezone
    from pathlib import Path
    from types import SimpleNamespace

    from backend.tests.test_image_provider import synthetic_image_configuration
    from backend.tests.test_image_worker import seed_image
    from backend.tests.test_orchestration import drain
    from round_robin.database.visual_models import DesignOperation
    from round_robin.orchestration import admission
    from round_robin.visual.service import purge_designs
    from round_robin.worker import image_tasks

    factory = postgres_app.state.session_factory
    seed_image(factory, synthetic_image_configuration())
    authorized = utcnow() - timedelta(seconds=60)
    with factory.begin() as session:
        operation = session.get(DesignOperation, "image_operation_one")
        operation.payload = {**operation.payload, "status": status, "authorized_at": authorized.isoformat(),
                             "lease_expires_at": (authorized + timedelta(seconds=image_tasks.IMAGE_LEASE_SECONDS)).isoformat() if status == "authorized" else None}
        session.add(BudgetOperation(id="image_operation_one", run_id="design_image", owner_id="owner_image", kind="visual_generation",
                                    status="reserved" if status == "authorized" else "unknown", reserved_usd="0.40", authorized_at=authorized,
                                    metadata_json={"model_call": True}))
    with factory.begin() as session:
        purge_designs(session, "meeting_image", Path(factory.kw["info"]["artifact_directory"]).resolve())
    with factory() as session:
        assert "kind" not in session.get(DesignOperation, "image_operation_one").payload
        assert admission.capacity_delay_seconds(session) == 0
        assert all(admission.provider_capacity_available(session, provider, mandatory=mandatory)
                   for provider in ("openai", "anthropic", "google") for mandatory in (False, True))
        bound = session.get(BudgetOperation, "image_operation_one").authorized_at.astimezone(timezone.utc) + timedelta(seconds=image_tasks.IMAGE_LEASE_SECONDS)
        generation = SimpleNamespace(id="later_generation", provider="openai", payload={"kind": "generation"})
        allowed = []
        for moment in (bound - timedelta(seconds=1), bound + timedelta(seconds=1)):
            with monkeypatch.context() as patch:
                patch.setattr(image_tasks, "utcnow", lambda moment=moment: moment)
                allowed.append(image_tasks._capacity(session, SimpleNamespace(), generation))
        assert allowed == [False, True]
        ledger = session.get(BudgetOperation, "image_operation_one")
        assert (ledger.status, ledger.reserved_usd) == ("reserved" if status == "authorized" else "unknown", "0.40")
    run_id = seed(factory, suffix="after_tombstone")
    drain(factory)
    with factory() as session:
        run = session.get(Run, run_id)
        proposals = [step.status for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal"))]
        assert (run.status, run.stop_reason, proposals) == ("completed", "protocol_complete", ["succeeded"] * 3)


def test_the_durability_gate_pauses_two_live_meetings_until_the_operator_recovers_on_postgres(postgres_app, monkeypatch):
    """docs-eng-failure-ops-2 on PostgreSQL, whose policy rows are locked FOR UPDATE. While meeting A's paid proposal is in
    flight and another owner's meeting B waits, an export hits ENOSPC on its artifact write: the gate engages with its
    marker, both meetings pause instead of failing, and the in-flight result is kept. The operator runs storage-check
    --clear and, a few dispatcher passes later, spend-lock --unlock (the real CLI); the meetings stay paused in between,
    then complete with the in-flight step sent once. Before fix #6 both meetings ended failed (durability_compromised)."""
    import errno
    from pathlib import Path

    from backend.tests import test_durability_pause as gate
    from backend.tests.register import register_support as live
    from round_robin.api.auth import require_owner
    from round_robin.operations.durability import control_path, marker_pending

    factory = postgres_app.state.session_factory
    artifacts = Path(factory.kw["info"]["artifact_directory"])
    control = control_path(artifacts, factory.kw["info"]["durability_control_directory"])
    done = live.run_simulated(factory, suffix="done").run_id
    postgres_app.dependency_overrides[require_owner] = lambda: live.OWNER
    observed = {}
    with TestClient(postgres_app) as client:
        def during():
            observed["export"] = gate.export_failing(client, done, where="write", code=errno.ENOSPC)
            observed["marker"] = marker_pending(artifacts, control_directory=control)

        meetings = gate.Meetings(factory, monkeypatch, during)
        live.dispatcher_pass(factory, meetings.registry, passes=3)
        assert meetings.fenced, "the export must fail while one of meeting A's paid proposals is in flight"
        paused = gate.attempts(factory, meetings.a)
        gate.drive(factory, meetings.registry, rounds=2)
        assert (gate.state(factory, meetings.a), gate.state(factory, meetings.b)) == (("running", None), ("queued", None))
        assert gate.attempts(factory, meetings.a) == paused and gate.kept(factory, meetings.fenced["step"])
        assert gate.operator(monkeypatch, factory, "storage-check", "--clear")[0] == 0
        gate.drive(factory, meetings.registry, rounds=2)
        assert (gate.state(factory, meetings.a), gate.state(factory, meetings.b)) == (("running", None), ("queued", None))
        assert gate.attempts(factory, meetings.a) == paused
        assert gate.operator(monkeypatch, factory, "spend-lock", "--unlock", "--owner", live.OWNER)[0] == 0
        gate.drive(factory, meetings.registry)
    assert (observed["export"]["status"], observed["export"]["error"], observed["marker"]) == ("failed", "export_storage_failed", True)
    assert gate.state(factory, meetings.a) == gate.state(factory, meetings.b) == ("completed", "protocol_complete")
    assert gate.sent(meetings.registry, step_id=meetings.fenced["step"]) == 1
    assert gate.sent(meetings.registry, run_id=meetings.a) == gate.sent(meetings.registry, run_id=meetings.b) == gate.SOLO_CALLS


def test_a_worker_claim_stalled_on_a_lock_gives_up_within_its_lock_timeout_without_sending_on_postgres(postgres_app):
    """docs-eng-failure-ops-7: the worker's claim and receipt bound each lock wait (SET LOCAL lock_timeout), so a lock held
    elsewhere makes the claim give up without authorizing or sending, instead of using up the task's time; the step then
    runs normally once the lock is free."""
    import time
    from round_robin.database.models import Attempt
    from round_robin.database.session import bound_lock_waits
    from round_robin.worker.app import WORKER_LOCK_TIMEOUT_SECONDS
    factory = postgres_app.state.session_factory
    with factory() as session, session.begin():
        bound_lock_waits(session, WORKER_LOCK_TIMEOUT_SECONDS)
        assert session.execute(text("SHOW lock_timeout")).scalar() == f"{WORKER_LOCK_TIMEOUT_SECONDS}s"
    with factory() as session:
        # SET LOCAL ends with its transaction: the API's sessions and the next transaction keep the server default.
        assert session.execute(text("SHOW lock_timeout")).scalar() == "0"
    run_id = seed(factory, suffix="lock_timeout")
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
    with factory() as session:
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))
    adviser = SimulatedProvider("openai")
    registry = {"openai": adviser, "anthropic": SimulatedProvider("anthropic"), "google": SimulatedProvider("google")}
    holder = factory()
    holder.begin()
    holder.execute(select(Step).where(Step.id == step_id).with_for_update())
    try:
        started = time.monotonic()
        outcome = execute_step(step_id, session_factory=factory, adapter_registry=registry)
        waited = time.monotonic() - started
    finally:
        holder.rollback()
        holder.close()
    assert outcome == {"status": "authorization_unconfirmed"} and WORKER_LOCK_TIMEOUT_SECONDS - 1 <= waited < WORKER_LOCK_TIMEOUT_SECONDS + 10
    with factory() as session:
        step = session.get(Step, step_id)
        assert (step.status, step.calls, step.infrastructure_claims) == ("pending", 0, 0)
        assert session.scalar(select(func.count()).select_from(Attempt).where(Attempt.run_id == run_id)) == 0
    assert adviser.calls == 0
    assert execute_step(step_id, session_factory=factory, adapter_registry=registry)["status"] == "persisted" and adviser.calls == 1


@pytest.mark.parametrize("path", ["dispatcher_pass", "sibling_receipt"])
def test_a_runs_own_proposals_in_flight_never_cut_it_off_on_postgres(postgres_app, path):
    """orchestration-control-2 on PostgreSQL (docs/adr/0009). Three proposals are sent through the real worker, each in
    its own thread and connection, and held in flight at 245 s of active time, their leases renewed by the heartbeat's
    beat. Before the fix their own leases moved the cutoff to about 365 s left, and a dispatcher pass, or the receipt of
    the first proposal to return, skipped the others and failed the meeting. Now they never count as the run's own
    capacity delay, nothing is skipped, and the meeting completes with all three proposals."""
    from backend.tests.register.register_support import drain
    from backend.tests.test_proposal_cutoff import PROVIDERS, assert_within_lease, beat, flight, freeze_remaining, outcome, proposals, to_proposals
    from round_robin.orchestration.admission import capacity_delay_seconds

    factory = postgres_app.state.session_factory
    run_id = to_proposals(factory, suffix="own_calls")
    with flight(factory, run_id) as held:
        held.send(*PROVIDERS)
        freeze_remaining(factory, run_id, 355.0)
        renewed = beat(factory, run_id)
        with factory() as session:
            assert_within_lease(capacity_delay_seconds(session), 150, renewed)
            assert capacity_delay_seconds(session, run_id) == 0
        if path == "dispatcher_pass":
            reconcile_once(session_factory=factory)
            assert proposals(factory, run_id) == {provider: ("authorized", None) for provider in PROVIDERS}
        else:
            held.release("openai")
            assert proposals(factory, run_id) == {"openai": ("succeeded", None), "anthropic": ("authorized", None), "google": ("authorized", None)}
        held.release(*PROVIDERS)
    drain(factory, held.registry)
    assert outcome(factory, run_id) == ("completed", "protocol_complete", [])
    assert proposals(factory, run_id) == {provider: ("succeeded", None) for provider in PROVIDERS}


def test_the_open_liability_cap_refuses_a_new_meeting_until_a_statement_books_the_closed_day_on_postgres(postgres_app, monkeypatch, tmp_path):
    """budget-admission-1 on PostgreSQL, whose saved times carry their time zone: an unknown call of two days ago counts in
    its own day, not in today's window, but fills the open liability, so a new meeting is refused at admission before it
    spends anything; the vendor's statement for the closed day then releases it, and the next meeting starts
    (docs/adr/0011)."""
    from round_robin.operations.recovery import book_statement
    from round_robin.api.preflight import run_configuration
    from round_robin.configuration import Settings
    monkeypatch.setattr("round_robin.orchestration.configuration.verify_frozen_configuration", lambda run, **kwargs: None)
    factory = postgres_app.state.session_factory
    config = run_configuration(Settings(), "simulated")
    config.update(mode="live", funded=True)
    earlier = utcnow() - timedelta(days=2)
    with factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked, policy.limit_usd = False, "10"
            policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}
        session.add(BudgetOperation(id="pg_earlier_unknown", run_id=None, owner_id="owner_test", kind="model", status="unknown", reserved_usd="4.80",
                                    authorized_at=earlier, metadata_json={"model_call": True, "provider": "google"}))
    refused = seed(factory, suffix="pg_refused", config=config)
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, refused))
    with factory() as session:
        run = session.get(Run, refused)
        assert (run.status, run.stop_reason) == ("failed", "open_liability_cap_reached")
        operations = list(session.scalars(select(BudgetOperation)))
        assert operations_exposure(operations, period="daily") == 0 and open_liability(operations) == Decimal("4.80")
    statement = tmp_path / "statement.json"
    day = earlier.date().isoformat()
    statement.write_text(json.dumps({"provider": "google", "period": day, "final": True, "statement_id": "synthetic-pg-statement", "total_usd": "0",
                                     "usage_evidence": {"source": "synthetic vendor statement"}}))
    assert book_statement(factory, provider="google", period=day, statement=statement)["operation_ids"] == ["pg_earlier_unknown"]
    accepted = seed(factory, suffix="pg_accepted", config=config)
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, accepted))
    with factory() as session:
        assert session.get(Run, accepted).status == "running"
        operations = list(session.scalars(select(BudgetOperation)))
        assert open_liability(operations) == Decimal("0.40")
        booked = [operation for operation in operations if operation.id == "pg_earlier_unknown"]
        assert [(operation.status, operation.settled_usd) for operation in booked] == [("settled", "4.80")]
        # Settled at the amount it counted, it stays in its own day's window and leaves today's.
        assert operations_exposure(booked, now=earlier, period="daily") == Decimal("4.80") and operations_exposure(booked, period="daily") == 0
