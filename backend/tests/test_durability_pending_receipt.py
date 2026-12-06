"""Paid receipts wait for an outstanding durability cutoff."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
import errno
import importlib
from pathlib import Path
import threading

import pytest
from sqlalchemy import event, select

from backend.tests.test_durability_failure_observation import Clock
from backend.tests.test_durability_gate_recovery_behavior import NativeGateMeeting
from round_robin.database.models import Attempt, Event, PolicyBucket, Run, Step
from round_robin.operations import durability
from round_robin.orchestration import configuration
from round_robin.orchestration.budget import active_elapsed, aware, remaining_active


@pytest.mark.parametrize("fault", ["configuration_read", "clock_accounting"])
@pytest.mark.parametrize("publication", ["before_receipt", "after_receipt"])
def test_valid_receipt_survives_marker_publication_order(tmp_path, monkeypatch, fault, publication):
    _exercise_pending_receipt(tmp_path, monkeypatch, fault, publication)


def test_valid_receipt_waits_for_first_sampled_outage(tmp_path, monkeypatch):
    _exercise_pending_receipt(tmp_path, monkeypatch, "clock_accounting", "after_receipt", before_main_lock=True)


def _exercise_pending_receipt(tmp_path, monkeypatch, fault, publication, *, before_main_lock=False):
    clock = Clock()
    for suffix in (
        "api.events", "database.services", "dispatcher.service", "operations.durability",
        "orchestration.admission", "orchestration.budget", "orchestration.circuits",
        "orchestration.controller", "orchestration.pauses", "worker.tasks",
    ):
        monkeypatch.setattr(importlib.import_module("round_robin." + suffix), "utcnow", clock)

    gate = NativeGateMeeting(tmp_path, monkeypatch, live=True)
    try:
        with gate.factory() as session:
            running = session.get(Run, gate.running)
            assert aware(running.active_started_at) == clock.zero
            accrued_before_call = running.configuration["limits"]["active_seconds"] - 40 if before_main_lock else 0

        control = gate.settings.durability_control_directory
        artifacts = gate.settings.artifact_directory
        clock.seconds = 12
        failure_at, receipt_at = 13, 17
        marker_ready, release_marker = threading.Event(), threading.Event()
        wire_returning, receipt_phase = threading.Event(), threading.Event()
        parked, marker_released, writers = [], [], []
        pending_reads, phases, config_reads = [], [], []
        observation = {}
        delivery_thread = None
        transaction_in_progress = None
        real_replace = durability.os.replace
        real_snapshot = durability.marker_snapshot
        real_sync = durability._sync_directory
        expected_lock_state = (False, False) if before_main_lock else (True, True)

        def delay_marker(source, destination):
            path = Path(destination)
            if path.parent == control and path.name.startswith("failure_") and path.suffix == ".json":
                parked.append(Path(source).is_file())
                marker_ready.set()
                marker_released.append(release_marker.wait(10))
            return real_replace(source, destination)

        def delay_control_sync(path):
            real_sync(path)
            if Path(path) == control.parent:
                parked.append(Path(path).is_dir())
                marker_ready.set()
                marker_released.append(release_marker.wait(10))

        def observing_receipt():
            return (threading.get_ident() == delivery_thread and wire_returning.is_set()
                    and not release_marker.is_set())

        def observe_snapshot(directory):
            result = real_snapshot(directory)
            blocked, markers, contended = result
            if directory == control and observing_receipt() and not markers and (blocked, contended) == expected_lock_state:
                pending_reads.append(transaction_in_progress is not None)
                # A second pending read outside the database transaction is an
                # observed retry even when the worker waits before starting SQL.
                if pending_reads.count(False) == 2 and not receipt_phase.is_set():
                    phases.append("repeated_pending_read")
                    receipt_phase.set()
            return result

        def transaction_began(session, transaction, connection):
            nonlocal transaction_in_progress
            if transaction.parent is None and observing_receipt():
                transaction_in_progress = transaction

        def transaction_ended(session, transaction):
            nonlocal transaction_in_progress
            if transaction is transaction_in_progress:
                transaction_in_progress = None
                if observing_receipt() and any(pending_reads) and not receipt_phase.is_set():
                    phases.append("receipt_transaction_closed")
                    receipt_phase.set()

        def read_fault(path):
            config_reads.append(path)
            if path == gate.settings.provider_config_file:
                raise OSError(errno.EIO, "synthetic provider configuration read fault")
            raise AssertionError("unexpected configuration path")

        if before_main_lock:
            monkeypatch.setattr(durability, "_sync_directory", delay_control_sync)
        else:
            monkeypatch.setattr(durability.os, "replace", delay_marker)
        monkeypatch.setattr(durability, "marker_snapshot", observe_snapshot)
        event.listen(gate.factory, "after_begin", transaction_began)
        event.listen(gate.factory, "after_transaction_end", transaction_ended)
        try:
            with ThreadPoolExecutor(max_workers=2, thread_name_prefix="pending-paid-receipt") as executor:
                def on_wire(_request):
                    with gate.factory.begin() as session:
                        step = session.get(Step, gate.step_id)
                        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step.id))
                        observation["authorization"] = {
                            "attempt_id": attempt.id, "attempt_status": attempt.status,
                            "step_status": step.status, "calls": step.calls,
                            "lease_owner": step.lease_owner, "lease_expires_at": aware(step.lease_expires_at),
                        }
                        if before_main_lock:
                            session.get(Run, gate.running).active_seconds = accrued_before_call
                    clock.seconds = failure_at
                    writers.append(executor.submit(
                        durability.mark_failure, gate.factory, "artifact_storage_failed",
                        artifact_directory=artifacts, control_directory=control,
                    ))
                    observation["marker_ready"] = marker_ready.wait(10)
                    with gate.factory() as session:
                        policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
                        run = session.get(Run, gate.running)
                        observation["database_gate"] = (
                            bool(policy.metadata_json.get("durability_compromised")),
                            bool(policy.metadata_json.get("dispatch_locked")),
                            policy.spending_locked,
                        )
                        observation["markers"] = list(control.glob("failure_*.json"))
                        observation["lock_gate"] = durability.marker_pending(artifacts, control_directory=control)
                        observation["remaining_at_anchor"] = remaining_active(run, now=clock())
                        observation["remaining_at_receipt"] = remaining_active(run, now=clock.zero + timedelta(seconds=receipt_at))
                    if fault == "configuration_read":
                        monkeypatch.setattr(configuration, "read_operator_configuration", read_fault)
                        observation["configuration_fault_armed"] = True
                    clock.seconds = receipt_at
                    if publication == "before_receipt":
                        release_marker.set()
                        observation["recorded_before_receipt"] = writers[0].result(timeout=10)
                    wire_returning.set()

                adapter = gate.adapter(on_wire)

                def deliver():
                    nonlocal delivery_thread
                    delivery_thread = threading.get_ident()
                    return gate.deliver(adapter)

                delivery = executor.submit(deliver)
                before_release = None
                pending_lease = None
                try:
                    if publication == "after_receipt":
                        if wire_returning.wait(10) and receipt_phase.wait(5):
                            before_release = gate.receipt()
                            with gate.factory() as session:
                                step = session.get(Step, gate.step_id)
                                expiration = aware(step.lease_expires_at) if step.lease_expires_at else None
                                pending_lease = (step.lease_owner, expiration)
                        release_marker.set()
                    outcome = delivery.result(timeout=15)
                finally:
                    release_marker.set()
                recording = [writer.result(timeout=10) for writer in writers]
        finally:
            event.remove(gate.factory, "after_begin", transaction_began)
            event.remove(gate.factory, "after_transaction_end", transaction_ended)

        assert observation.get("marker_ready") and wire_returning.is_set(), observation
        assert parked == marker_released == recording == [True], (parked, marker_released, recording)
        assert observation["database_gate"] == (False, False, False), observation
        assert observation["markers"] == [] and observation["lock_gate"] is (not before_main_lock), observation
        assert observation.get("configuration_fault_armed", False) is (fault == "configuration_read"), observation
        assert observation["remaining_at_anchor"] > 25, observation
        if before_main_lock:
            assert 0 < observation["remaining_at_receipt"] < 25, observation
        authorized = observation["authorization"]
        assert authorized["step_status"] == authorized["attempt_status"] == "authorized", authorized
        assert authorized["calls"] == 1 and authorized["lease_expires_at"] > clock(), authorized
        if publication == "before_receipt":
            assert observation["recorded_before_receipt"] is True, observation
        else:
            assert receipt_phase.is_set() and pending_reads and before_release is not None, (phases, pending_reads)

        saved = gate.receipt()
        response = saved["response"] or {}
        duplicate = gate.deliver(adapter)
        with gate.factory() as session:
            run = session.get(Run, gate.running)
            step = session.get(Step, gate.step_id)
            attempt = session.get(Attempt, authorized["attempt_id"])
            captured = active_elapsed(run)
            committed = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
            contributed = list(session.scalars(select(Event).where(
                Event.run_id == gate.running, Event.event_type == "content.committed",
            )))
            report = {
                "worker": outcome, "duplicate": duplicate, "run": run.status,
                "step_status": step.status, "step_error": step.error_code,
                "receipt_status": saved["attempt_status"], "before_release": before_release,
                "output_retained": bool(saved["step_result"] and response.get("output")),
                "content_discarded": response.get("content_discarded"),
                "ledger_status": saved["ledger_status"], "ledger_cost": saved["ledger_cost"],
                "anchor": failure_at, "arrival": receipt_at, "captured": captured, "phases": phases,
                "configuration_read_attempts": len(config_reads),
                "contribution_events": [item.payload.get("active_seconds") for item in contributed],
            }
            assert committed.metadata_json["durability_failed_at"] == (clock.zero + timedelta(seconds=failure_at)).isoformat()
            assert attempt.lease_owner == authorized["lease_owner"], report
            assert step.lease_owner is None and step.lease_expires_at is None, report
        assert len(gate.sent) == 1 and duplicate == {"status": "settled"}, report
        assert gate.receipt() == saved, report
        assert saved["attempt_id"] == authorized["attempt_id"], report
        assert saved["attempt_status"] == "succeeded" and saved["certainty"] == "reported", report
        assert saved["ledger_status"] == "settled" and Decimal(saved["ledger_cost"]) == Decimal("0.0002"), report
        assert captured == accrued_before_call + failure_at and run.status == "running", report
        assert saved["step_status"] == "succeeded" and report["output_retained"], report
        assert saved["response"]["output"] == saved["step_result"]["output"] == gate.outputs[0]
        assert report["contribution_events"] == [accrued_before_call + failure_at], report
        if before_release is not None:
            assert before_release["attempt_id"] == authorized["attempt_id"], report
            assert before_release["attempt_status"] == before_release["step_status"] == "authorized", report
            assert before_release["ledger_status"] == "reserved" and before_release["ledger_cost"] is None, report
            assert before_release["step_result"] is None and before_release["response"] is None, report
            assert pending_lease == (authorized["lease_owner"], authorized["lease_expires_at"]), report
    finally:
        gate.close()
