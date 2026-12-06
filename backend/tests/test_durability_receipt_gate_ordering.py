"""A durability gate can arrive during paid receipt configuration validation."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
import errno
import json
from pathlib import Path
import threading

import pytest
from sqlalchemy import event, select

from backend.tests.test_durability_failure_observation import Clock
from backend.tests.test_durability_gate_recovery_behavior import native_gate as native_gate
from round_robin.database.models import Event, Run, Step, utcnow
from round_robin.operations import durability
from round_robin.ops import set_policy_flag
from round_robin.orchestration import admission, budget, configuration, pauses
from round_robin.worker import tasks


@pytest.mark.parametrize("at_expiry", [False, True], ids=["just_before", "at_expiry"])
def test_receipt_observation_respects_frozen_configuration_expiry(native_gate, monkeypatch, at_expiry):
    with native_gate.factory.begin() as session, ExitStack() as receipt_commit:
        run = admission.lock_work_run(session, native_gate.running)
        start = budget.aware(run.active_started_at)
        expiry = start + timedelta(seconds=1)
        previous_expiry = datetime.fromisoformat(run.configuration["expires_at"])
        assert expiry < previous_expiry
        run.configuration = {**run.configuration, "expires_at": expiry.isoformat()}
        just_before = expiry - timedelta(microseconds=1)
        monkeypatch.setattr(configuration, "utcnow", lambda: just_before)
        observed_at = expiry if at_expiry else just_before
        if at_expiry:
            with pytest.raises(budget.BudgetDenied, match="^frozen_configuration_expired$"):
                admission.check_eligible(session, run, receipt_commit=receipt_commit, receipt_clock=lambda: observed_at)
        else:
            assert admission.check_eligible(
                session, run, receipt_commit=receipt_commit, receipt_clock=lambda: observed_at,
            ) == observed_at


@pytest.mark.parametrize(("publication", "configuration_state", "authority", "retained"), [
    ("before_sample", "unreadable", None, True),
    ("after_sample", "unreadable", None, True),
    ("after_config_sample", "unreadable", None, True),
    ("during_read", "unreadable", None, True),
    ("pending_during_read", "unreadable", None, True),
    ("during_read", "readable", None, True),
    ("none", "unreadable", None, False),
    ("none", "readable", None, True),
    ("cleared", "unreadable", None, False),
    ("during_read", "changed", None, False),
    ("during_read", "invalid", None, False),
    ("during_read", "unreadable", "lease_expired", False),
    ("during_read", "unreadable", "execution_fenced", False),
    ("during_read", "unreadable", "dispatch_locked", False),
    ("before_sample", "unreadable", "funding_disabled", False),
])
def test_paid_receipt_rechecks_gate_at_operator_file_read(
    native_gate, monkeypatch, publication, configuration_state, authority, retained,
):
    control = native_gate.settings.durability_control_directory
    artifacts = native_gate.settings.artifact_directory
    path = native_gate.settings.provider_config_file
    real_replace = durability.os.replace
    real_snapshot = durability.marker_snapshot
    real_read = configuration.read_operator_configuration
    marker_entered, marker_written, release_marker = (threading.Event() for _ in range(3))
    arm_receipt = False
    reads, observations, writers = [], [], []
    with native_gate.factory() as session:
        run = session.get(Run, native_gate.running)
        clock = Clock()
        clock.zero = budget.aware(run.active_started_at)
        initial_active = run.active_seconds
    clock.seconds = 1
    for module in (budget, durability, pauses, tasks):
        monkeypatch.setattr(module, "utcnow", clock)

    def replace_marker(source, destination):
        target = Path(destination)
        marker = target.parent == control and target.name.startswith("failure_")
        if marker:
            marker_entered.set()
            if publication == "pending_during_read":
                assert release_marker.wait(5)
        real_replace(source, destination)
        if marker:
            marker_written.set()

    def observe_snapshot(directory):
        snapshot = real_snapshot(directory)
        if arm_receipt and directory == control:
            observations.append(snapshot)
            if publication == "after_sample" and not writers:
                publish()
            if publication == "after_config_sample" and reads and not writers:
                assert snapshot == (False, [], False)
                clock.seconds = 9
                publish()
                assert real_snapshot(directory)[1]
                clock.seconds = 17
        return snapshot

    def read_configuration(requested_path):
        assert requested_path == path
        if not arm_receipt:
            return real_read(requested_path)
        reads.append(requested_path)
        raw = real_read(requested_path)
        if publication in {"during_read", "pending_during_read"} and not writers:
            clock.seconds = 9
            publish()
            clock.seconds = 17
        if configuration_state == "unreadable":
            raise OSError(errno.EIO, "synthetic operator configuration read failure")
        return raw

    def request_returning(_request):
        nonlocal arm_receipt
        if authority == "dispatch_locked":
            set_policy_flag(native_gate.factory, name="dispatch_locked", value=True)
        elif authority in {"lease_expired", "execution_fenced"}:
            with native_gate.factory.begin() as session:
                if authority == "lease_expired":
                    session.get(Step, native_gate.step_id).lease_expires_at = utcnow() - timedelta(seconds=1)
                else:
                    session.get(Run, native_gate.running).execution_fence += 1
        elif authority == "funding_disabled":
            monkeypatch.setattr(configuration, "settings", replace(native_gate.settings, paid_access_enabled=False))
        if configuration_state == "changed":
            data = json.loads(path.read_text())
            data["version"] = "synthetic-config-v2"
            path.write_text(json.dumps(data))
        elif configuration_state == "invalid":
            path.write_text("invalid provider configuration")
        if publication in {"before_sample", "cleared"}:
            native_gate.install_gate(monkeypatch, "marker")
            if publication == "cleared":
                native_gate.clear_gate()
        arm_receipt = True

    def release_after_transaction(_session, transaction):
        # Give the worker one observation of a late writer with no cutoff.
        if publication == "pending_during_read" and writers and transaction.parent is None:
            release_marker.set()

    monkeypatch.setattr(durability.os, "replace", replace_marker)
    monkeypatch.setattr(durability, "marker_snapshot", observe_snapshot)
    monkeypatch.setattr(configuration, "read_operator_configuration", read_configuration)
    event.listen(native_gate.factory, "after_transaction_end", release_after_transaction)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            def publish():
                writers.append(pool.submit(
                    durability.mark_failure, native_gate.factory, "artifact_storage_failed",
                    artifact_directory=artifacts, control_directory=control,
                ))
                publication_event = marker_entered if publication == "pending_during_read" else marker_written
                assert publication_event.wait(5)

            adapter = native_gate.adapter(request_returning)
            try:
                outcome = native_gate.deliver(adapter)
            finally:
                release_marker.set()
            publishes_marker = publication in {
                "after_sample", "after_config_sample", "during_read", "pending_during_read",
            }
            assert [writer.result(timeout=5) for writer in writers] == ([True] if publishes_marker else [])
    finally:
        event.remove(native_gate.factory, "after_transaction_end", release_after_transaction)

    if publication == "before_sample":
        assert observations[0][1]
    else:
        assert observations[0] == (False, [], False)
    if publication == "pending_during_read":
        assert (True, [], True) in observations
    if authority != "funding_disabled":
        assert reads
    saved = native_gate.receipt()
    assert outcome["status"] == ("persisted" if retained else "late_result_fenced"), (outcome, saved)
    assert saved["attempt_status"] == "succeeded" and saved["certainty"] == "reported"
    assert saved["ledger_status"] == "settled" and Decimal(saved["ledger_cost"]) == Decimal("0.0002")
    if retained:
        assert saved["step_status"] == "succeeded"
        assert saved["response"]["output"] == saved["step_result"]["output"] == native_gate.outputs[0]
    else:
        assert saved["step_result"] is None and saved["response"]["content_discarded"] is True
    with native_gate.factory() as session:
        contributions = list(session.scalars(select(Event).where(
            Event.run_id == native_gate.running, Event.event_type == "content.committed",
        )))
        assert [item.payload["step_id"] for item in contributions] == ([native_gate.step_id] if retained else [])
        if publication in {"after_config_sample", "during_read"} and retained:
            assert contributions[0].payload["active_seconds"] == initial_active + 9
    duplicate = native_gate.deliver(adapter)
    assert duplicate["status"] == ("already_claimed" if authority == "execution_fenced" else "settled")
    assert len(native_gate.sent) == 1 and native_gate.receipt() == saved
