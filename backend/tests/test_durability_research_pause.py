"""Offline research deliveries preserve unsent intent across durability pauses."""

from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event as ThreadEvent

import pytest
from sqlalchemy import select

from backend.tests.test_research_service import PageFixture, SearchFixture, research_run
from round_robin.database import visual_models as _visual_models  # Register tables for the storage check.
from round_robin.database.models import BudgetOperation, Event, Outbox, PolicyBucket, Run, utcnow
from round_robin.operations import durability
from round_robin.research import service


def _scheduled_delivery(factory, tmp_path):
    artifacts, control = tmp_path / "artifacts", tmp_path / "control"
    factory.configure(info={"artifact_directory": artifacts, "durability_control_directory": control})
    with factory.begin() as session:
        run = session.get(Run, "run_local")
        assert service.schedule_research(session, run)
        row = session.scalar(select(Outbox).where(Outbox.run_id == run.id, Outbox.kind == "research"))
        row.status, row.published_at = "published", utcnow()
        delivery_id = row.id
    return artifacts, control, delivery_id


def _execute(factory, search, pages):
    return service.execute_research(
        "run_local", session_factory=factory, search=search, transport=pages,
        resolver=lambda _: ["93.184.216.34"],
    )


def _assert_deferred(factory, delivery_id):
    with factory() as session:
        run = session.get(Run, "run_local")
        assert run.configuration["research_state"] == "pending"
        assert run.configuration.get("research_lease_id") is None
        assert run.configuration.get("research_lease_until") is None
        assert list(session.scalars(select(BudgetOperation.id).where(
            BudgetOperation.run_id == run.id, BudgetOperation.kind == "public_search",
        ))) == []
        assert session.scalar(select(Event.id).where(
            Event.run_id == run.id,
            Event.event_type.in_(["research.query_authorized", "research.settled", "research.unavailable"]),
        )) is None
        delivery = session.scalars(select(Outbox).where(
            Outbox.run_id == run.id, Outbox.kind == "research",
        )).one()
        assert (delivery.id, delivery.status) == (delivery_id, "published")


@pytest.mark.parametrize("clear_storage", [False, True], ids=["database_only", "funding_after_clear"])
def test_known_unsent_research_waits_for_durability_and_funding(research_run, tmp_path, monkeypatch, clear_storage):
    artifacts, control, delivery_id = _scheduled_delivery(research_run, tmp_path)

    @contextmanager
    def unavailable_marker_lock(directory, **kwargs):
        raise OSError("synthetic unavailable marker lock")
        yield

    with monkeypatch.context() as inject:
        inject.setattr(durability, "_marker_lock", unavailable_marker_lock)
        assert durability.mark_failure(
            research_run, "artifact_storage_failed", artifact_directory=artifacts, control_directory=control,
        )
    assert not durability.marker_pending(artifacts, control_directory=control)
    if clear_storage:
        assert durability.storage_check(
            research_run, artifacts, clear=True, control_directory=control,
        )["durability_gate_cleared"]

    search, pages = SearchFixture(), PageFixture()
    assert not _execute(research_run, search, pages)
    assert not _execute(research_run, search, pages)
    assert search.queries == [] and pages.calls == 0
    _assert_deferred(research_run, delivery_id)

    if not clear_storage:
        assert durability.storage_check(
            research_run, artifacts, clear=True, control_directory=control,
        )["durability_gate_cleared"]
    with research_run.begin() as session:
        deployment = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        assert deployment.spending_locked
        deployment.spending_locked = False
    assert _execute(research_run, search, pages)
    assert not _execute(research_run, search, pages)
    assert len(search.queries) == 3 and pages.calls == 1
    with research_run() as session:
        run = session.get(Run, "run_local")
        assert run.configuration["research_state"] == "done"
        assert len(list(session.scalars(select(BudgetOperation.id).where(
            BudgetOperation.run_id == run.id, BudgetOperation.kind == "public_search",
        )))) == 3


@pytest.mark.parametrize("first_authorization_committed", [False, True], ids=["before_first_commit", "after_first_send"])
def test_query_cutoff_orders_each_research_authorization(
    research_run, tmp_path, monkeypatch, first_authorization_committed,
):
    artifacts, control, delivery_id = _scheduled_delivery(research_run, tmp_path)
    main_lock, append_event = durability._marker_lock, service.append_event
    sampled, release = ThreadEvent(), ThreadEvent()
    writers = []

    @contextmanager
    def wait_before_main_lock(directory, **kwargs):
        if directory == control:
            sampled.set()
            assert release.wait(5)
        with main_lock(directory, **kwargs):
            yield

    def start_writer():
        if writers:
            return
        writers.append(pool.submit(
            durability.mark_failure, research_run, "artifact_storage_failed",
            artifact_directory=artifacts, control_directory=control,
        ))
        assert sampled.wait(5)
        assert not durability.marker_pending(artifacts, control_directory=control)

    def append_during_phase(session, run, event_type, payload):
        result = append_event(session, run, event_type, payload)
        if event_type == "research.query_authorized":
            start_writer()
        return result

    class SearchDuringPhase(SearchFixture):
        def search(self, query, **kwargs):
            result = super().search(query, **kwargs)
            start_writer()
            return result

    monkeypatch.setattr(durability, "_marker_lock", wait_before_main_lock)
    if not first_authorization_committed:
        monkeypatch.setattr(service, "append_event", append_during_phase)
    search = SearchDuringPhase() if first_authorization_committed else SearchFixture()
    pages = PageFixture()
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            result = _execute(research_run, search, pages)
            assert result is first_authorization_committed
            assert len(search.queries) == int(first_authorization_committed)
            assert pages.calls == int(first_authorization_committed)
            if not first_authorization_committed:
                _assert_deferred(research_run, delivery_id)
            else:
                with research_run() as session:
                    run = session.get(Run, "run_local")
                    assert run.configuration["research_state"] == "done"
                    operation = session.scalars(select(BudgetOperation).where(
                        BudgetOperation.run_id == run.id, BudgetOperation.kind == "public_search",
                    )).one()
                    assert operation.status == "settled"
                    assert Decimal(operation.settled_usd) == Decimal(operation.reserved_usd) == Decimal("0.01")
        finally:
            release.set()
        assert len(writers) == 1 and writers[0].result(timeout=5)
