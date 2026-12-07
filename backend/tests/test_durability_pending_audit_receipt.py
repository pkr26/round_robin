"""Funded audit receipts settle against their original active allowance."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
import importlib
import json
import os
from pathlib import Path
import threading

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import event, select

from backend.tests.test_api import command, create, start
from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_providers import response_for
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Event, PolicyBucket, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.dispatcher import service
from round_robin.operations import durability
from round_robin.ops import set_policy_flag
from round_robin.orchestration import budget, configuration, controller
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.http import HTTPProvider
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker import tasks


@pytest.fixture
def rig(tmp_path, monkeypatch):
    settings = replace(Settings(), artifact_directory=tmp_path / "files",
                       durability_control_directory=tmp_path / "control")
    settings.artifact_directory.mkdir()
    path = tmp_path / "synthetic-text-config.json"
    path.write_text(json.dumps(synthetic_configuration()))
    settings = replace(settings, provider_config_file=path, paid_access_enabled=True, execution_mode="live")
    monkeypatch.setattr(configuration, "settings", settings)
    app = create_app(f"sqlite:///{tmp_path / 'audit.sqlite'}", settings=settings, initialize=True)
    with app.state.engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode=WAL").scalar_one() == "wal"
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield app, client
    finally:
        app.state.engine.dispose()

def start_review(rig, owner, *, live=False):
    app, client = rig
    app.state.identity_provider = lambda _: owner
    meeting = create(client)
    quote = client.post(f"/api/meetings/{meeting['id']}/preflight", json=command(
        expected_draft_revision=meeting["draft_revision"], mode="live" if live else "simulated"))
    assert quote.status_code == 200 and quote.json()["blockers"] == [], quote.text
    response = start(client, meeting, quote.json())
    assert response.status_code == 202, response.text
    return meeting, response.json()["id"]

def factory_of(rig):
    return rig[0].state.session_factory

def status(rig, *runs):
    with factory_of(rig)() as session:
        return [(session.get(Run, run_id).status, session.get(Run, run_id).stop_reason) for run_id in runs]

def active_pair(rig, *, live=False):
    factory = factory_of(rig)
    running_owner, queued_owner = "owner_quartz", "owner_birch"
    if live:
        with factory.begin() as session:
            for policy in lock_policies(session, running_owner):
                policy.spending_locked, policy.limit_usd = False, "50"
                policy.metadata_json = {"daily_usd": "8", "monthly_usd": "40"}
    _, running = start_review(rig, running_owner, live=live)
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, running))
        step = session.scalars(select(Step).where(Step.run_id == running)).one()
        step_id = step.id
    _, queued = start_review(rig, queued_owner)
    assert status(rig, running, queued) == [("running", None), ("queued", None)]
    return running, queued, step_id

def gate_info(rig):
    app, client = rig
    settings = app.state.settings
    pending = durability.marker_pending(settings.artifact_directory,
                                        control_directory=settings.durability_control_directory)
    with factory_of(rig)() as session:
        policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        flags = dict(policy.metadata_json) if policy else {}
        return client.get("/ready").status_code, pending, flags, policy.spending_locked if policy else None

def report_gate(rig):
    app = rig[0]
    return durability.mark_failure(factory_of(rig), "artifact_storage_failed",
                                  artifact_directory=app.state.settings.artifact_directory,
                                  control_directory=app.state.settings.durability_control_directory)


def offline_adapter(provider, configuration, during_wire=None, *, outputs=None):
    packets, sends = [], []

    def respond(wire):
        sends.append(wire.url.path)
        if during_wire:
            during_wire(packets[-1])
        output = SimulatedProvider(provider).generate(packets[-1]).output.model_dump(mode="json")
        if outputs is not None:
            outputs.append(output)
        body = response_for(provider, output)
        if provider == "google":
            body["usageMetadata"] = {"promptTokenCount": 79, "totalTokenCount": 102}
        else:
            body["usage"] = {"input_tokens": 79, "output_tokens": 23}
        return httpx.Response(200, headers={"x-request-id": "counterfactual-audit-925"}, json=body)

    class SyntheticWire(HTTPProvider):
        def generate(self, request):
            packets.append(request)
            return super().generate(request)

    return SyntheticWire(provider, configuration, api_key="isolated-sentinel",
                         transport=httpx.MockTransport(respond)), sends

def finish_prior_roles(rig, running):
    factory = factory_of(rig)
    with factory() as session:
        configuration = session.get(Run, running).configuration
    registry = {provider: offline_adapter(provider, configuration)[0] for provider in ("openai", "anthropic", "google")}
    for _ in range(10):
        with factory() as session:
            pending = list(session.scalars(select(Step).where(Step.run_id == running, Step.status == "pending")))
        assert pending, status(rig, running)
        for step in pending:
            if step.stage == "audit":
                return step.id, step.provider, configuration
            admission = tasks.execute_step(step.id, session_factory=factory, adapter_registry=registry)
            assert admission["status"] == "persisted", (step.stage, step.provider, admission)
    pytest.fail("The preexisting paid review never reached the independent audit")


def _receipt(factory, running, step_id):
    with factory() as session:
        run, step = session.get(Run, running), session.get(Step, step_id)
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == step_id)).one()
        ledger = session.get(BudgetOperation, attempt.id)
        return {
            "attempt": attempt.id, "attempt_status": attempt.status, "run": attempt.run_id,
            "owner": run.owner_id, "ledger_owner": ledger.owner_id, "ledger_run": ledger.run_id,
            "attempt_lease": attempt.lease_owner, "step_lease": step.lease_owner,
            "lease_expires_at": budget.aware(step.lease_expires_at) if step.lease_expires_at else None,
            "step_status": step.status, "step_calls": step.calls, "error": step.error_code,
            "ledger_status": ledger.status, "cost": ledger.settled_usd,
            "request_id": attempt.provider_request_id, "certainty": attempt.usage_certainty,
            "output": step.result_json, "response": attempt.response_json,
        }


@pytest.mark.parametrize("publication", ["published", "pending"])
def test_valid_paid_audit_at_active_cutoff_during_marker_publication(rig, monkeypatch, publication):
    config_file = rig[0].state.settings.provider_config_file
    funding = json.loads(config_file.read_text())
    for capability in funding["capabilities"].values():
        capability["context_window_tokens"] = 131072
    config_file.write_text(json.dumps(funding))
    running, queued, _ = active_pair(rig, live=True)
    factory = factory_of(rig)
    step_id, provider, conf = finish_prior_roles(rig, running)
    base = utcnow()
    clock = [base]
    for module in (budget, controller, durability, service):
        monkeypatch.setattr(module, "utcnow", lambda: clock[0])
    received_on_wire = threading.Event()

    def receipt_clock():
        if received_on_wire.is_set():
            clock[0] = base + timedelta(seconds=75)
        return clock[0]

    monkeypatch.setattr(tasks, "utcnow", receipt_clock)
    monkeypatch.setattr(importlib.import_module("round_robin.orchestration.pauses"), "utcnow", lambda: clock[0])
    # Move authorization and all outage/receipt offsets 30 seconds earlier
    # in active usage: the first audit has a useful 68-second wire window.
    with factory.begin() as session:
        run = session.get(Run, running)
        run.active_started_at, run.active_seconds = base, int(conf["limits"]["active_seconds"]) - 93
        assert run.active_seconds == 507

    control = rig[0].state.settings.durability_control_directory
    original_replace, original_snapshot = os.replace, durability.marker_snapshot
    marker_publication, release = threading.Event(), threading.Event()
    receipt_phase = threading.Event()
    coordinates, outputs = {}, []
    parked, unparked, pending_reads, phases = [], [], [], []
    worker_thread = receipt_tx = None

    def hold_before_marker_visibility(source, target, *args, **kwargs):
        if Path(target).parent == control and Path(target).name.startswith("failure_"):
            parked.append(Path(source).is_file())
            marker_publication.set()
            unparked.append(release.wait(8))
        return original_replace(source, target, *args, **kwargs)

    def observing_receipt():
        return (threading.get_ident() == worker_thread and received_on_wire.is_set()
                and not release.is_set())

    def observe_snapshot(directory):
        snapshot = original_snapshot(directory)
        blocked, markers, contended = snapshot
        if directory == control and observing_receipt() and blocked and contended and not markers:
            pending_reads.append(receipt_tx is not None)
            if pending_reads.count(False) == 2 and not receipt_phase.is_set():
                phases.append("repeated_pending_read")
                receipt_phase.set()
        return snapshot

    def transaction_began(session, transaction, connection):
        nonlocal receipt_tx
        if transaction.parent is None and observing_receipt():
            receipt_tx = transaction

    def transaction_ended(session, transaction):
        nonlocal receipt_tx
        if transaction is receipt_tx:
            receipt_tx = None
            if observing_receipt() and any(pending_reads) and not receipt_phase.is_set():
                phases.append("receipt_transaction_closed")
                receipt_phase.set()

    monkeypatch.setattr(os, "replace", hold_before_marker_visibility)
    monkeypatch.setattr(durability, "marker_snapshot", observe_snapshot)
    event.listen(factory, "after_begin", transaction_began)
    event.listen(factory, "after_transaction_end", transaction_ended)
    try:
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="pending-paid-audit") as pool:
            writers = []

            def return_paid_output(packet):
                coordinates["authorization"] = _receipt(factory, running, step_id)
                with factory() as session:
                    hold = session.get(BudgetOperation, f"finish_{running}")
                    coordinates["finish_roles"] = list(hold.metadata_json["roles_remaining"])
                clock[0] = base + timedelta(seconds=39)
                writers.append(pool.submit(report_gate, rig))
                coordinates["writer_entered"] = marker_publication.wait(5)
                coordinates["markers"] = list(control.glob("failure_*.json"))
                ready = gate_info(rig)
                coordinates["while_unpublished"] = (ready[0], ready[1], ready[2].get("durability_compromised"))
                with factory() as session:
                    run = session.get(Run, running)
                    coordinates["uncapped_remaining"] = budget.remaining_active(run, now=base + timedelta(seconds=75))
                if publication == "published":
                    release.set()
                    coordinates["writer_recorded_before_response"] = writers[0].result(timeout=5)
                clock[0] = base + timedelta(seconds=58)
                coordinates["request_timeout"] = packet.timeout_seconds
                received_on_wire.set()

            adapter, sends = offline_adapter(provider, conf, return_paid_output, outputs=outputs)

            def deliver():
                nonlocal worker_thread
                worker_thread = threading.get_ident()
                return tasks.execute_step(step_id, session_factory=factory, adapter_registry={provider: adapter})

            worker = pool.submit(deliver)
            before_release = None
            try:
                if publication == "pending":
                    if received_on_wire.wait(5) and receipt_phase.wait(5):
                        before_release = _receipt(factory, running, step_id)
                    release.set()
                result = worker.result(timeout=10)
            finally:
                release.set()
            recorded = [writer.result(timeout=5) for writer in writers]
    finally:
        event.remove(factory, "after_begin", transaction_began)
        event.remove(factory, "after_transaction_end", transaction_ended)

    assert coordinates.get("writer_entered") and received_on_wire.is_set(), coordinates
    assert parked == unparked == recorded == [True], (parked, unparked, recorded)
    assert coordinates["markers"] == [] and coordinates["while_unpublished"] == (503, True, None), coordinates
    assert coordinates["finish_roles"] == [] and coordinates["request_timeout"] == 68, coordinates
    assert 58 < coordinates["request_timeout"] and clock[0] == base + timedelta(seconds=75), coordinates
    authorized = coordinates["authorization"]
    assert authorized["attempt_status"] == authorized["step_status"] == "authorized", authorized
    assert authorized["attempt_lease"] == authorized["step_lease"] and authorized["step_lease"], authorized
    assert (authorized["lease_expires_at"] - clock[0]).total_seconds() == 75, authorized
    if publication == "published":
        assert coordinates["writer_recorded_before_response"] is True, coordinates
    else:
        assert receipt_phase.is_set() and pending_reads and before_release is not None, (phases, pending_reads)

    saved = _receipt(factory, running, step_id)
    duplicate = tasks.execute_step(step_id, session_factory=factory, adapter_registry={provider: adapter})
    with factory() as session:
        row = session.get(Run, running)
        policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        contributed = list(session.scalars(select(Event).where(
            Event.run_id == running, Event.event_type == "content.committed",
        )))
        audit_events = [item for item in contributed if item.payload.get("step_id") == step_id]
        active = row.active_seconds
        remaining = budget.remaining_active(row, now=clock[0])
    report = {"worker": result, "duplicate": duplicate, "receipt": saved, "phases": phases,
              "before_release": before_release, "active": active, "remaining": remaining}
    assert (policy.metadata_json["durability_failed_at"], active, remaining) == (
        (base + timedelta(seconds=39)).isoformat(), 546, 54,
    ), report
    assert coordinates["uncapped_remaining"] == 18 < 25 < remaining, report
    assert result["status"] == "persisted" and duplicate == {"status": "settled"}, report
    assert len(sends) == 1 and saved == _receipt(factory, running, step_id), report
    assert saved["attempt"] == authorized["attempt"] and saved["run"] == saved["ledger_run"] == running, report
    assert saved["owner"] == saved["ledger_owner"] == authorized["owner"] == "owner_quartz", report
    assert saved["attempt_lease"] == authorized["attempt_lease"] and saved["step_lease"] is None, report
    assert saved["lease_expires_at"] is None and saved["step_calls"] == 1, report
    assert saved["request_id"] == "counterfactual-audit-925", report
    assert (saved["ledger_status"], saved["cost"], saved["certainty"]) == ("settled", "0.000125", "reported"), report
    assert saved["attempt_status"] == saved["step_status"] == "succeeded" and saved["output"], report
    assert saved["response"]["output"] == saved["output"]["output"] == outputs[0], report
    assert [item.payload["active_seconds"] for item in audit_events] == [546], report
    if before_release is not None:
        assert before_release == authorized, report
    assert status(rig, running, queued) == [("running", None), ("queued", None)], report


@pytest.mark.parametrize(("phase", "seconds_left"), [
    ("receipt", 0), ("receipt", 1), ("receipt", 24), ("receipt", 25), ("receipt", 26),
    ("deployment_funding_locked", -1), ("deployment_funding_locked", 0), ("deployment_funding_locked", 1),
    ("deployment_funding_locked", 24), ("deployment_funding_locked", 25),
    ("deployment_funding_locked", 26), ("owner_funding_locked", 25),
    ("funding_wait_configuration_unreadable", 26),
    ("authorization", 25), ("authorization", 26), ("authorization", 86),
])
def test_paid_audit_receipt_uses_hard_deadline_and_preserves_next_send_reserve(rig, monkeypatch, phase, seconds_left):
    settings = rig[0].state.settings
    path = settings.provider_config_file
    funding = json.loads(path.read_text())
    for capability in funding["capabilities"].values():
        capability["context_window_tokens"] = 131072
    path.write_text(json.dumps(funding))
    running, _, _ = active_pair(rig, live=True)
    factory = factory_of(rig)
    step_id, provider, conf = finish_prior_roles(rig, running)
    base = utcnow()
    current = base

    def clock():
        return current

    from round_robin.orchestration import pauses
    for module in (budget, controller, durability, pauses, service, tasks):
        monkeypatch.setattr(module, "utcnow", clock)
    receipt_phase = phase != "authorization"
    storage_cleared = receipt_phase and phase != "receipt"
    start_remaining = 93 if receipt_phase else seconds_left
    active_limit = conf["limits"]["active_seconds"]
    with factory.begin() as session:
        run = session.get(Run, running)
        run.active_started_at = base
        run.active_seconds = active_limit - start_remaining

    outputs = []
    observed = {}

    def return_paid_output(request):
        nonlocal current
        if receipt_phase:
            current = base + timedelta(seconds=50)
            observed["response_at"] = current
            observed["timeout"] = request.timeout_seconds
            observed["authorization"] = _receipt(factory, running, step_id)

    def open_worker_session():
        nonlocal current
        if receipt_phase and outputs and "anchor" not in observed:
            # The adapter returned before this first receipt transaction.
            # Advance over the delay getting to the locked database write.
            current = base + timedelta(seconds=start_remaining - seconds_left)
            observed["anchor"] = current
            observed["gate_recorded"] = report_gate(rig)
            current += timedelta(seconds=5)
            if storage_cleared:
                if phase == "owner_funding_locked":
                    with factory.begin() as session:
                        _, owner = lock_policies(session, "owner_quartz")
                        owner.spending_locked = True
                observed["clear"] = durability.storage_check(
                    factory, settings.artifact_directory, clear=True,
                    control_directory=settings.durability_control_directory)
                if phase == "owner_funding_locked":
                    set_policy_flag(factory, name="spending_locked", value=False)
                if phase == "funding_wait_configuration_unreadable":
                    def unreadable_operator_file(_path):
                        raise OSError("synthetic operator file read failure after storage clear")
                    monkeypatch.setattr(configuration, "read_operator_configuration", unreadable_operator_file)
        return factory()

    adapter, sends = offline_adapter(provider, conf, return_paid_output, outputs=outputs)
    outcome = tasks.execute_step(step_id, session_factory=open_worker_session, adapter_registry={provider: adapter})
    if phase == "authorization":
        if seconds_left == 25:
            assert outcome == {"status": "policy_blocked", "code": "active_deadline_exceeded"}
            assert sends == []
            with factory() as session:
                assert session.scalars(select(Attempt).where(Attempt.step_id == step_id)).all() == []
        elif seconds_left == 26:
            # A one-second audit window cannot authorize a useful first call.
            assert outcome == {"status": "policy_blocked", "code": "finish_time_reserve"}
            assert sends == []
            with factory() as session:
                assert session.scalars(select(Attempt).where(Attempt.step_id == step_id)).all() == []
                assert session.get(Step, step_id).calls == 0
                assert session.scalar(select(BudgetOperation).where(
                    BudgetOperation.run_id == running, BudgetOperation.kind == "model",
                    BudgetOperation.metadata_json["step_id"].as_string() == step_id)) is None
        else:
            # 86 seconds leaves a useful 61-second audit window after the
            # unchanged 25-second persistence margin.
            assert seconds_left == 86
            assert outcome["status"] == "persisted" and len(sends) == 1
            assert _receipt(factory, running, step_id)["step_status"] == "succeeded"
        return

    authorization = observed["authorization"]
    assert observed["response_at"] < base + timedelta(seconds=observed["timeout"])
    assert observed["response_at"] < observed["anchor"]
    assert observed["gate_recorded"] and authorization["lease_expires_at"] > current
    assert durability.marker_pending(
        settings.artifact_directory, control_directory=settings.durability_control_directory,
    ) == (not storage_cleared)
    if storage_cleared:
        assert observed["clear"]["durability_gate_cleared"] and not observed["clear"]["spending_unlocked"]
    assert authorization["attempt_status"] == authorization["step_status"] == "authorized"
    assert authorization["ledger_status"] == "reserved"
    saved = _receipt(factory, running, step_id)
    assert saved["attempt"] == authorization["attempt"] and saved["step_calls"] == 1
    assert (saved["ledger_status"], saved["cost"], saved["certainty"]) == ("settled", "0.000125", "reported")
    with factory() as session:
        run = session.get(Run, running)
        policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        owner = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "owner:owner_quartz"))
        assert policy.metadata_json["durability_failed_at"] == observed["anchor"].isoformat()
        assert bool(policy.metadata_json["durability_compromised"]) == (not storage_cleared)
        assert (policy.spending_locked, owner.spending_locked) == (
            phase != "owner_funding_locked", phase == "owner_funding_locked")
        assert budget.remaining_active(run, now=current) == seconds_left
        contributions = [item.payload for item in session.scalars(select(Event).where(
            Event.run_id == running, Event.event_type == "content.committed",
        )) if item.payload.get("step_id") == step_id]
    if seconds_left > 0 and phase != "funding_wait_configuration_unreadable":
        assert outcome["status"] == "persisted" and saved["step_status"] == "succeeded"
        assert saved["response"]["output"] == saved["output"]["output"] == outputs[0]
        assert [item["active_seconds"] for item in contributions] == [active_limit - seconds_left]
    else:
        assert outcome == {"status": "late_result_fenced"}
        assert saved["error"] == ("active_deadline_exceeded" if seconds_left <= 0 else "frozen_configuration_unavailable")
        assert saved["output"] is None and saved["response"]["content_discarded"] is True
        assert contributions == []
    assert tasks.execute_step(step_id, session_factory=factory, adapter_registry={provider: adapter}) == {"status": "settled"}
    assert len(sends) == 1 and _receipt(factory, running, step_id) == saved
