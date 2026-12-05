"""Order disposable paid authorization fixtures against a real marker writer."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from threading import Event as ThreadEvent

import pytest
from sqlalchemy import select

from backend.tests.test_image_provider import image_configuration
from backend.tests.test_image_worker import FakeImageAdapter, image_factory, seed_image
from backend.tests.test_research_service import PageFixture, SearchFixture, research_run
from round_robin.database.models import BudgetOperation, Event, Outbox, Run, utcnow
from round_robin.database.visual_models import DesignOperation, DesignSession
from round_robin.operations import durability
from round_robin.ops import set_policy_flag
from round_robin.orchestration import budget
from round_robin.orchestration.admission import lock_work_run
from round_robin.research import service
from round_robin.worker import image_tasks


@pytest.fixture
def marker_writer(tmp_path, monkeypatch):
    artifacts, control = tmp_path / "artifacts", tmp_path / "control"
    record_failure = durability._record_failure
    published = ThreadEvent()

    def note_publication(factory, code, *, directory, failed_at, marker_saved):
        assert directory == control and marker_saved
        published.set()
        return record_failure(factory, code, directory=directory, failed_at=failed_at, marker_saved=marker_saved)

    monkeypatch.setattr(durability, "_record_failure", note_publication)

    @contextmanager
    def start(factory):
        factory.configure(info={"artifact_directory": artifacts, "durability_control_directory": control})
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = []

            def publish():
                if pending:
                    return
                pending.append(pool.submit(durability.mark_failure, factory, "artifact_storage_failed",
                                           artifact_directory=artifacts, control_directory=control))
                assert published.wait(5)
                assert durability.marker_pending(artifacts, control_directory=control)

            yield artifacts, publish
            assert [writer.result(timeout=5) for writer in pending] == [True]

    return start


def test_image_gate_published_after_budget_and_storage_preparation(
    image_factory, image_configuration, marker_writer, monkeypatch,
):
    design_id, operation_id = seed_image(image_factory, image_configuration)
    adapter = FakeImageAdapter("openai", image_configuration, image_factory)
    request_hash = image_tasks.request_hash
    with marker_writer(image_factory) as (artifacts, publish):
        def hash_after_marker(packet):
            value = request_hash(packet)
            publish()
            return value

        monkeypatch.setattr(image_tasks, "request_hash", hash_after_marker)
        result = image_tasks.execute_image_operation(
            operation_id, session_factory=image_factory, provider_registry={"openai": adapter}, artifact_directory=artifacts,
        )

    assert result == {"status": "blocked"}
    assert adapter.calls == 0
    with image_factory() as session:
        design = session.get(DesignSession, design_id)
        assert not design.state["paid_admitted"] and design.state["request_count"] == 0
        assert list(session.scalars(select(BudgetOperation))) == []
        assert session.get(DesignOperation, f"imagestorage_{operation_id}") is None


@pytest.mark.parametrize("cutoff", [
    "healthy",
    "pending_cutoff",
    "observer_conflict",
    "main_lock_before_delivery",
    "main_lock_during_budget",
    "main_lock_after_reservation",
])
def test_image_authorization_waits_for_first_cutoff(
    image_factory, image_configuration, tmp_path, monkeypatch, cutoff,
):
    artifacts, control = tmp_path / "artifacts", tmp_path / "control"
    image_factory.configure(info={"artifact_directory": artifacts, "durability_control_directory": control})
    design_id, operation_id = seed_image(image_factory, image_configuration)
    adapter = FakeImageAdapter("openai", image_configuration, image_factory)
    now = utcnow()
    monkeypatch.setattr(image_tasks, "utcnow", lambda: now)
    delivered = []
    assert image_tasks.dispatch_pending_image_operations(session_factory=image_factory, sender=delivered.append) == 1
    assert delivered == [operation_id]
    main_lock = durability._marker_lock
    request_hash = image_tasks.request_hash
    request_allowance = image_tasks._request_allowance
    writer_holds_main_lock = cutoff.startswith("main_lock_")
    has_writer = cutoff == "pending_cutoff" or writer_holds_main_lock
    sampled, release = ThreadEvent(), ThreadEvent()

    def execute():
        return image_tasks.execute_image_operation(
            operation_id, session_factory=image_factory, provider_registry={"openai": adapter},
            artifact_directory=artifacts,
        )

    @contextmanager
    def wait_to_publish(directory, **kwargs):
        if directory == control and cutoff == "pending_cutoff":
            sampled.set()
            assert release.wait(5)
        with main_lock(directory, **kwargs):
            if directory == control and writer_holds_main_lock:
                sampled.set()
                assert release.wait(5)
            yield

    monkeypatch.setattr(durability, "_marker_lock", wait_to_publish)
    with ThreadPoolExecutor(max_workers=1) as pool, ExitStack() as observer:
        writers = []
        if cutoff == "observer_conflict":
            # A cleared control directory can retain this lock file even when
            # no writer or marker remains. Hold it as an ordinary observer.
            control.mkdir(exist_ok=True)
            (control / ".publishing").touch()
            observer.enter_context(durability._marker_publication_lock(control, observing=True))
            assert not durability.marker_pending(artifacts, control_directory=control)

        def start_writer():
            if not writers:
                writers.append(pool.submit(
                    durability.mark_failure, image_factory, "artifact_storage_failed",
                    artifact_directory=artifacts, control_directory=control,
                ))
                assert sampled.wait(5)
                assert durability.marker_cutoff_snapshot(control) == (writer_holds_main_lock, [], True)

        def allowance_at_cutoff(*args, **kwargs):
            value = request_allowance(*args, **kwargs)
            if cutoff == "main_lock_during_budget":
                start_writer()
            return value

        def hash_at_cutoff(packet):
            value = request_hash(packet)
            if cutoff in {"pending_cutoff", "main_lock_after_reservation"}:
                start_writer()
            return value

        monkeypatch.setattr(image_tasks, "_request_allowance", allowance_at_cutoff)
        monkeypatch.setattr(image_tasks, "request_hash", hash_at_cutoff)
        try:
            if cutoff == "main_lock_before_delivery":
                start_writer()
            result = execute()
            if cutoff != "healthy":
                assert result == {"status": "dispatch_paused"} and adapter.calls == 0
                with image_factory() as session:
                    design = session.get(DesignSession, design_id)
                    operation = session.get(DesignOperation, operation_id)
                    assert not design.state["paid_admitted"] and design.state["request_count"] == 0
                    assert list(session.scalars(select(BudgetOperation))) == []
                    assert session.get(DesignOperation, f"imagestorage_{operation_id}") is None
                    assert operation.payload["status"] == "queued"
                    assert operation.payload["dispatch_status"] == "pending"
                    assert operation.payload["published_at"] is None
                    assert operation.payload["due_at"] == (now + timedelta(seconds=2)).isoformat()
                    assert operation.payload.get("lease_owner") is None
        finally:
            release.set()
        assert [writer.result(timeout=5) for writer in writers] == ([True] if has_writer else [])

    if has_writer:
        assert durability.storage_check(
            image_factory, artifacts, clear=True, control_directory=control,
        )["durability_gate_cleared"]
        set_policy_flag(image_factory, name="spending_locked", value=False)
    if cutoff != "healthy":
        assert image_tasks.dispatch_pending_image_operations(session_factory=image_factory, sender=delivered.append) == 0
        now += timedelta(seconds=2)
        assert image_tasks.dispatch_pending_image_operations(session_factory=image_factory, sender=delivered.append) == 1
        assert delivered == [operation_id, operation_id]
        result = execute()

    assert result == {"status": "persisted"}
    assert execute() == {"status": "already_authorized_or_settled"} and adapter.calls == 1
    with image_factory() as session:
        design = session.get(DesignSession, design_id)
        assert design.state["paid_admitted"] and design.state["request_count"] == 1
        assert session.get(BudgetOperation, operation_id) is not None
        assert session.get(DesignOperation, operation_id).payload["status"] == "completed"


def test_search_gate_published_after_budget_and_event_preparation(research_run, marker_writer, monkeypatch):
    with research_run.begin() as session:
        assert service.schedule_research(session, session.get(Run, "run_local"))

    append_event = service.append_event
    search, pages = SearchFixture(), PageFixture()
    with marker_writer(research_run) as (_, publish):
        def append_after_marker(session, run, event_type, payload):
            result = append_event(session, run, event_type, payload)
            if event_type == "research.query_authorized":
                publish()
            return result

        monkeypatch.setattr(service, "append_event", append_after_marker)
        assert not service.execute_research(
            "run_local", session_factory=research_run, search=search, transport=pages,
            resolver=lambda _: ["93.184.216.34"],
        )

    assert search.queries == [] and pages.calls == 0
    with research_run() as session:
        run = session.get(Run, "run_local")
        assert run.configuration["research_state"] == "pending"
        assert run.configuration["research_lease_id"] is None
        assert run.configuration["research_operation_ids"] == []
        assert run.configuration["research_summary"]["queries"] == 0
        assert list(session.scalars(select(BudgetOperation).where(BudgetOperation.kind == "public_search"))) == []
        assert session.scalar(select(Event).where(Event.event_type == "research.query_authorized")) is None


def test_unstarted_search_reserve_waits_for_first_sampled_outage(research_run, tmp_path, monkeypatch):
    _check_unstarted_search_during_first_outage(research_run, tmp_path, monkeypatch, reconcile=False)


def test_reconciled_search_reserve_waits_for_first_sampled_outage(research_run, tmp_path, monkeypatch):
    _check_unstarted_search_during_first_outage(research_run, tmp_path, monkeypatch, reconcile=True)


def _check_unstarted_search_during_first_outage(research_run, tmp_path, monkeypatch, *, reconcile):
    artifacts, control = tmp_path / "artifacts", tmp_path / "control"
    research_run.configure(info={"artifact_directory": artifacts, "durability_control_directory": control})
    origin = utcnow()
    now = origin + timedelta(seconds=5)

    def clock():
        return now

    monkeypatch.setattr(budget, "utcnow", clock)
    monkeypatch.setattr(durability, "utcnow", clock)
    with research_run.begin() as session:
        run = session.get(Run, "run_local")
        run.active_started_at, run.active_seconds = origin, 375
        assert service.schedule_research(session, run)
        if not reconcile:
            session.flush()
            published = session.scalar(select(Outbox).where(Outbox.kind == "research"))
            published.status, published.published_at = "published", origin

    main_lock = durability._marker_lock
    sampled, release = ThreadEvent(), ThreadEvent()

    @contextmanager
    def wait_before_main_lock(directory, **kwargs):
        if directory == control:
            sampled.set()
            assert release.wait(5)
        with main_lock(directory, **kwargs):
            yield

    monkeypatch.setattr(durability, "_marker_lock", wait_before_main_lock)
    search, pages = SearchFixture(), PageFixture()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(durability.mark_failure, research_run, "artifact_storage_failed",
                              artifact_directory=artifacts, control_directory=control)
        try:
            assert sampled.wait(5)
            now = origin + timedelta(seconds=15)
            assert not durability.marker_pending(artifacts, control_directory=control)
            for _ in range(2):
                if reconcile:
                    with research_run.begin() as session:
                        run = lock_work_run(session, "run_local")
                        assert not service.reconcile_public_research(session, run)
                else:
                    assert not service.execute_research("run_local", session_factory=research_run,
                                                        search=search, transport=pages)
            with research_run() as session:
                run = session.get(Run, "run_local")
                assert run.configuration["research_state"] == "pending"
                assert run.configuration.get("research_lease_id") is None
                assert len(list(session.scalars(select(Outbox.id).where(
                    Outbox.run_id == run.id, Outbox.kind == "research", Outbox.status.in_(["pending", "published"]),
                )))) == 1
                assert session.scalar(select(Event.id).where(
                    Event.run_id == run.id, Event.event_type == "research.unavailable",
                )) is None
        finally:
            release.set()
        assert pending.result(timeout=5) is True

    assert search.queries == [] and pages.calls == 0
    with research_run() as session:
        run = session.get(Run, "run_local")
        assert run.active_seconds == 380
        assert service.research_seconds_available(run) == 5
        assert list(session.scalars(select(BudgetOperation.id))) == []
