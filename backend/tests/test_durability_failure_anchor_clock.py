"""Trusted failure clocks remain checkpoints through delayed recording."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
import threading

from hypothesis import example, given, settings, strategies as st
import pytest

from backend.tests.test_durability_failure_observation import _scenario, _admit, _read, _record
from backend.tests.test_orchestration import seed
from round_robin.database.models import Run
from round_robin.dispatcher.service import reconcile_once
from round_robin.operations import durability
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import aware
from round_robin.orchestration.controller import advance_run
from round_robin.orchestration.pauses import sync_durability_pause_state


def _anchor_history(parent, monkeypatch, *, admitted_at, failed_at, observed_at, native_deadline=False):
    with _scenario(parent, monkeypatch) as (factory, artifacts, control, clock, patch):
        run_id = seed(factory)
        with factory() as session:
            horizon = session.get(Run, run_id).configuration["limits"]["active_seconds"]
        if native_deadline:
            # Use the originally frozen native horizon, without editing the
            # saved configuration or constructing new admission authority.
            admitted_at = failed_at - horizon
        original = None
        progress, callback_errors = [], []
        if admitted_at < failed_at:
            clock.seconds = admitted_at
            original = _admit(factory, run_id, clock)
            progress.append("native_admission_committed")
        clock.seconds = failed_at
        reached, release = threading.Event(), threading.Event()
        real_sync = durability._sync_directory

        def delayed_sync(path):
            result = real_sync(path)
            if threading.current_thread().name.startswith("failure-anchor-clock") and Path(path) == control.parent and not reached.is_set():
                progress.append("real_prepublication_parent_fsync_completed")
                reached.set()
                if not release.wait(10):
                    callback_errors.append("marker release timed out")
                    raise RuntimeError(callback_errors[-1])
            return result

        patch.setattr(durability, "_sync_directory", delayed_sync)
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="failure-anchor-clock") as workers:
            pending = workers.submit(_record, factory, artifacts, control)
            try:
                assert reached.wait(10), "invalid schedule: real prepublication fsync was not reached"
                assert not durability.marker_pending(artifacts, control_directory=control)
                if original is None:
                    clock.seconds = admitted_at
                    original = _admit(factory, run_id, clock)
                    progress.append("native_admission_committed")
                clock.seconds = observed_at
            finally:
                release.set()
            assert pending.result(timeout=10) is True
        before = _read(factory, run_id)
        with factory.begin() as session:
            advance_run(session, lock_work_run(session, run_id))
        after = _read(factory, run_id)
        marker_times = [aware(datetime.fromisoformat(data["timestamp"])) for _, data in durability._markers(control)]
        facts = {"admitted_at": admitted_at, "failed_at": failed_at, "observed_at": observed_at, "horizon": horizon, "before": before, "after": after, "progress": progress}
        assert callback_errors == []
        expected_progress = ["native_admission_committed", "real_prepublication_parent_fsync_completed"] if admitted_at < failed_at else ["real_prepublication_parent_fsync_completed", "native_admission_committed"]
        assert progress == expected_progress, facts
        expected_anchor = clock.zero + timedelta(seconds=failed_at)
        assert marker_times == [expected_anchor]
        assert aware(datetime.fromisoformat(before["gate"]["durability_failed_at"])) == expected_anchor
        assert before["gate"]["durability_compromised"] and before["gate"]["dispatch_locked"]
        assert before["authority"] == original
        assert before["attempts"] == after["attempts"] == []
        assert all(step[2] == 0 for step in original["steps"])
        assert before["started"] is after["started"] is None

        invalid = observed_at < failed_at - 1 or observed_at < admitted_at - 1
        if invalid:
            # Match existing invalid-interval semantics: preserve accumulated
            # seconds and reject the new interval rather than invent elapsed time.
            assert before["invalid"] is after["invalid"] is True, facts
            assert before["seconds"] == after["seconds"] == 0, facts
            assert after["reason"] == "clock_regression", facts
        else:
            expected_seconds = max(0, failed_at - admitted_at)
            assert before["invalid"] is after["invalid"] is False, facts
            assert before["seconds"] == after["seconds"] == expected_seconds, facts
            if native_deadline:
                assert expected_seconds == horizon
                assert after["reason"] == "active_deadline_exceeded", facts
            else:
                assert after["status"] == "running" and after["reason"] is None, facts
                assert after["authority"] == original


@pytest.mark.parametrize("observed_at", [-2, -1.000001, -1, -.999999])
def test_trusted_failure_anchor_has_exact_backward_tolerance(tmp_path, monkeypatch, observed_at):
    _anchor_history(tmp_path, monkeypatch, admitted_at=-10, failed_at=0, observed_at=observed_at)


def test_tolerated_clock_reversal_cannot_extend_original_native_deadline(tmp_path, monkeypatch):
    _anchor_history(tmp_path, monkeypatch, admitted_at=0, failed_at=0, observed_at=-1, native_deadline=True)


def test_raw_observation_is_checked_before_bounding_to_failure_anchor(tmp_path, monkeypatch):
    _anchor_history(tmp_path, monkeypatch, admitted_at=19, failed_at=18, observed_at=17)


@pytest.mark.parametrize("driver", ["advance", "reconcile"])
def test_running_deadline_waits_for_first_sampled_outage(tmp_path, monkeypatch, driver):
    with _scenario(tmp_path, monkeypatch) as (factory, artifacts, control, clock, patch):
        run_id = seed(factory)
        original = _admit(factory, run_id, clock)
        with factory() as session:
            horizon = session.get(Run, run_id).configuration["limits"]["active_seconds"]
        reached, release = threading.Event(), threading.Event()
        real_sync = durability._sync_directory

        def delayed_sync(path):
            real_sync(path)
            if Path(path) == control.parent:
                reached.set()
                assert release.wait(10)

        def progress():
            if driver == "reconcile":
                reconcile_once(session_factory=factory)
            else:
                with factory.begin() as session:
                    advance_run(session, lock_work_run(session, run_id))

        patch.setattr(durability, "_sync_directory", delayed_sync)
        clock.seconds = horizon - 1
        with ThreadPoolExecutor(max_workers=1) as writer:
            pending = writer.submit(_record, factory, artifacts, control)
            try:
                assert reached.wait(10)
                assert not durability.marker_pending(artifacts, control_directory=control)
                assert not _read(factory, run_id)["gate"].get("durability_compromised")
                clock.seconds = horizon + 1
                progress()
                before = _read(factory, run_id)
                assert (before["status"], before["reason"], before["started"]) == ("running", None, clock.zero)
                assert before["authority"] == original and not before["attempts"]
            finally:
                release.set()
            assert pending.result(timeout=10) is True

        progress()
        after = _read(factory, run_id)
        assert (after["status"], after["reason"], after["started"]) == ("running", None, None)
        assert after["seconds"] == horizon - 1
        assert after["authority"] == original and not after["attempts"]


@pytest.mark.parametrize("remaining", [0, 1], ids=["at_deadline", "time_remaining"])
def test_marker_newer_than_reader_clock_preserves_actual_cutoff(tmp_path, monkeypatch, remaining):
    with _scenario(tmp_path, monkeypatch) as (factory, artifacts, control, clock, patch):
        run_id = seed(factory)
        original = _admit(factory, run_id, clock)
        published = threading.Event()
        record_failure = durability._record_failure

        def record_after_marker(*args, **kwargs):
            assert kwargs["marker_saved"]
            published.set()
            return record_failure(*args, **kwargs)

        patch.setattr(durability, "_record_failure", record_after_marker)
        with ThreadPoolExecutor(max_workers=1) as writer:
            with factory.begin() as session:
                # The reader holds SQL policy while the writer publishes its
                # independent marker and begins the separate policy update.
                run = lock_work_run(session, run_id)
                horizon = run.configuration["limits"]["active_seconds"]
                clock.seconds = horizon - 2
                sampled_at = clock()
                clock.seconds = horizon - remaining
                actual_cutoff = clock()
                pending = writer.submit(_record, factory, artifacts, control)
                assert published.wait(10)

                paused = sync_durability_pause_state(session, run, now=sampled_at)
                assert paused.paused and paused.gate_observed and paused.cutoff_pending
                assert run.active_seconds == 0 and aware(run.active_started_at) == clock.zero
                assert "durability_pause" not in run.configuration
            assert pending.result(timeout=10) is True
        captured = _read(factory, run_id)
        assert captured["seconds"] == horizon - remaining and captured["started"] is None
        assert aware(datetime.fromisoformat(captured["pause"]["started_at"])) == actual_cutoff
        assert captured["authority"] == original and not captured["attempts"]

        clock.seconds = horizon + 1
        reconcile_once(session_factory=factory)
        after = _read(factory, run_id)
        expected = ("running", None) if remaining else ("failed", "active_deadline_exceeded")
        assert (after["status"], after["reason"]) == expected
        assert after["seconds"] == horizon - remaining and not after["invalid"]


def test_failure_checkpoint_and_interval_regressions_are_independent(tmp_path, monkeypatch):
    @settings(max_examples=12, deadline=None)
    @given(admitted_at=st.integers(min_value=-15, max_value=5), observed_at=st.sampled_from([-3, -2, -1.000001, -1, -.999999, 0, 1, 2, 3, 6]))
    @example(admitted_at=-10, observed_at=-2)
    @example(admitted_at=1, observed_at=-1)
    @example(admitted_at=-10, observed_at=-1)
    def exercise(admitted_at, observed_at):
        _anchor_history(tmp_path, monkeypatch, admitted_at=admitted_at, failed_at=0, observed_at=observed_at)

    exercise()
