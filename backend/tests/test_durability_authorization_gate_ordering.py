"""Order native model authorizations and independent durability markers."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
import errno
import os
from pathlib import Path
from threading import Event, current_thread
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError

from backend.tests.test_durability_failure_observation import Clock
from backend.tests.test_durability_gate_recovery_behavior import native_gate as native_gate
from round_robin.database.models import BudgetOperation, Outbox, PolicyBucket, ReportVersion, Run, Step
from round_robin.operations import durability
from round_robin.orchestration import admission, budget, configuration, controller, pauses
from round_robin.worker import tasks


def record_failure(fixture):
    return durability.mark_failure(
        fixture.factory, "artifact_storage_failed", artifact_directory=fixture.settings.artifact_directory,
        control_directory=fixture.settings.durability_control_directory,
    )


def saved_claim_and_hold(fixture):
    with fixture.factory() as session:
        step = session.get(Step, fixture.step_id)
        hold = session.get(BudgetOperation, f"finish_{fixture.running}")
        return (step.status, step.lease_owner, step.lease_expires_at, hold.reserved_usd, hold.metadata_json)


def saved_intake_scope(fixture):
    with fixture.factory() as session:
        run = session.get(Run, fixture.running)
        step = session.get(Step, fixture.step_id)
        return (
            (run.id, run.meeting_id, run.owner_id, run.preflight_id, run.stage, run.version, run.execution_fence,
             run.deployment_epoch, run.recovery_generation, run.first_admitted_at,
             run.configuration["operator_configuration_hash"]),
            (step.id, step.run_id, step.stage, step.provider, step.role_slot_id, step.generation, step.error_code),
        )


def advance_intake(fixture):
    with fixture.factory.begin() as session:
        controller.advance_run(session, admission.lock_work_run(session, fixture.running))


def fail_operator_read(monkeypatch, path, *, at_read, before_error):
    # Scope the fault to the operator file's actual stream. Marker, artifact,
    # and SQLite I/O proceed through their ordinary paths.
    expected_file = path.stat()
    fdopen = os.fdopen
    reads = []

    @contextmanager
    def failing_stream(stream):
        def read(size):
            reads.append(size)
            if len(reads) < at_read:
                return stream.read(size)
            if len(reads) == at_read:
                before_error()
            raise OSError(errno.EIO, "synthetic operator configuration file read failure")

        with stream:
            yield SimpleNamespace(read=read)

    def open_stream(descriptor, mode="r", *args, **kwargs):
        stream = fdopen(descriptor, mode, *args, **kwargs)
        if mode == "rb" and os.path.samestat(os.fstat(descriptor), expected_file):
            return failing_stream(stream)
        return stream

    monkeypatch.setattr(os, "fdopen", open_stream)
    return reads


@pytest.mark.parametrize(
    ("entry_point", "at_read"), [("worker", 1), ("worker", 2), ("advance", 2)],
    ids=["worker", "worker_budget", "advance"],
)
@pytest.mark.parametrize("publication", ["published", "unpublished"])
def test_late_storage_gate_during_unsent_operator_read_preserves_intake(
    native_gate, monkeypatch, entry_point, at_read, publication,
):
    control = native_gate.settings.durability_control_directory
    clock = Clock()
    with native_gate.factory() as session:
        run = session.get(Run, native_gate.running)
        clock.zero = budget.aware(run.active_started_at)
        initial_started_at, initial_active = run.active_started_at, run.active_seconds
    clock.seconds = 1
    cutoff = (clock.zero + timedelta(seconds=9)).isoformat()
    for module in (admission, budget, configuration, controller, durability, pauses, tasks):
        monkeypatch.setattr(module, "utcnow", clock)

    original_scope = saved_intake_scope(native_gate)
    original_claim = saved_claim_and_hold(native_gate)
    original_counters = native_gate.counters()
    assert original_claim[:3] == ("pending", None, None)
    assert original_counters == {"step_calls": 0, "infrastructure_claims": 0, "attempts": 0, "model_operations": 0}
    adapter = native_gate.adapter()
    persist_gate, replace_file = durability._record_failure, os.replace
    marker_at_rename, marker_published, release_marker = Event(), Event(), Event()
    writers = []

    def observe_publication(factory, code, *, directory, failed_at, marker_saved):
        assert marker_saved
        marker_published.set()
        return persist_gate(factory, code, directory=directory, failed_at=failed_at, marker_saved=marker_saved)

    def pause_marker_rename(source, destination):
        target = Path(destination)
        if target.parent == control and target.name.startswith("failure_"):
            marker_at_rename.set()
            assert release_marker.wait(5)
        return replace_file(source, destination)

    def start_failure_writer():
        assert durability.marker_snapshot(control) == (False, [], False)
        clock.seconds = 9
        writers.append(pool.submit(record_failure, native_gate))
        visible = marker_published if publication == "published" else marker_at_rename
        assert visible.wait(5)
        blocked, markers, contended = durability.marker_snapshot(control)
        assert blocked and contended
        assert [record["timestamp"] for _, record in markers] == ([cutoff] if publication == "published" else [])
        if publication == "unpublished":
            assert durability.marker_cutoff_snapshot(control) == (True, [], True)
        with native_gate.factory() as session:
            deployment = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
            assert not deployment.spending_locked and not deployment.metadata_json.get("durability_compromised")
        clock.seconds = 17

    def assert_retained_intake():
        native_gate.assert_original_runs_paused()
        assert saved_intake_scope(native_gate) == original_scope
        assert saved_claim_and_hold(native_gate) == original_claim
        assert native_gate.counters() == original_counters and native_gate.sent == []
        with native_gate.factory() as session:
            assert session.scalar(select(Outbox.id).where(Outbox.run_id == native_gate.running, Outbox.kind == "finalize")) is None

    with ThreadPoolExecutor(max_workers=1) as pool, monkeypatch.context() as injection:
        injection.setattr(durability, "_record_failure", observe_publication)
        if publication == "unpublished":
            injection.setattr(os, "replace", pause_marker_rename)
        reads = fail_operator_read(
            injection, native_gate.settings.provider_config_file, at_read=at_read, before_error=start_failure_writer,
        )
        try:
            if entry_point == "worker":
                outcome = native_gate.deliver(adapter)
            else:
                advance_intake(native_gate)
            if publication == "unpublished":
                assert_retained_intake()
                with native_gate.factory() as session:
                    run = session.get(Run, native_gate.running)
                    assert (run.active_started_at, run.active_seconds) == (initial_started_at, initial_active)
                    assert "durability_pause" not in run.configuration
        finally:
            release_marker.set()
        assert len(reads) >= at_read and [writer.result(timeout=5) for writer in writers] == [True]

    if entry_point == "worker":
        assert outcome == {"status": "dispatch_paused"}
    assert_retained_intake()
    with native_gate.factory() as session:
        run = session.get(Run, native_gate.running)
        assert run.active_started_at is None and run.active_seconds == initial_active + 9
        assert run.configuration["durability_pause"]["started_at"] == cutoff
        assert not run.configuration.get("active_clock_invalid")

    clock.seconds = 31
    native_gate.clear_gate()
    advance_intake(native_gate)
    assert native_gate.deliver(adapter) == {"status": "dispatch_paused"}
    assert_retained_intake()
    native_gate.unlock()
    advance_intake(native_gate)
    assert native_gate.deliver(adapter)["status"] == "persisted"
    assert native_gate.deliver(adapter) == {"status": "settled"}
    assert len(native_gate.sent) == 1
    assert (native_gate.packets[0].run_id, native_gate.packets[0].step_id) == (native_gate.running, native_gate.step_id)
    assert native_gate.receipt()["step_status"] == "succeeded"
    with native_gate.factory() as session:
        run = session.get(Run, native_gate.running)
        assert (run.status, run.stage, run.stop_reason) == ("running", "proposals", None)
        assert "durability_pause" not in run.configuration


@pytest.mark.parametrize(("entry_point", "at_read"), [("worker", 1), ("advance", 2)], ids=["worker", "advance"])
def test_unsent_operator_read_error_without_storage_gate_remains_local(native_gate, monkeypatch, entry_point, at_read):
    control = native_gate.settings.durability_control_directory
    counters = native_gate.counters()

    def assert_clear_gate():
        assert durability.marker_snapshot(control) == (False, [], False)

    reads = fail_operator_read(
        monkeypatch, native_gate.settings.provider_config_file, at_read=at_read, before_error=assert_clear_gate,
    )
    if entry_point == "worker":
        assert native_gate.deliver(native_gate.adapter()) == {"status": "policy_blocked", "code": "frozen_configuration_unavailable"}
    else:
        advance_intake(native_gate)
    assert len(reads) >= at_read
    assert_clear_gate()
    assert native_gate.counters() == counters and native_gate.sent == []
    with native_gate.factory() as session:
        run = session.get(Run, native_gate.running)
        assert (run.status, run.stop_reason) == ("failed", "frozen_configuration_unavailable")
        assert "durability_pause" not in run.configuration
        assert session.scalar(select(ReportVersion.id).where(ReportVersion.run_id == run.id)) is not None
        deployment = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        assert not deployment.spending_locked and not deployment.metadata_json.get("durability_compromised")


def test_healthy_authorization_commits_once_before_mock_send(native_gate):
    observed = []
    adapter = native_gate.adapter(lambda _: observed.append(native_gate.counters()))

    assert native_gate.deliver(adapter)["status"] == "persisted"
    assert native_gate.deliver(adapter)["status"] == "settled"

    assert observed == [{"step_calls": 1, "infrastructure_claims": 1, "attempts": 1, "model_operations": 1}]
    assert len(native_gate.sent) == 1
    assert native_gate.receipt()["request_id"] == "synthetic-durability-receipt"


def test_marker_during_final_settings_read_rolls_back_authorization(native_gate, monkeypatch):
    before = native_gate.counters()
    claim_and_hold = saved_claim_and_hold(native_gate)
    read_settings, persist_gate = configuration.read_operator_configuration, durability._record_failure
    published = Event()
    reads, counters_at_publication, writers = [], [], []

    def observe_publication(factory, code, *, directory, failed_at, marker_saved):
        assert marker_saved
        counters_at_publication.append(native_gate.counters())
        published.set()
        return persist_gate(factory, code, directory=directory, failed_at=failed_at, marker_saved=marker_saved)

    def read_during_failure(path):
        reads.append(path)
        if len(reads) == 2:
            writers.append(pool.submit(record_failure, native_gate))
            assert published.wait(5)
        return read_settings(path)

    monkeypatch.setattr(durability, "_record_failure", observe_publication)
    monkeypatch.setattr(configuration, "read_operator_configuration", read_during_failure)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = native_gate.deliver(native_gate.adapter())
        assert [writer.result(timeout=5) for writer in writers] == [True]

    assert result == {"status": "dispatch_paused"}
    assert counters_at_publication == [before]
    assert native_gate.counters() == before
    assert saved_claim_and_hold(native_gate) == claim_and_hold
    assert native_gate.sent == []


def test_held_gate_orders_authorization_commit_before_marker(native_gate, monkeypatch):
    append_event, lock, persist_gate = tasks.append_event, durability.fcntl.flock, durability._record_failure
    lock_probed = Event()
    writer_contended, writers, counters_at_publication, marker_finished_at_send = [], [], [], []

    def flag_authorization(session, run, event_type, payload):
        result = append_event(session, run, event_type, payload)
        if event_type == "attempt.authorized":
            session.info["probe_authorization_commit_order"] = True
        return result

    def probe_writer_lock(descriptor, operation):
        if operation != durability.fcntl.LOCK_EX or not current_thread().name.startswith("commit-order"):
            return lock(descriptor, operation)
        try:
            lock(descriptor, operation | durability.fcntl.LOCK_NB)
        except BlockingIOError:
            writer_contended.append(True)
            lock_probed.set()
            return lock(descriptor, operation)
        writer_contended.append(False)
        lock_probed.set()

    def before_commit(session):
        if session.info.pop("probe_authorization_commit_order", False):
            writers.append(pool.submit(record_failure, native_gate))
            assert lock_probed.wait(5)

    def observe_publication(factory, code, *, directory, failed_at, marker_saved):
        assert marker_saved
        counters_at_publication.append(native_gate.counters())
        return persist_gate(factory, code, directory=directory, failed_at=failed_at, marker_saved=marker_saved)

    def observe_send(_request):
        marker_finished_at_send.append(writers[0].result(timeout=5))

    monkeypatch.setattr(tasks, "append_event", flag_authorization)
    monkeypatch.setattr(durability.fcntl, "flock", probe_writer_lock)
    monkeypatch.setattr(durability, "_record_failure", observe_publication)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="commit-order") as pool:
        event.listen(native_gate.factory.class_, "before_commit", before_commit)
        try:
            result = native_gate.deliver(native_gate.adapter(observe_send))
            assert [writer.result(timeout=5) for writer in writers] == [True]
        finally:
            event.remove(native_gate.factory.class_, "before_commit", before_commit)

    assert writer_contended == [True]
    assert counters_at_publication == [{"step_calls": 1, "infrastructure_claims": 1, "attempts": 1, "model_operations": 1}]
    assert marker_finished_at_send == [True] and len(native_gate.sent) == 1
    assert result["status"] == "persisted"
    assert native_gate.receipt()["request_id"] == "synthetic-durability-receipt"


@pytest.mark.parametrize("commit_event", ["before_commit", "after_commit"])
def test_unconfirmed_commit_releases_guard_without_sending(native_gate, monkeypatch, commit_event):
    lock_path = native_gate.settings.durability_control_directory / ".lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.touch(mode=0o600)
    append_event = tasks.append_event
    fault = []

    def flag_authorization(session, run, event_type, payload):
        result = append_event(session, run, event_type, payload)
        if event_type == "attempt.authorized":
            session.info["inject_authorization_commit_error"] = True
        return result

    def fail_commit(session):
        if session.info.pop("inject_authorization_commit_error", False):
            fault.append(True)
            raise OperationalError("synthetic authorization commit fault", {}, Exception("synthetic"))

    monkeypatch.setattr(tasks, "append_event", flag_authorization)
    event.listen(native_gate.factory.class_, commit_event, fail_commit)
    try:
        assert native_gate.deliver(native_gate.adapter()) == {"status": "authorization_unconfirmed"}
    finally:
        event.remove(native_gate.factory.class_, commit_event, fail_commit)

    assert fault == [True] and native_gate.sent == []
    committed = int(commit_event == "after_commit")
    counters = native_gate.counters()
    assert counters == {
        "step_calls": committed, "infrastructure_claims": committed, "attempts": committed, "model_operations": committed,
    }
    descriptor = os.open(lock_path, os.O_RDWR)
    try:
        durability.fcntl.flock(descriptor, durability.fcntl.LOCK_EX | durability.fcntl.LOCK_NB)
    finally:
        os.close(descriptor)
