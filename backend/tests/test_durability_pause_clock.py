"""Durability pauses retain active time, original authority and emergency Stop."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from itertools import permutations
from pathlib import Path
import tempfile
import threading

from hypothesis import given, settings, strategies as st
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from backend.tests.test_api import application, client, command, create, start
from backend.tests.test_orchestration import drain, factory, seed
from round_robin.database import visual_models
from round_robin.database.models import Attempt, Base, BudgetOperation, Event, PolicyBucket, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.operations import durability
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import BudgetDenied, aware, remaining_active
from round_robin.orchestration.controller import advance_run
from round_robin.providers.simulated import SimulatedProvider


class Clock:
    def __init__(self):
        self.start, self.seconds = utcnow(), 0

    def __call__(self):
        return self.start + timedelta(seconds=self.seconds)


def install_clock(patch, clock):
    for module in ("orchestration.admission", "orchestration.budget", "orchestration.controller", "database.services", "dispatcher.service", "operations.durability", "worker.tasks", "orchestration.circuits", "api.events"):
        patch.setattr("round_robin." + module + ".utcnow", clock)
    # Baseline behavior tests reach their assertion without requiring the new
    # helper; the fixed source additionally uses its controlled clock.
    try:
        from round_robin.orchestration import pauses
    except ImportError:
        pass
    else:
        patch.setattr(pauses, "utcnow", clock)


@pytest.fixture
def clock(monkeypatch):
    value = Clock()
    install_clock(monkeypatch, value)
    return value


@pytest.fixture
def controls(factory, tmp_path):
    artifacts, control = tmp_path / "artifacts", tmp_path / "control"
    factory.configure(info={"artifact_directory": artifacts, "durability_control_directory": control})
    return artifacts, control


def admitted(factory):
    run_id = seed(factory)
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        advance_run(session, run)
        version, fence, expiry = run.version, run.execution_fence, run.initial_admission_expires_at
    return run_id, version, fence, expiry


def mark(factory, controls):
    assert durability.mark_failure(factory, "artifact_storage_failed", artifact_directory=controls[0], control_directory=controls[1])


def clear(factory, controls):
    assert durability.storage_check(factory, controls[0], clear=True, control_directory=controls[1])["durability_gate_cleared"]


@contextmanager
def delayed_failure_writers(monkeypatch):
    """Hold each native writer after it samples the clock, before it publishes."""
    original_lock = durability._marker_lock
    writer = threading.local()
    releases = []

    @contextmanager
    def ordered_lock(directory, *, exclusive=True):
        events = getattr(writer, "events", None)
        if events is not None:
            sampled, publish = events
            sampled.set()
            assert publish.wait(10)
        with original_lock(directory, exclusive=exclusive):
            yield

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=3) as pool:
        patch.setattr(durability, "_marker_lock", ordered_lock)

        def sample(factory, controls):
            sampled, publish = threading.Event(), threading.Event()
            releases.append(publish)

            def record():
                writer.events = sampled, publish
                mark(factory, controls)

            future = pool.submit(record)
            assert sampled.wait(10)
            return publish, future

        try:
            yield sample
        finally:
            for publish in releases:
                publish.set()


@pytest.mark.parametrize("store", ["both", "marker_only", "db_only"])
def test_clear_before_first_poll_preserves_601_second_pause(factory, controls, clock, monkeypatch, store):
    run_id, version, fence, expiry = admitted(factory)
    clock.seconds = 10
    with monkeypatch.context() as patch:
        if store == "marker_only":
            patch.setattr(durability, "lock_policies", lambda *a: (_ for _ in ()).throw(SQLAlchemyError("synthetic DB unavailable")))
        elif store == "db_only":
            patch.setattr(durability, "_sync_directory", lambda *a: (_ for _ in ()).throw(OSError("synthetic marker unavailable")))
        mark(factory, controls)
    clock.seconds = 611
    clear(factory, controls)
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        assert run.status == "running" and run.active_started_at is None
        assert remaining_active(run) == 590
        assert (run.version, run.execution_fence, run.initial_admission_expires_at) == (version, fence, expiry)
        assert session.get(BudgetOperation, "finish_" + run_id).status == "held"
        assert session.scalar(select(Attempt)) is None
        from round_robin.orchestration.pauses import sync_durability_pause
        assert sync_durability_pause(session, run) is False
        assert aware(run.active_started_at) == clock()
    registry = {provider: SimulatedProvider(provider) for provider in ("openai", "anthropic", "google")}
    drain(factory, registry)
    with factory() as session:
        assert session.get(Run, run_id).status == "completed"
        assert len(list(session.scalars(select(Attempt)))) == 6
        assert sum(provider.calls for provider in registry.values()) == 6


@pytest.mark.parametrize("db_only", [False, True])
def test_repeated_failure_keeps_original_cutoff_and_run_version(factory, controls, clock, monkeypatch, db_only):
    run_id, version, _, _ = admitted(factory)
    with monkeypatch.context() as patch:
        if db_only:
            patch.setattr(durability, "_sync_directory", lambda *a: (_ for _ in ()).throw(OSError("synthetic marker unavailable")))
        clock.seconds = 10
        mark(factory, controls)
        clock.seconds = 300
        mark(factory, controls)
    clock.seconds = 900
    with factory() as session:
        run = session.get(Run, run_id)
        policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        assert policy.metadata_json["durability_failed_at"] == (clock.start + timedelta(seconds=10)).isoformat()
        assert run.active_seconds == 10 and run.active_started_at is None and run.version == version


@pytest.mark.parametrize("order", list(permutations((95, 109, 120))))
def test_publication_order_only_corrects_the_latest_interval(factory, controls, clock, monkeypatch, order):
    from round_robin.orchestration.pauses import sync_durability_pause

    run_id, version, fence, expiry = admitted(factory)
    clock.seconds = 7.25
    mark(factory, controls)
    clock.seconds = 90
    clear(factory, controls)
    with delayed_failure_writers(monkeypatch) as sample:
        clock.seconds = 95
        writers = {95: sample(factory, controls)}
        clock.seconds = 100
        with factory.begin() as session:
            run = lock_work_run(session, run_id)
            assert sync_durability_pause(session, run) is False
            assert aware(run.active_started_at) == clock()

        for at in (109, 120):
            clock.seconds = at
            writers[at] = sample(factory, controls)

        clock.seconds = 130
        earliest = max(order)
        for at in order:
            publish, completed = writers[at]
            publish.set()
            completed.result(timeout=10)
            earliest = min(earliest, at)
            with factory() as session:
                run = session.get(Run, run_id)
                policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
                cutoff = (clock.start + timedelta(seconds=earliest)).isoformat()
                assert policy.metadata_json["durability_failed_at"] == run.configuration["durability_pause"]["started_at"] == cutoff
                assert run.active_seconds == 7.25 + max(0, earliest - 100)
                assert run.active_started_at is None
                assert (run.version, run.execution_fence, run.initial_admission_expires_at) == (version, fence, expiry)
                assert session.scalar(select(Attempt)) is None

    clock.seconds = 900
    clear(factory, controls)
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        assert sync_durability_pause(session, run) is False
        assert "durability_pause" not in run.configuration
        assert remaining_active(run) == 592.75


@pytest.mark.parametrize("driver", ["advance", "reconcile"])
@pytest.mark.parametrize("earlier", [599, 600])
def test_earlier_published_cutoff_controls_hard_deadline(factory, controls, clock, monkeypatch, driver, earlier):
    run_id, _, _, _ = admitted(factory)
    with delayed_failure_writers(monkeypatch) as sample:
        clock.seconds = earlier
        publish, completed = sample(factory, controls)
        clock.seconds = 601
        mark(factory, controls)
        clock.seconds = 630
        publish.set()
        completed.result(timeout=10)

    if driver == "advance":
        with factory.begin() as session:
            advance_run(session, lock_work_run(session, run_id))
    else:
        from round_robin.dispatcher.service import reconcile_once
        reconcile_once(session_factory=factory)

    with factory() as session:
        run = session.get(Run, run_id)
        expected = ("running", None) if earlier < 600 else ("failed", "active_deadline_exceeded")
        assert (run.status, run.stop_reason) == expected
        assert run.active_seconds == earlier and run.active_started_at is None
        assert session.scalar(select(Attempt)) is None


@pytest.mark.parametrize("driver", ["advance", "reconcile", "receipt", "finalize"])
@pytest.mark.parametrize("earlier", [599, 600])
def test_pending_earlier_anchor_defers_irreversible_work(factory, controls, clock, monkeypatch, driver, earlier):
    from round_robin.dispatcher.service import reconcile_once
    from round_robin.orchestration.admission import ReceiptCutoffPending, check_eligible
    from round_robin.orchestration.controller import finalize_run

    run_id, version, fence, _ = admitted(factory)
    publishing, allow_publication = threading.Event(), threading.Event()
    replace = durability.os.replace

    def delay_earlier_marker(source, destination):
        destination = Path(destination)
        if destination.parent == controls[1] and destination.name.startswith("failure_"):
            publishing.set()
            assert allow_publication.wait(10)
        return replace(source, destination)

    def progress():
        if driver == "reconcile":
            reconcile_once(session_factory=factory)
        else:
            with factory() as session, ExitStack() as receipt_commit, session.begin():
                run = lock_work_run(session, run_id)
                if driver == "advance":
                    advance_run(session, run)
                elif driver == "receipt":
                    return check_eligible(session, run, receipt_commit=receipt_commit, receipt_clock=clock)
                else:
                    finalize_run(session, run, reason="finish_time_reserve")

    with delayed_failure_writers(monkeypatch) as sample:
        clock.seconds = earlier
        publish, completed = sample(factory, controls)
        clock.seconds = 601
        mark(factory, controls)
        clock.seconds = 630
        with monkeypatch.context() as injection:
            injection.setattr(durability.os, "replace", delay_earlier_marker)
            try:
                publish.set()
                assert publishing.wait(10)
                if driver == "receipt":
                    with pytest.raises(ReceiptCutoffPending):
                        progress()
                elif driver == "finalize":
                    with pytest.raises(BudgetDenied, match="^durability_compromised$"):
                        progress()
                else:
                    progress()
                with factory() as session:
                    run = session.get(Run, run_id)
                    assert (run.status, run.active_seconds, run.active_started_at) == ("running", 601, None)
                    assert (run.version, run.execution_fence, run.report_version) == (version, fence, 0)
            finally:
                allow_publication.set()
            completed.result(timeout=10)

    if driver == "receipt" and earlier == 600:
        with pytest.raises(BudgetDenied, match="^active_deadline_exceeded$"):
            progress()
    elif driver == "receipt":
        assert progress() == clock()
    else:
        progress()

    with factory() as session:
        run = session.get(Run, run_id)
        if driver == "finalize":
            expected = ("failed", "finish_time_reserve")
        elif driver != "receipt" and earlier == 600:
            expected = ("failed", "active_deadline_exceeded")
        else:
            expected = ("running", None)
        assert (run.status, run.stop_reason) == expected
        assert run.active_seconds == earlier and run.active_started_at is None


@pytest.mark.parametrize("phase", ["sampling", "database_fallback"])
def test_pending_timestamp_is_observable_until_an_anchor_is_durable(factory, controls, clock, monkeypatch, phase):
    run_id, _, _, _ = admitted(factory)
    sampled, resume = threading.Event(), threading.Event()
    current_time, marker_lock, record = durability.utcnow, durability._marker_lock, durability._record_failure

    def is_earlier_writer():
        return threading.current_thread().name.startswith("earlier-failure")

    def wait_for_progress():
        sampled.set()
        assert resume.wait(10)

    def clock_at_publication():
        instant = current_time()
        if is_earlier_writer() and not sampled.is_set():
            wait_for_progress()
        return instant

    @contextmanager
    def marker_lock_for_later_writer(directory, **kwargs):
        if is_earlier_writer():
            raise OSError("synthetic main marker lock unavailable")
        with marker_lock(directory, **kwargs):
            yield

    def delayed_database_record(*args, **kwargs):
        if is_earlier_writer():
            wait_for_progress()
        return record(*args, **kwargs)

    if phase == "sampling":
        monkeypatch.setattr(durability, "utcnow", clock_at_publication)
    else:
        monkeypatch.setattr(durability, "_marker_lock", marker_lock_for_later_writer)
        monkeypatch.setattr(durability, "_record_failure", delayed_database_record)
    clock.seconds = 599
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="earlier-failure") as writer:
        earlier = writer.submit(mark, factory, controls)
        try:
            assert sampled.wait(10)
            clock.seconds = 601
            mark(factory, controls)
            clock.seconds = 630
            with factory.begin() as session:
                advance_run(session, lock_work_run(session, run_id))
            with factory() as session:
                run = session.get(Run, run_id)
                assert (run.status, run.active_seconds, run.report_version) == ("running", 601, 0)
        finally:
            resume.set()
        earlier.result(timeout=10)

    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.active_seconds, run.report_version) == ("running", 599, 0)


@pytest.mark.parametrize("stop_before_publication", [False, True])
def test_native_read_and_stop_use_earlier_marker_before_its_policy_commit(client, application, clock, monkeypatch, stop_before_publication):
    run_id = start(client, create(client)).json()["id"]
    factory = application.state.session_factory
    settings = application.state.settings
    controls = settings.artifact_directory, settings.durability_control_directory
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        advance_run(session, run)
        version, fence = run.version, run.execution_fence

    marker_visible, record_allowed = threading.Event(), threading.Event()
    original_record = durability._record_failure
    earlier = clock.start + timedelta(seconds=9)

    def delayed_record(*args, **kwargs):
        if kwargs["failed_at"] == earlier:
            marker_visible.set()
            assert record_allowed.wait(10)
        return original_record(*args, **kwargs)

    monkeypatch.setattr(durability, "_record_failure", delayed_record)
    body = command(expected_run_version=version)
    with delayed_failure_writers(monkeypatch) as sample:
        clock.seconds = 9
        publish, completed = sample(factory, controls)
        clock.seconds = 20
        mark(factory, controls)
        clock.seconds = 30
        try:
            if stop_before_publication:
                stopped = client.post(f"/api/runs/{run_id}/cancel", json=body)
                assert stopped.status_code == 200 and stopped.json()["active_seconds"] == 20
            publish.set()
            assert marker_visible.wait(10)
            with factory() as session:
                assert session.get(Run, run_id).active_seconds == 20
                policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
                assert policy.metadata_json["durability_failed_at"] == (clock.start + timedelta(seconds=20)).isoformat()
            view = client.get(f"/api/runs/{run_id}")
            snapshot = client.get(f"/api/runs/{run_id}/snapshot")
            assert view.status_code == snapshot.status_code == 200
            assert view.json()["active_seconds"] == snapshot.json()["run"]["active_seconds"] == 9
            assert view.json()["remaining_limits"]["active_seconds"] == 591
            with factory() as session:
                assert session.get(Run, run_id).active_seconds == 20

            if not stop_before_publication:
                stopped = client.post(f"/api/runs/{run_id}/cancel", json=body)
                assert stopped.status_code == 200 and stopped.json()["active_seconds"] == 9
                assert client.post(f"/api/runs/{run_id}/cancel", json=body).json() == stopped.json()
            from round_robin.dispatcher.service import reconcile_once
            reconcile_once(session_factory=factory)
            with factory() as session:
                run = session.get(Run, run_id)
                assert (run.status, run.active_seconds, run.execution_fence) == ("cancelled", 9, fence + 1)
                assert run.report_version == 1 and session.scalar(select(Attempt)) is None
                publication = session.scalar(select(Event).where(Event.run_id == run_id, Event.event_type == "report.published"))
                assert publication.payload["active_seconds"] == 9
        finally:
            record_allowed.set()
        completed.result(timeout=10)


@pytest.mark.parametrize("checkpoint", ["legacy", "malformed", "inconsistent"])
def test_pause_without_a_reliable_interval_retains_counted_seconds(factory, controls, clock, monkeypatch, checkpoint):
    run_id, _, _, _ = admitted(factory)
    with delayed_failure_writers(monkeypatch) as sample:
        clock.seconds = 9
        earliest, earliest_done = sample(factory, controls)
        clock.seconds = 19
        middle, middle_done = sample(factory, controls)
        clock.seconds = 20
        mark(factory, controls)
        with factory.begin() as session:
            run = lock_work_run(session, run_id)
            pause = {"started_at": clock().isoformat(), "saved_field": "retained"}
            if checkpoint != "legacy":
                pause["active_interval_started_at"] = clock.start.isoformat()
                pause["prior_active_seconds"] = "unreadable" if checkpoint == "malformed" else 1
            run.configuration = {**run.configuration, "durability_pause": pause}
        clock.seconds = 30
        middle.set()
        middle_done.result(timeout=10)
        earliest.set()
        earliest_done.result(timeout=10)

    with factory() as session:
        run = session.get(Run, run_id)
        assert run.configuration["durability_pause"] == {
            "started_at": (clock.start + timedelta(seconds=9)).isoformat(), "saved_field": "retained",
        }
        assert run.active_seconds == 20 and run.active_started_at is None


def test_clock_tolerance_does_not_refund_a_frozen_interval(factory, controls, clock):
    from round_robin.orchestration.pauses import effective_active_elapsed

    run_id, _, _, _ = admitted(factory)
    clock.seconds = 10
    mark(factory, controls)
    anchor = clock().isoformat()
    clock.seconds = 9
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        assert effective_active_elapsed(session, run) == 10
        advance_run(session, run)
        assert run.active_seconds == 10 and run.configuration["durability_pause"]["started_at"] == anchor
        assert not run.configuration.get("active_clock_invalid")


@pytest.mark.parametrize("store", ["both", "marker_only", "db_only"])
def test_clear_clock_within_tolerance_does_not_move_failure_anchor(factory, controls, clock, monkeypatch, store):
    from round_robin.orchestration.pauses import sync_durability_pause

    run_id, _, _, _ = admitted(factory)
    clock.seconds = 10
    anchor = clock().isoformat()
    with monkeypatch.context() as patch:
        if store == "marker_only":
            patch.setattr(durability, "lock_policies", lambda *a: (_ for _ in ()).throw(SQLAlchemyError("synthetic DB unavailable")))
        elif store == "db_only":
            patch.setattr(durability, "_sync_directory", lambda *a: (_ for _ in ()).throw(OSError("synthetic marker unavailable")))
        mark(factory, controls)
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        assert sync_durability_pause(session, run) is True
        assert run.active_seconds == 10 and run.configuration["durability_pause"]["started_at"] == anchor

    clock.seconds = 9
    clear(factory, controls)
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        deployment = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        assert deployment.metadata_json["durability_failed_at"] == anchor
        assert run.active_seconds == 10 and run.configuration["durability_pause"]["started_at"] == anchor
        assert sync_durability_pause(session, run) is False
        assert remaining_active(run) == 590


def test_earlier_published_cutoff_does_not_revive_an_invalid_clock(factory, controls, clock, monkeypatch):
    from round_robin.orchestration.pauses import sync_durability_pause

    run_id, _, _, _ = admitted(factory)
    with delayed_failure_writers(monkeypatch) as sample:
        clock.seconds = 9
        publish, completed = sample(factory, controls)
        clock.seconds = 20
        mark(factory, controls)
        clock.seconds = 18
        with factory.begin() as session:
            run = lock_work_run(session, run_id)
            assert sync_durability_pause(session, run) is True
            assert run.configuration["active_clock_invalid"] is True
        clock.seconds = 30
        publish.set()
        completed.result(timeout=10)

    clock.seconds = 900
    clear(factory, controls)
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        assert sync_durability_pause(session, run) is False
        assert run.active_seconds == 20 and run.active_started_at is None
        with pytest.raises(BudgetDenied, match="clock_regression"):
            remaining_active(run)


def test_marker_only_owner_read_snapshot_and_stop_before_poll(client, application, clock, monkeypatch):
    accepted = start(client, create(client)).json()
    factory = application.state.session_factory
    with factory.begin() as session:
        run = lock_work_run(session, accepted["id"])
        advance_run(session, run)
        version, fence = run.version, run.execution_fence
    clock.seconds = 10
    with monkeypatch.context() as patch:
        patch.setattr(durability, "lock_policies", lambda *a: (_ for _ in ()).throw(SQLAlchemyError("synthetic DB unavailable")))
        assert durability.mark_failure(factory, "artifact_storage_failed", artifact_directory=application.state.settings.artifact_directory)
    clock.seconds = 100
    read = client.get(f"/api/runs/{accepted['id']}")
    snap = client.get(f"/api/runs/{accepted['id']}/snapshot")
    assert read.status_code == snap.status_code == 200
    assert read.json()["active_seconds"] == 10
    assert read.json()["remaining_limits"]["active_seconds"] == 590
    assert snap.json()["run"]["active_seconds"] == 10
    with factory() as session:
        run = session.get(Run, accepted["id"])
        assert run.active_seconds == 0 and run.active_started_at is not None
        assert (run.version, run.execution_fence) == (version, fence)
    body = command(expected_run_version=version)
    stopped = client.post(f"/api/runs/{accepted['id']}/cancel", json=body)
    assert stopped.status_code == 200 and stopped.json()["status"] == "cancel_requested"
    assert client.post(f"/api/runs/{accepted['id']}/cancel", json=body).json() == stopped.json()
    from round_robin.dispatcher.service import reconcile_once
    reconcile_once(session_factory=factory)
    with factory() as session:
        run = session.get(Run, accepted["id"])
        assert run.status == "cancelled" and run.active_seconds == 10 and run.active_started_at is None
        assert run.execution_fence > fence and session.scalar(select(Attempt)) is None


def test_live_pause_waits_for_deployment_and_owner_unlock(factory, controls, clock):
    run_id, _, _, _ = admitted(factory)
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        run.configuration = {**run.configuration, "mode": "live"}
        for policy in lock_policies(session, run.owner_id):
            policy.spending_locked = False
    clock.seconds = 10
    mark(factory, controls)
    clock.seconds = 900
    clear(factory, controls)
    from round_robin.orchestration.pauses import sync_durability_pause
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        assert sync_durability_pause(session, run) is True
        assert run.active_started_at is None and remaining_active(run) == 590
        deployment, owner = lock_policies(session, run.owner_id)
        deployment.spending_locked = False
        owner.spending_locked = True
    clock.seconds = 1200
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        assert sync_durability_pause(session, run) is True
        _, owner = lock_policies(session, run.owner_id)
        owner.spending_locked = False
    clock.seconds = 1500
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        assert sync_durability_pause(session, run) is False
        assert remaining_active(run) == 590 and aware(run.active_started_at) == clock()


@pytest.mark.parametrize("flag", ["dispatch_locked", "restore_quarantine", "draining"])
def test_prior_controls_survive_storage_recovery(factory, controls, clock, flag):
    run_id, _, _, _ = admitted(factory)
    with factory.begin() as session:
        deployment, _ = lock_policies(session, "owner_test")
        deployment.metadata_json = {**deployment.metadata_json, flag: True}
    clock.seconds = 10
    mark(factory, controls)
    clock.seconds = 900
    if flag == "restore_quarantine":
        with pytest.raises(ValueError, match="restoration quarantine"):
            clear(factory, controls)
    else:
        clear(factory, controls)
    from round_robin.orchestration.pauses import sync_durability_pause
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        deployment, _ = lock_policies(session, run.owner_id)
        assert deployment.metadata_json[flag] is True
        assert sync_durability_pause(session, run) is (flag != "draining")
        assert remaining_active(run) == 590


@pytest.mark.parametrize("resumption", [False, True])
def test_pause_does_not_extend_original_queue_ticket(factory, controls, clock, resumption):
    run_id = seed(factory)
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        run.initial_admission_expires_at = clock() + timedelta(minutes=30)
        if resumption:
            advance_run(session, run)
            run.active_started_at = None
            run.status = "queued"
            run.resumption_expires_at = clock() + timedelta(minutes=30)
        expiry = run.resumption_expires_at if resumption else run.initial_admission_expires_at
    clock.seconds = 10
    mark(factory, controls)
    clock.seconds = 1910
    clear(factory, controls)
    from round_robin.orchestration.pauses import sync_durability_pause
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        assert sync_durability_pause(session, run) is False
        assert aware(run.resumption_expires_at if resumption else run.initial_admission_expires_at) == aware(expiry)
        advance_run(session, run)
        assert run.status == "failed" and run.stop_reason == ("resumption_expired" if resumption else "admission_expired")


def test_pre_fault_expired_active_deadline_gets_no_credit(factory, controls, clock):
    run_id, _, _, _ = admitted(factory)
    clock.seconds = 601
    mark(factory, controls)
    clock.seconds = 1900
    clear(factory, controls)
    from round_robin.orchestration.pauses import sync_durability_pause
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        assert run.active_seconds == 601 and remaining_active(run) == -1
        assert sync_durability_pause(session, run) is False
        advance_run(session, run)
        assert run.status == "failed" and run.stop_reason == "active_deadline_exceeded"


@pytest.mark.parametrize("driver", ["advance", "reconcile"])
@pytest.mark.parametrize("expired_at", [600, 601])
def test_deadline_reached_before_fault_still_finishes_while_gate_is_closed(factory, controls, clock, driver, expired_at):
    run_id, _, _, _ = admitted(factory)
    clock.seconds = expired_at
    mark(factory, controls)
    clock.seconds = 900
    if driver == "advance":
        with factory.begin() as session:
            advance_run(session, lock_work_run(session, run_id))
    else:
        from round_robin.dispatcher.service import reconcile_once
        reconcile_once(session_factory=factory)
    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stop_reason) == ("failed", "active_deadline_exceeded")
        assert run.active_seconds == expired_at and run.active_started_at is None
        assert session.scalar(select(Attempt)) is None
        assert all(step.status == "skipped" for step in session.scalars(select(Step).where(Step.run_id == run_id)))
        policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        assert policy.spending_locked and policy.metadata_json["durability_compromised"]
        assert durability.marker_pending(session=session)


@pytest.mark.parametrize("cleared", [False, True])
def test_clock_regression_during_frozen_pause_cannot_restart_execution(factory, controls, clock, cleared):
    run_id, _, _, _ = admitted(factory)
    clock.seconds = 10
    mark(factory, controls)
    if cleared:
        clock.seconds = 20
        clear(factory, controls)
    clock.seconds = 5
    from round_robin.orchestration.pauses import effective_active_elapsed, sync_durability_pause
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        with pytest.raises(BudgetDenied, match="clock_regression"):
            effective_active_elapsed(session, run)
        sync_durability_pause(session, run)
        assert run.configuration["active_clock_invalid"] is True
        assert run.active_seconds == 10 and run.active_started_at is None
        advance_run(session, run)
        assert (run.status, run.stop_reason) == ("failed", "clock_regression")
        assert session.scalar(select(Attempt)) is None


def test_bad_run_cannot_rollback_global_gate_or_healthy_clock(factory, controls, clock):
    run_id, _, _, _ = admitted(factory)
    bad_id = seed(factory, suffix="corrupt")
    with factory.begin() as session:
        session.execute(text("UPDATE runs SET configuration = :raw WHERE id = :id"), {"raw": "{PRIVATE_UNREADABLE", "id": bad_id})
    clock.seconds = 10
    mark(factory, controls)
    with factory() as session:
        run = session.get(Run, run_id)
        policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        assert policy.metadata_json["durability_compromised"] and policy.spending_locked
        assert run.active_seconds == 10 and run.active_started_at is None
    clock.seconds = 900
    clear(factory, controls)
    with factory() as session:
        policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        assert policy.metadata_json["durability_compromised"] is False
        assert session.get(Run, run_id).active_seconds == 10


@pytest.mark.parametrize("raw", ["{broken", '["wrong"]', '{"code":"artifact_storage_failed","timestamp":"invalid"}'])
def test_malformed_marker_blocks_without_retroactive_clock_credit(factory, controls, clock, raw):
    run_id, _, _, _ = admitted(factory)
    controls[1].mkdir()
    (controls[1] / "failure_malformed.json").write_text(raw)
    clock.seconds = 100
    from round_robin.orchestration.pauses import sync_durability_pause
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        assert sync_durability_pause(session, run) is True
        assert run.active_seconds == 100 and run.active_started_at is None
    with pytest.raises((ValueError, TypeError)):
        clear(factory, controls)


def test_clock_regression_is_not_repaired_by_pause(factory, controls, clock):
    run_id, _, _, _ = admitted(factory)
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        run.active_seconds, run.active_started_at = 17.25, clock() + timedelta(hours=1)
    clock.seconds = 10
    mark(factory, controls)
    clock.seconds = 900
    clear(factory, controls)
    from round_robin.orchestration.pauses import sync_durability_pause
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        assert sync_durability_pause(session, run) is False
        assert run.active_seconds == 17.25 and run.active_started_at is None
        assert run.configuration["active_clock_invalid"] is True
        with pytest.raises(BudgetDenied, match="clock_regression"):
            remaining_active(run)


def test_pause_never_extends_original_executor_lease_or_frozen_expiry(factory, controls, clock):
    run_id, _, _, _ = admitted(factory)
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        expiry = (clock() + timedelta(seconds=100)).isoformat()
        run.configuration = {**run.configuration, "expires_at": expiry}
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id))
    class ExpiredResponse(SimulatedProvider):
        def generate(self, request):
            clock.seconds = 10
            mark(factory, controls)
            with factory() as session:
                assert aware(session.get(Step, step_id).lease_expires_at) == clock.start + timedelta(seconds=150)
            clock.seconds = 900
            clear(factory, controls)
            from round_robin.orchestration.pauses import sync_durability_pause
            with factory.begin() as session:
                run = lock_work_run(session, run_id)
                assert sync_durability_pause(session, run) is False
                assert run.configuration["expires_at"] == expiry
                assert aware(session.get(Step, step_id).lease_expires_at) == clock.start + timedelta(seconds=150)
            return super().generate(request)
    provider = ExpiredResponse("openai")
    from round_robin.worker.tasks import execute_step
    assert execute_step(step_id, session_factory=factory, adapter_registry={"openai": provider})["status"] == "late_result_fenced"
    assert execute_step(step_id, session_factory=factory, adapter_registry={"openai": provider})["status"] == "settled"
    with factory() as session:
        attempt = session.scalar(select(Attempt).where(Attempt.run_id == run_id))
        assert session.get(Step, step_id).result_json is None
        assert attempt.completed_at and attempt.response_json["content_discarded"]
        assert len(list(session.scalars(select(Attempt)))) == provider.calls == 1


def test_recorded_marker_cannot_clear_then_reclose_as_the_same_old_fault(factory, controls, clock, monkeypatch):
    admitted(factory)
    entered, release = threading.Event(), threading.Event()
    completed, errors = [], []
    original_record = durability._record_failure
    def record(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        return original_record(*args, **kwargs)
    monkeypatch.setattr(durability, "_record_failure", record)
    def recording():
        try:
            mark(factory, controls)
            completed.append("fault")
        except BaseException as error:
            errors.append(error)
    def clearing():
        try:
            clear(factory, controls)
            completed.append("clear")
        except BaseException as error:
            errors.append(error)
    recorder = threading.Thread(target=recording)
    clearer = threading.Thread(target=clearing)
    try:
        recorder.start()
        assert entered.wait(3)
        clearer.start()
        clearer.join(.1)
        assert clearer.is_alive()
        release.set()
        recorder.join(4)
        clearer.join(4)
    finally:
        release.set()
        recorder.join(4)
        if clearer.ident:
            clearer.join(4)
    assert not recorder.is_alive() and not clearer.is_alive() and not errors
    assert completed == ["fault", "clear"]
    with factory() as session:
        deployment = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        assert deployment.metadata_json["durability_compromised"] is False
    assert not durability.marker_pending(controls[0], control_directory=controls[1])


def test_db_only_new_fault_waits_for_clear_and_remains_pending(factory, controls, clock, monkeypatch):
    admitted(factory)
    entered, release = threading.Event(), threading.Event()
    completed, errors = [], []
    original_usage, original_sync = durability.shutil.disk_usage, durability._sync_directory
    def disk_usage(path):
        if threading.current_thread().name == "storage-clear":
            entered.set()
            assert release.wait(3)
        return original_usage(path)
    def sync(path):
        if threading.current_thread().name == "new-fault":
            raise OSError("synthetic marker storage unavailable")
        return original_sync(path)
    monkeypatch.setattr(durability.shutil, "disk_usage", disk_usage)
    monkeypatch.setattr(durability, "_sync_directory", sync)
    def clearing():
        try:
            clear(factory, controls)
            completed.append("clear")
        except BaseException as error:
            errors.append(error)
    def failing():
        try:
            mark(factory, controls)
            completed.append("fault")
        except BaseException as error:
            errors.append(error)
    clearer = threading.Thread(target=clearing, name="storage-clear")
    recorder = threading.Thread(target=failing, name="new-fault")
    try:
        clearer.start()
        assert entered.wait(3)
        recorder.start()
        recorder.join(.1)
        assert recorder.is_alive()
        release.set()
        clearer.join(4)
        recorder.join(4)
    finally:
        release.set()
        clearer.join(4)
        if recorder.ident:
            recorder.join(4)
    assert not clearer.is_alive() and not recorder.is_alive() and not errors
    assert completed == ["clear", "fault"]
    with factory() as session:
        deployment = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        assert deployment.metadata_json["durability_compromised"] is True


@settings(max_examples=10, deadline=None)
@given(st.lists(st.tuples(st.integers(1, 12), st.integers(601, 1900), st.booleans()), min_size=2, max_size=3))
def test_repeated_pause_schedules_preserve_exact_active_allowance(schedule):
    from round_robin.orchestration.pauses import sync_durability_pause
    with tempfile.TemporaryDirectory(prefix="rr-durability-clock-") as directory, pytest.MonkeyPatch.context() as patch:
        clock = Clock()
        install_clock(patch, clock)
        root = Path(directory)
        engine = create_engine(f"sqlite:///{root / 'clock.sqlite'}")
        Base.metadata.create_all(engine)
        factory = sessionmaker(engine, expire_on_commit=False, info={"artifact_directory": root / "artifacts", "durability_control_directory": root / "control"})
        controls = root / "artifacts", root / "control"
        try:
            run_id, _, _, _ = admitted(factory)
            expected = 0
            for active, outage, observe in schedule:
                clock.seconds += active
                expected += active
                mark(factory, controls)
                clock.seconds += outage
                if observe:
                    with factory.begin() as session:
                        assert sync_durability_pause(session, lock_work_run(session, run_id)) is True
                clear(factory, controls)
                with factory.begin() as session:
                    run = lock_work_run(session, run_id)
                    assert run.active_seconds == expected and remaining_active(run) == 600 - expected
                    assert sync_durability_pause(session, run) is False
            drain(factory)
            with factory() as session:
                run = session.get(Run, run_id)
                assert run.status == "completed" and run.active_seconds == expected
                assert len(list(session.scalars(select(Attempt)))) == 6
        finally:
            engine.dispose()
