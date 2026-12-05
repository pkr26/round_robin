"""Funded audit receipts and independent outage publication share an ordering."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import fcntl
import json
from threading import Event as ThreadEvent, get_ident

import pytest
from sqlalchemy import select

from backend.tests.test_durability_failure_observation import Clock
from backend.tests.test_durability_pending_audit_receipt import (
    _receipt, active_pair, factory_of, finish_prior_roles, offline_adapter, rig as rig,
)
from round_robin.database import record_integrity
from round_robin.database.models import Event, Run, utcnow
from round_robin.operations import durability
from round_robin.orchestration import budget, pauses
from round_robin.worker import tasks


@pytest.mark.parametrize("publication", ["before_config_sample", "after_config_sample", "after_receipt_commit"])
def test_paid_audit_receipt_orders_with_outage_publication(rig, monkeypatch, publication):
    settings = rig[0].state.settings
    path = settings.provider_config_file
    funding = json.loads(path.read_text())
    for capability in funding["capabilities"].values():
        capability["context_window_tokens"] = 131072
    path.write_text(json.dumps(funding))
    running, _, _ = active_pair(rig, live=True)
    factory = factory_of(rig)
    step_id, provider, config = finish_prior_roles(rig, running)
    clock = Clock()
    clock.zero = utcnow()
    with factory.begin() as session:
        run = session.get(Run, running)
        limit = run.configuration["limits"]["active_seconds"]
        run.active_started_at = clock.zero
        run.active_seconds = limit - 93
    for module in (budget, durability, pauses, tasks):
        monkeypatch.setattr(module, "utcnow", clock)

    control = settings.durability_control_directory
    original_snapshot = durability.marker_snapshot
    original_lock = durability._marker_lock
    original_record = durability._record_failure
    original_append = record_integrity.append_event
    original_progress = tasks._progress_committed_run
    published, lock_probed = ThreadEvent(), ThreadEvent()
    receipt_thread = get_ident()
    response_returned = False
    snapshots, writers, writer_contended = [], [], []

    @contextmanager
    def probe_writer_lock(directory, *, exclusive=True):
        if directory == control and publication == "after_receipt_commit" and exclusive:
            with (directory / ".lock").open("rb") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    writer_contended.append(True)
                else:
                    writer_contended.append(False)
            lock_probed.set()
        with original_lock(directory, exclusive=exclusive):
            yield

    def observe_publication(factory, code, *, directory, failed_at, marker_saved):
        assert marker_saved
        published.set()
        return original_record(factory, code, directory=directory, failed_at=failed_at, marker_saved=marker_saved)

    def observe_snapshot(directory):
        if not response_returned or get_ident() != receipt_thread or directory != control:
            return original_snapshot(directory)
        configuration_sample = len(snapshots) == 1
        if configuration_sample and publication == "before_config_sample":
            publish_at_cutoff()
        snapshot = original_snapshot(directory)
        snapshots.append(snapshot)
        if len(snapshots) == 1:
            clock.seconds = 67
        if configuration_sample and publication == "after_config_sample":
            publish_at_cutoff()
        return snapshot

    def observe_contribution(session, run, event_type, payload):
        if publication == "after_receipt_commit" and event_type == "content.committed" and payload["step_id"] == step_id:
            clock.seconds = 69
            start_writer()
            # Probe without waiting for publication while the receipt holds policy.
            assert lock_probed.wait(5)
        return original_append(session, run, event_type, payload)

    def return_mock_response(request):
        nonlocal response_returned
        assert request.timeout_seconds > 50
        clock.seconds = 50
        response_returned = True

    def progress_after_publication(*args, **kwargs):
        # With the receipt transaction closed, schedule this case's writer
        # before eager progress can observe the gate for its next transaction.
        if publication == "after_receipt_commit":
            assert published.wait(5)
        return original_progress(*args, **kwargs)

    monkeypatch.setattr(durability, "_marker_lock", probe_writer_lock)
    monkeypatch.setattr(durability, "_record_failure", observe_publication)
    monkeypatch.setattr(durability, "marker_snapshot", observe_snapshot)
    monkeypatch.setattr(record_integrity, "append_event", observe_contribution)
    monkeypatch.setattr(tasks, "_progress_committed_run", progress_after_publication)
    with ThreadPoolExecutor(max_workers=1) as pool:
        def start_writer():
            writers.append(pool.submit(
                durability.mark_failure, factory, "artifact_storage_failed",
                artifact_directory=settings.artifact_directory, control_directory=control,
            ))

        def publish_at_cutoff():
            start_writer()
            assert published.wait(5)
            assert original_snapshot(control)[0]
            clock.seconds = 69

        outputs = []
        adapter, sends = offline_adapter(provider, config, return_mock_response, outputs=outputs)
        registry = {provider: adapter}
        outcome = tasks.execute_step(step_id, session_factory=factory, adapter_registry=registry)
        assert [writer.result(timeout=5) for writer in writers] == [True], (outcome, snapshots)

    assert snapshots[0] == (False, [], False)
    if publication == "before_config_sample":
        assert snapshots[1][0]
    else:
        assert snapshots[1] == (False, [], False)
    if publication == "after_receipt_commit":
        assert writer_contended == [True]
    saved = _receipt(factory, running, step_id)
    assert (saved["ledger_status"], saved["cost"], saved["certainty"]) == ("settled", "0.000125", "reported")
    with factory() as session:
        run = session.get(Run, running)
        remaining_at_outage = 24 if publication == "after_receipt_commit" else 26
        assert run.status == "running" and budget.remaining_active(run) == remaining_at_outage
        contributions = [
            item.payload for item in session.scalars(select(Event).where(
                Event.run_id == running, Event.event_type == "content.committed",
            )) if item.payload.get("step_id") == step_id
        ]
    assert (outcome["status"], saved["step_status"], saved["error"]) == ("persisted", "succeeded", None)
    assert saved["response"]["output"] == saved["output"]["output"] == outputs[0]
    assert [item["active_seconds"] for item in contributions] == [limit - 26]
    assert tasks.execute_step(step_id, session_factory=factory, adapter_registry=registry) == {"status": "settled"}
    assert len(sends) == 1 and _receipt(factory, running, step_id) == saved
