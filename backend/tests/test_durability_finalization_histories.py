"""Native terminal histories stop the active clock at the first real outage."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
import errno
import importlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient
from hypothesis import given, settings, strategies as st
import pytest
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

# Each native standalone selection owns complete model registration.
import round_robin.app

from backend.tests.test_api import command, create, start
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Event, ReportVersion, Run, Step, utcnow
from round_robin.dispatcher.service import reconcile_once
from round_robin.operations import durability
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run, fence_unreadable_saved_state, finalize_run, quarantine_publication
from round_robin.worker import tasks


FINALIZERS = ["advance", "reconciler", "worker_task", "eager_progress"]
RECORDINGS = ["marker_only", "both", "db_only"]


class Clock:
    def __init__(self):
        self.zero, self.seconds = utcnow(), 0

    def __call__(self):
        return self.zero + timedelta(seconds=self.seconds)


def _install_clock(patch, clock):
    for suffix in ("api.events", "orchestration.admission", "orchestration.budget", "orchestration.controller", "database.services", "dispatcher.service", "operations.durability", "worker.tasks", "orchestration.circuits"):
        patch.setattr(importlib.import_module("round_robin." + suffix), "utcnow", clock)
    try:
        pauses = importlib.import_module("round_robin.orchestration.pauses")
    except ModuleNotFoundError as error:
        # Accepted baseline must reach its behavioral assertions too.
        if error.name != "round_robin.orchestration.pauses":
            raise
    else:
        patch.setattr(pauses, "utcnow", clock)


@contextmanager
def _scenario(parent, monkeypatch):
    with TemporaryDirectory(prefix="finalization-history-", dir=parent) as name:
        directory = Path(name)
        configuration = replace(Settings(), artifact_directory=directory / "private", durability_control_directory=directory / "control")
        application = create_app(f"sqlite:///{directory / 'native.sqlite'}", settings=configuration, initialize=True)
        clock = Clock()
        try:
            with monkeypatch.context() as patch:
                _install_clock(patch, clock)
                with TestClient(application) as client:
                    yield application, client, clock, patch
        finally:
            application.state.engine.dispose()


def _admit(application, client):
    response = start(client, create(client))
    assert response.status_code == 202, response.text
    run_id = response.json()["id"]
    with application.state.session_factory.begin() as session:
        run = lock_work_run(session, run_id)
        advance_run(session, run)
    with application.state.session_factory() as session:
        run = session.get(Run, run_id)
        authority = {key: getattr(run, key) for key in ("meeting_id", "owner_id", "created_at", "deployment_epoch", "recovery_generation", "initial_admission_expires_at", "first_admitted_at", "input_expires_at", "resumption_expires_at", "input_snapshot")}
        authority["configuration_expiries"] = {key: value for key, value in run.configuration.items() if "expir" in key or "configuration_hash" in key}
        return run_id, run.version, run.execution_fence, authority


def _record(application, monkeypatch, recording):
    def database_offline(*args, **kwargs):
        raise SQLAlchemyError("Synthetic failure-recording database outage")

    def marker_offline(*args, **kwargs):
        raise OSError(errno.EMFILE, "Synthetic marker descriptor exhaustion")

    with monkeypatch.context() as patch:
        if recording == "marker_only":
            patch.setattr(durability, "lock_policies", database_offline)
        elif recording == "db_only":
            patch.setattr(durability, "_sync_directory", marker_offline)
        recorded = durability.mark_failure(application.state.session_factory, "artifact_storage_failed", artifact_directory=application.state.settings.artifact_directory, control_directory=application.state.settings.durability_control_directory)
    assert recorded


def _stop(client, run_id, version):
    payload = command(expected_run_version=version)
    response = client.post(f"/api/runs/{run_id}/cancel", json=payload)
    assert response.status_code == 200 and response.json()["status"] == "cancel_requested", response.text
    assert client.post(f"/api/runs/{run_id}/cancel", json=payload).json() == response.json()
    return response.json()


def _finalize(application, run_id, finalizer, fence, generation, patch):
    factory = application.state.session_factory
    if finalizer == "advance":
        with factory.begin() as session:
            advance_run(session, lock_work_run(session, run_id))
    elif finalizer == "reconciler":
        reconcile_once(session_factory=factory)
    elif finalizer == "worker_task":
        patch.setattr(tasks, "SessionLocal", factory)
        result = tasks.finalize_task({"run_id": run_id, "execution_fence": fence, "recovery_generation": generation})
        assert result == {"status": "finalized"}
    else:
        tasks._progress_committed_run(run_id, "finalize", None, session_factory=factory, execution_fence=fence, recovery_generation=generation)


def _assert_terminal(application, run_id, expected, authority, stopped_fence, stopped_version, *, report=True):
    with application.state.session_factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stop_reason) == ("cancelled", "user_cancellation")
        assert run.active_seconds == expected and run.active_started_at is None
        assert run.execution_fence == stopped_fence + int(not report) and run.version == stopped_version + 1
        assert {key: getattr(run, key) for key in authority if key != "configuration_expiries"} == {key: value for key, value in authority.items() if key != "configuration_expiries"}
        assert {key: value for key, value in run.configuration.items() if "expir" in key or "configuration_hash" in key} == authority["configuration_expiries"]
        assert session.scalar(select(Attempt).where(Attempt.run_id == run_id)) is None
        assert all(step.calls == 0 and step.lease_owner is None and step.lease_expires_at is None for step in session.scalars(select(Step).where(Step.run_id == run_id)))
        events = list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "report.published")))
        reports = list(session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)))
        assert len(events) == len(reports) == int(report)
        if report:
            assert events[0].payload["active_seconds"] == expected
        report_bytes = [(item.id, item.content, session.connection().exec_driver_sql("SELECT CAST(content AS BLOB) FROM report_versions WHERE id = ?", (item.id,)).scalar_one()) for item in reports]
        return run.version, run.execution_fence, report_bytes


def _cancel_history(parent, monkeypatch, *, finalizer, failures, stop_at, delay, clear_first):
    with _scenario(parent, monkeypatch) as (application, client, clock, patch):
        run_id, version, fence, authority = _admit(application, client)
        actions = [(when, "fault", recording) for when, recording in failures] + [(stop_at, "stop", None)]
        stopped = None
        for when, action, recording in sorted(actions):
            clock.seconds = when
            if action == "fault":
                _record(application, monkeypatch, recording)
            else:
                stopped = _stop(client, run_id, version)
        assert stopped is not None
        with application.state.session_factory() as session:
            pending = session.get(Run, run_id)
            assert pending.execution_fence == fence + 1 and pending.version == version + 1
        expected = min(when for when, _ in failures)
        if clear_first:
            clock.seconds = max(stop_at, *(when for when, _ in failures)) + 1
            cleared = durability.storage_check(application.state.session_factory, application.state.settings.artifact_directory, clear=True, control_directory=application.state.settings.durability_control_directory)
            assert cleared["durability_gate_cleared"] and cleared["provider_requests"] == 0
        clock.seconds = max(stop_at, *(when for when, _ in failures)) + delay
        _finalize(application, run_id, finalizer, fence + 1, authority["recovery_generation"], patch)
        original = _assert_terminal(application, run_id, expected, authority, fence + 1, version + 1)
        if not clear_first:
            cleared = durability.storage_check(application.state.session_factory, application.state.settings.artifact_directory, clear=True, control_directory=application.state.settings.durability_control_directory)
            assert cleared["durability_gate_cleared"] and cleared["provider_requests"] == 0
        reconcile_once(session_factory=application.state.session_factory)
        assert _assert_terminal(application, run_id, expected, authority, fence + 1, version + 1) == original


@pytest.mark.parametrize("finalizer", FINALIZERS)
@pytest.mark.parametrize("recording", RECORDINGS)
def test_committed_stop_then_outage_uses_first_cutoff(tmp_path, monkeypatch, finalizer, recording):
    _cancel_history(tmp_path, monkeypatch, finalizer=finalizer, failures=[(13, recording)], stop_at=5, delay=100, clear_first=False)


def test_cancellation_fault_and_recovery_orders_preserve_active_union(tmp_path, monkeypatch):
    history = st.tuples(st.sampled_from(FINALIZERS), st.lists(st.tuples(st.integers(min_value=2, max_value=40), st.sampled_from(RECORDINGS)), min_size=1, max_size=3), st.integers(min_value=1, max_value=50), st.integers(min_value=2, max_value=120), st.booleans())

    @settings(max_examples=12, deadline=None)
    @given(st.lists(history, min_size=1, max_size=2))
    def exercise(histories):
        for finalizer, failures, stop_at, delay, clear_first in histories:
            _cancel_history(tmp_path, monkeypatch, finalizer=finalizer, failures=failures, stop_at=stop_at, delay=delay, clear_first=clear_first)

    exercise()


@pytest.mark.parametrize("boundary", ["ledger", "saved_state", "publication"])
def test_emergency_terminal_boundaries_observe_marker_after_stop(tmp_path, monkeypatch, boundary):
    with _scenario(tmp_path, monkeypatch) as (application, client, clock, _):
        run_id, version, fence, authority = _admit(application, client)
        clock.seconds = 5
        _stop(client, run_id, version)
        clock.seconds = 13
        _record(application, monkeypatch, "marker_only")
        clock.seconds = 113
        with application.state.session_factory.begin() as session:
            run = lock_work_run(session, run_id)
            if boundary == "ledger":
                session.add(BudgetOperation(id="broken_" + run_id, run_id=run_id, owner_id=run.owner_id, kind="model", status="unknown", reserved_usd="0", metadata_json={"model_call": "unreadable"}))
                session.flush()
                finalize_run(session, run)
            elif boundary == "saved_state":
                fence_unreadable_saved_state(session, run)
            else:
                quarantine_publication(session, run)
        _assert_terminal(application, run_id, 13, authority, fence + 1, version + 1, report=False)


def test_later_outage_does_not_rewrite_a_historical_terminal_clock(tmp_path, monkeypatch):
    with _scenario(tmp_path, monkeypatch) as (application, client, clock, patch):
        run_id, version, fence, authority = _admit(application, client)
        clock.seconds = 5
        _stop(client, run_id, version)
        clock.seconds = 7
        _finalize(application, run_id, "worker_task", fence + 1, authority["recovery_generation"], patch)
        original = _assert_terminal(application, run_id, 7, authority, fence + 1, version + 1)
        clock.seconds = 13
        _record(application, monkeypatch, "marker_only")
        clock.seconds = 113
        _finalize(application, run_id, "worker_task", fence + 1, authority["recovery_generation"], patch)
        assert _assert_terminal(application, run_id, 7, authority, fence + 1, version + 1) == original


def test_prefault_deadline_remains_reached_at_finalization(tmp_path, monkeypatch):
    with _scenario(tmp_path, monkeypatch) as (application, client, clock, _):
        run_id, _, _, _ = _admit(application, client)
        with application.state.session_factory.begin() as session:
            run = session.get(Run, run_id)
            run.configuration = {**run.configuration, "limits": {**run.configuration["limits"], "active_seconds": 10}}
        clock.seconds = 13
        _record(application, monkeypatch, "marker_only")
        clock.seconds = 113
        with application.state.session_factory.begin() as session:
            advance_run(session, lock_work_run(session, run_id))
        with application.state.session_factory() as session:
            run = session.get(Run, run_id)
            assert run.stop_reason == "active_deadline_exceeded" and run.active_seconds == 13
            assert session.scalar(select(Attempt).where(Attempt.run_id == run_id)) is None


def test_finalization_preserves_clock_regression_and_committed_stop(tmp_path, monkeypatch):
    with _scenario(tmp_path, monkeypatch) as (application, client, clock, patch):
        run_id, version, fence, authority = _admit(application, client)
        clock.seconds = 5
        _stop(client, run_id, version)
        clock.seconds = 13
        _record(application, monkeypatch, "marker_only")
        clock.seconds = -2
        _finalize(application, run_id, "worker_task", fence + 1, authority["recovery_generation"], patch)
        _assert_terminal(application, run_id, 0, authority, fence + 1, version + 1)
        with application.state.session_factory() as session:
            assert session.get(Run, run_id).configuration["active_clock_invalid"] is True


@pytest.mark.parametrize("marker", ["malformed", "future"])
def test_unprovable_marker_time_cannot_grant_historical_credit(tmp_path, monkeypatch, marker):
    with _scenario(tmp_path, monkeypatch) as (application, client, clock, patch):
        run_id, version, fence, authority = _admit(application, client)
        clock.seconds = 5
        _stop(client, run_id, version)
        clock.seconds = 13
        _record(application, monkeypatch, "marker_only")
        paths = list(application.state.settings.durability_control_directory.glob("failure_*.json"))
        assert len(paths) == 1
        content = "malformed" if marker == "malformed" else json.dumps({"code": "artifact_storage_failed", "timestamp": (clock.zero + timedelta(seconds=213)).isoformat()})
        paths[0].write_text(content)
        clock.seconds = 113
        _finalize(application, run_id, "worker_task", fence + 1, authority["recovery_generation"], patch)
        _assert_terminal(application, run_id, 113, authority, fence + 1, version + 1)
        assert durability.marker_pending(application.state.settings.artifact_directory, control_directory=application.state.settings.durability_control_directory)
