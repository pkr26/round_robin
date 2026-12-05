"""A delayed failure anchor must not become the active clock observation."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta
import errno
import importlib
from pathlib import Path
from tempfile import TemporaryDirectory
import threading

from hypothesis import example, given, settings, strategies as st
import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

# Standalone native selections register the complete application metadata.
import round_robin.app

from backend.tests.test_orchestration import seed
from round_robin.database.models import Attempt, Base, BudgetOperation, PolicyBucket, Run, Step, utcnow
from round_robin.operations import durability
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import aware
from round_robin.orchestration.controller import advance_run


class Clock:
    def __init__(self):
        self.zero, self.seconds = utcnow(), 0

    def __call__(self):
        return self.zero + timedelta(seconds=self.seconds)


@contextmanager
def _scenario(parent, monkeypatch):
    with TemporaryDirectory(prefix="failure-observation-", dir=parent) as name:
        directory = Path(name)
        artifacts, control = directory / "private", directory / "control"
        engine = create_engine(f"sqlite:///{directory / 'native.sqlite'}", connect_args={"check_same_thread": False, "timeout": 15})
        Base.metadata.create_all(engine)
        factory = sessionmaker(engine, expire_on_commit=False, info={"artifact_directory": artifacts, "durability_control_directory": control})
        clock = Clock()
        try:
            with monkeypatch.context() as patch:
                for suffix in ("operations.durability", "orchestration.admission", "orchestration.budget", "orchestration.controller", "database.services", "dispatcher.service", "orchestration.circuits", "worker.tasks"):
                    patch.setattr(importlib.import_module("round_robin." + suffix), "utcnow", clock)
                try:
                    pauses = importlib.import_module("round_robin.orchestration.pauses")
                except ModuleNotFoundError as error:
                    if error.name != "round_robin.orchestration.pauses":
                        raise
                else:
                    patch.setattr(pauses, "utcnow", clock)
                yield factory, artifacts, control, clock, patch
        finally:
            engine.dispose()


def _instant(value):
    return aware(value) if value is not None else None


def _authority(session, run):
    authority = {key: deepcopy(getattr(run, key)) for key in ("version", "execution_fence", "deployment_epoch", "recovery_generation", "input_snapshot")}
    authority.update({key: _instant(getattr(run, key)) for key in ("first_admitted_at", "initial_admission_expires_at", "input_expires_at", "resumption_expires_at")})
    authority["configuration"] = deepcopy({key: value for key, value in run.configuration.items() if key not in {"durability_pause", "active_clock_invalid"}})
    authority["steps"] = [(step.id, step.status, step.calls, step.generation, step.lease_owner, _instant(step.lease_expires_at)) for step in session.scalars(select(Step).where(Step.run_id == run.id).order_by(Step.id))]
    authority["money"] = [(operation.id, operation.kind, operation.status, operation.reserved_usd, operation.settled_usd, _instant(operation.authorized_at), deepcopy(operation.metadata_json)) for operation in session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run.id).order_by(BudgetOperation.id))]
    return authority


def _admit(factory, run_id, clock):
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        advance_run(session, run)
        assert run.status == "running" and _instant(run.active_started_at) == clock()
        assert not run.configuration.get("active_clock_invalid")
        return _authority(session, run)


def _read(factory, run_id):
    with factory() as session:
        run = session.get(Run, run_id)
        deployment = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        return {
            "status": run.status,
            "reason": run.stop_reason,
            "invalid": run.configuration.get("active_clock_invalid", False),
            "started": _instant(run.active_started_at),
            "seconds": run.active_seconds,
            "pause": deepcopy(run.configuration.get("durability_pause")),
            "authority": _authority(session, run),
            "attempts": list(session.scalars(select(Attempt.id).where(Attempt.run_id == run_id))),
            "gate": deepcopy(deployment.metadata_json),
        }


def _record(factory, artifacts, control):
    return durability.mark_failure(factory, "artifact_storage_failed", artifact_directory=artifacts, control_directory=control)


def _assert_observation(factory, artifacts, control, run_id, original, clock, *, admitted_at, backward=False, marker=True):
    before = _read(factory, run_id)
    # Observe native downstream progression before asserting either outcome.
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
    after = _read(factory, run_id)

    entries = durability._markers(control)
    assert bool(entries) is marker
    if marker:
        assert min(aware(datetime.fromisoformat(data["timestamp"])) for _, data in entries) == clock.zero
    assert aware(datetime.fromisoformat(before["gate"]["durability_failed_at"])) == clock.zero
    assert before["gate"]["durability_compromised"] and before["gate"]["dispatch_locked"]
    assert before["authority"] == original
    assert before["attempts"] == after["attempts"] == []
    assert all(step[2] == 0 for step in original["steps"])
    assert before["started"] is None
    assert before["seconds"] == max(0, -admitted_at)
    assert before["invalid"] is backward, before
    if backward:
        assert after["reason"] == "clock_regression", after
        assert after["status"] in {"failed", "completed_with_limitations"}
    else:
        assert before["pause"]["started_at"] == clock.zero.isoformat()
        assert after["status"] == "running" and after["reason"] is None, after
        assert not after["invalid"] and after["started"] is None
        assert after["seconds"] == max(0, -admitted_at)
        assert after["authority"] == original


def _marker_history(parent, monkeypatch, *, admitted_at, observed_at, repeat=False, backward=False):
    with _scenario(parent, monkeypatch) as (factory, artifacts, control, clock, patch):
        run_id = seed(factory)
        original = None
        progress, callback_errors = [], []
        if admitted_at < 0:
            clock.seconds = admitted_at
            original = _admit(factory, run_id, clock)
            progress.append("native_admission_committed")
        clock.seconds = 0
        reached, release = threading.Event(), threading.Event()
        real_sync = durability._sync_directory

        def delayed_sync(path):
            result = real_sync(path)
            if threading.current_thread().name.startswith("failure-marker") and Path(path) == control.parent and not reached.is_set():
                progress.append("real_parent_fsync_completed_before_publication")
                reached.set()
                if not release.wait(10):
                    callback_errors.append("marker release timed out")
                    raise RuntimeError(callback_errors[-1])
            return result

        patch.setattr(durability, "_sync_directory", delayed_sync)
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="failure-marker") as workers:
            pending = workers.submit(_record, factory, artifacts, control)
            try:
                assert reached.wait(10), "invalid schedule: native prepublication fsync was not reached"
                assert not durability.marker_pending(artifacts, control_directory=control)
                if original is None:
                    clock.seconds = admitted_at
                    original = _admit(factory, run_id, clock)
                    progress.append("native_admission_committed")
                clock.seconds = observed_at
            finally:
                release.set()
            assert pending.result(timeout=10) is True
        assert callback_errors == []
        expected = ["native_admission_committed", "real_parent_fsync_completed_before_publication"] if admitted_at < 0 else ["real_parent_fsync_completed_before_publication", "native_admission_committed"]
        assert progress == expected
        if repeat:
            clock.seconds = observed_at + 1
            assert _record(factory, artifacts, control) is True
        _assert_observation(factory, artifacts, control, run_id, original, clock, admitted_at=admitted_at, backward=backward)


@pytest.mark.parametrize("delay", [2, 10])
def test_native_admission_during_delayed_marker_uses_current_observation(tmp_path, monkeypatch, delay):
    _marker_history(tmp_path, monkeypatch, admitted_at=delay, observed_at=delay + 1)


def test_failure_anchor_interval_and_observation_orders(tmp_path, monkeypatch):
    @settings(max_examples=12, deadline=None)
    @given(admitted_at=st.integers(min_value=-20, max_value=20), gap=st.integers(min_value=0, max_value=10), repeat=st.booleans())
    @example(admitted_at=2, gap=1, repeat=False)
    def exercise(admitted_at, gap, repeat):
        _marker_history(tmp_path, monkeypatch, admitted_at=admitted_at, observed_at=max(0, admitted_at) + gap, repeat=repeat)

    exercise()


def test_actual_backward_observation_is_still_rejected(tmp_path, monkeypatch):
    _marker_history(tmp_path, monkeypatch, admitted_at=10, observed_at=8, backward=True)


@pytest.mark.parametrize("delay", [2, 10])
def test_native_policy_lock_wait_uses_post_lock_observation(tmp_path, monkeypatch, delay):
    with _scenario(tmp_path, monkeypatch) as (factory, artifacts, control, clock, patch):
        run_id = seed(factory)
        attempted, acquired, release = threading.Event(), threading.Event(), threading.Event()
        progress, callback_errors = [], []
        engine = factory.kw["bind"]
        real_sync = durability._sync_directory

        def recording_thread():
            return threading.current_thread().name.startswith("failure-policy-lock")

        def policy_insert(context):
            statement = getattr(getattr(context, "compiled", None), "statement", None)
            table = getattr(statement, "table", None)
            return getattr(context, "isinsert", False) and getattr(table, "name", None) == PolicyBucket.__tablename__

        def marker_unavailable(path):
            if recording_thread() and Path(path) == control.parent:
                progress.append("marker_unavailable")
                raise OSError(errno.EMFILE, "Synthetic marker descriptor exhaustion")
            return real_sync(path)

        def before_cursor(connection, cursor, statement, parameters, context, many):
            if recording_thread() and policy_insert(context) and not attempted.is_set():
                progress.append("native_policy_write_attempted")
                attempted.set()

        def after_cursor(connection, cursor, statement, parameters, context, many):
            if recording_thread() and policy_insert(context) and not acquired.is_set():
                progress.append("native_policy_write_acquired")
                acquired.set()
                if not release.wait(10):
                    callback_errors.append("policy observation release timed out")
                    raise RuntimeError(callback_errors[-1])

        patch.setattr(durability, "_sync_directory", marker_unavailable)
        event.listen(engine, "before_cursor_execute", before_cursor)
        event.listen(engine, "after_cursor_execute", after_cursor)
        try:
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="failure-policy-lock") as workers:
                try:
                    with factory.begin() as session:
                        # This native owner acquires SQLite's write lock before
                        # the recorder's real policy INSERT is attempted.
                        run = lock_work_run(session, run_id)
                        pending = workers.submit(_record, factory, artifacts, control)
                        assert attempted.wait(10), "invalid schedule: recorder did not attempt its policy lock"
                        assert not acquired.is_set(), "invalid schedule: recorder did not wait for the held native lock"
                        assert not durability.marker_pending(artifacts, control_directory=control)
                        clock.seconds = delay
                        advance_run(session, run)
                        assert run.status == "running" and _instant(run.active_started_at) == clock()
                        assert not run.configuration.get("active_clock_invalid")
                        original = _authority(session, run)
                    assert acquired.wait(10), "invalid schedule: recorder did not acquire the released native lock"
                    clock.seconds = delay + 1
                finally:
                    release.set()
                assert pending.result(timeout=10) is True
        finally:
            event.remove(engine, "before_cursor_execute", before_cursor)
            event.remove(engine, "after_cursor_execute", after_cursor)
        assert callback_errors == []
        assert progress == ["marker_unavailable", "native_policy_write_attempted", "native_policy_write_acquired"]
        _assert_observation(factory, artifacts, control, run_id, original, clock, admitted_at=delay, marker=False)
