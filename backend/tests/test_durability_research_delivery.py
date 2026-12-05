"""Known-unsent research deliveries survive publication and durability pauses."""

from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from threading import Event

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import SQLAlchemyError

from backend.tests.test_audit_research_behavior import researching as researching
from backend.tests.test_orchestration import factory as factory
from round_robin.database.models import BudgetOperation, Event as RunEvent, Outbox, PolicyBucket, Run, utcnow
from round_robin.database.services import enqueue
from round_robin.dispatcher import service as dispatcher
from round_robin.dispatcher.service import dispatch_once, reconcile_once
from round_robin.operations import durability
from round_robin.ops import set_policy_flag
from round_robin.orchestration import budget, pauses
from round_robin.orchestration.budget import authorize_operation, aware, reconcile_operation
from round_robin.research import service as research_service
from round_robin.research.service import execute_research, research_seconds_available
from round_robin.worker import research_tasks


class OfflineSearch:
    def __init__(self):
        self.queries = []

    def search(self, query, **_kwargs):
        self.queries.append(query)
        return []


def _deliveries(run_id):
    return select(Outbox).where(Outbox.run_id == run_id, Outbox.kind == "research")


def _assert_unsent(session, run_id, search):
    assert session.get(Run, run_id).configuration["research_state"] == "pending"
    assert session.scalar(select(BudgetOperation.id).where(
        BudgetOperation.run_id == run_id, BudgetOperation.kind == "public_search",
    )) is None
    assert search.queries == []


def _recover_original_delivery(sessions, run_id, original_id, search):
    with sessions.begin() as session:
        original = session.scalars(_deliveries(run_id)).one()
        assert original.id == original_id
        if original.status == "published":
            original.published_at = utcnow() - timedelta(seconds=16)
        queries = [item["query"] for item in session.get(Run, run_id).configuration["research_plan"]]
        assert queries

    reconcile_once(session_factory=sessions)
    with sessions.begin() as session:
        original = session.scalars(_deliveries(run_id)).one()
        assert (original.id, original.status) == (original_id, "pending")
        original.due_at = utcnow() - timedelta(minutes=1)

    sent = []
    assert dispatch_once(
        session_factory=sessions, sender=lambda kind, identity: sent.append((kind, identity)), limit=1,
    ) == 1
    assert sent == [("research", run_id)]
    assert execute_research(run_id, session_factory=sessions, search=search)
    assert not execute_research(run_id, session_factory=sessions, search=search)
    assert search.queries == queries

    with sessions() as session:
        assert session.get(Run, run_id).configuration["research_state"] == "done"
        reservations = session.scalars(select(BudgetOperation).where(
            BudgetOperation.run_id == run_id, BudgetOperation.kind == "public_search",
        )).all()
        assert len(reservations) == len(queries) and all(row.status == "settled" for row in reservations)
        assert all(Decimal(row.settled_usd) == Decimal(row.reserved_usd) == Decimal("0.01") for row in reservations)


def test_research_deferral_survives_inflight_delivery_commit(researching, tmp_path, monkeypatch):
    sessions, run_id = researching
    artifacts, control = tmp_path / "artifacts", tmp_path / "control"
    sessions.configure(info={"artifact_directory": artifacts, "durability_control_directory": control})

    research_deliveries = select(Outbox).where(Outbox.run_id == run_id, Outbox.kind == "research")
    priority_time = utcnow() - timedelta(minutes=1)
    with sessions.begin() as session:
        original = session.scalars(research_deliveries).one()
        original_id = original.id
        # Leave unrelated work untouched and select this delivery first.
        original.due_at = priority_time
        queries = [item["query"] for item in session.get(Run, run_id).configuration["research_plan"]]
        assert queries

    search = OfflineSearch()
    sampled, release = Event(), Event()
    marker_lock = durability._marker_lock

    @contextmanager
    def wait_before_first_marker(directory, **kwargs):
        if directory == control:
            sampled.set()
            assert release.wait(5)
        with marker_lock(directory, **kwargs):
            yield

    initial_deliveries, markers = [], []
    with ThreadPoolExecutor(max_workers=1) as writer, monkeypatch.context() as patch:
        patch.setattr(durability, "_marker_lock", wait_before_first_marker)

        def deliver_during_publish(kind, identity):
            initial_deliveries.append((kind, identity))
            assert (kind, identity) == ("research", run_id)
            with sessions() as session:
                assert session.get(Outbox, original_id).status == "pending"

            markers.append(writer.submit(
                durability.mark_failure, sessions, "artifact_storage_failed",
                artifact_directory=artifacts, control_directory=control,
            ))
            assert sampled.wait(5)
            assert not durability.marker_pending(artifacts, control_directory=control)
            assert not execute_research(identity, session_factory=sessions, search=search)
            with sessions() as session:
                run = session.get(Run, identity)
                assert run.configuration["research_state"] == "pending"
                assert run.configuration.get("research_lease_id") is None
                assert session.get(Outbox, original_id).status == "pending"
                assert session.scalar(select(BudgetOperation.id).where(BudgetOperation.kind == "public_search")) is None
            assert search.queries == []

        try:
            assert dispatch_once(session_factory=sessions, sender=deliver_during_publish, limit=1) == 1
            with sessions() as session:
                original = session.get(Outbox, original_id)
                assert original.status == "published" and original.publication_attempts == 1
        finally:
            release.set()
        assert [marker.result(timeout=5) for marker in markers] == [True]

    assert initial_deliveries == [("research", run_id)]
    assert durability.storage_check(sessions, artifacts, clear=True, control_directory=control)["durability_gate_cleared"]
    set_policy_flag(sessions, name="spending_locked", value=False)
    with sessions.begin() as session:
        # Elapse the publisher's retry interval independently of the run clock.
        session.get(Outbox, original_id).published_at = utcnow() - timedelta(seconds=16)

    reconcile_once(session_factory=sessions)
    with sessions.begin() as session:
        assert session.get(Run, run_id).configuration["research_state"] == "pending"
        outstanding = session.scalars(research_deliveries.where(Outbox.status.in_(["pending", "published"]))).all()
        assert len(outstanding) == 1 and outstanding[0].status == "pending"
        assert aware(outstanding[0].due_at) <= utcnow()
        outstanding[0].due_at = priority_time

    recovered_deliveries = []

    def deliver_after_recovery(kind, identity):
        if kind == "research":
            recovered_deliveries.append(identity)
            assert execute_research(identity, session_factory=sessions, search=search)

    assert dispatch_once(session_factory=sessions, sender=deliver_after_recovery, limit=1) == 1
    assert recovered_deliveries == [run_id] and search.queries == queries
    assert not execute_research(run_id, session_factory=sessions, search=search)
    assert search.queries == queries
    with sessions() as session:
        assert session.get(Run, run_id).configuration["research_state"] == "done"
        reservations = session.scalars(select(BudgetOperation).where(BudgetOperation.kind == "public_search")).all()
        assert len(reservations) == len(queries) and all(row.status == "settled" for row in reservations)
        assert all(Decimal(row.settled_usd) == Decimal(row.reserved_usd) == Decimal("0.01") for row in reservations)


def test_published_research_survives_deferral_commit_rollback(researching, tmp_path, monkeypatch):
    sessions, run_id = researching
    artifacts, control = tmp_path / "artifacts", tmp_path / "control"
    sessions.configure(info={"artifact_directory": artifacts, "durability_control_directory": control})
    with sessions.begin() as session:
        original = session.scalars(_deliveries(run_id)).one()
        original_id = original.id
        original.due_at = utcnow() - timedelta(minutes=1)

    sent = []
    assert dispatch_once(
        session_factory=sessions, sender=lambda kind, identity: sent.append((kind, identity)), limit=1,
    ) == 1
    assert sent == [("research", run_id)]
    assert durability.mark_failure(
        sessions, "artifact_storage_failed", artifact_directory=artifacts, control_directory=control,
    )

    search = OfflineSearch()
    failures = []

    def lose_deferral_commit(session):
        _assert_unsent(session, run_id, search)
        session.flush()
        failures.append(run_id)
        raise SQLAlchemyError("synthetic deferral commit failure")

    monkeypatch.setattr(
        research_tasks, "execute_research",
        lambda identity: execute_research(identity, session_factory=sessions, search=search),
    )
    event.listen(sessions, "before_commit", lose_deferral_commit)
    try:
        assert research_tasks.research_task(run_id) == {
            "status": "storage_unavailable", "outcome": "reconcile_existing_lease",
        }
    finally:
        event.remove(sessions, "before_commit", lose_deferral_commit)
    assert failures == [run_id]
    with sessions() as session:
        _assert_unsent(session, run_id, search)
        original = session.scalars(_deliveries(run_id)).one()
        assert (original.id, original.status) == (original_id, "published")

    assert durability.storage_check(sessions, artifacts, clear=True, control_directory=control)["durability_gate_cleared"]
    set_policy_flag(sessions, name="spending_locked", value=False)
    _recover_original_delivery(sessions, run_id, original_id, search)


def test_published_research_recovers_after_committed_lease_and_deferral_rollback(researching, tmp_path, monkeypatch):
    sessions, run_id = researching
    artifacts, control = tmp_path / "artifacts", tmp_path / "control"
    sessions.configure(info={"artifact_directory": artifacts, "durability_control_directory": control})
    started_at = now = utcnow()

    def clock():
        return now

    for module in (budget, dispatcher, durability, pauses, research_service):
        monkeypatch.setattr(module, "utcnow", clock)

    with sessions() as session:
        original_id = session.scalars(_deliveries(run_id)).one().id
        expected_queries = [item["query"] for item in session.get(Run, run_id).configuration["research_plan"]]
        assert expected_queries

    publications = []

    def capture_research(kind, identity):
        if kind == "research":
            publications.append(identity)

    def assert_original(session, status, attempts):
        original = session.scalars(_deliveries(run_id)).one()
        assert (original.id, original.status, original.publication_attempts) == (original_id, status, attempts)

    dispatch_once(session_factory=sessions, sender=capture_research)
    assert publications == [run_id]

    search = OfflineSearch()
    search_ledger = select(BudgetOperation).where(BudgetOperation.run_id == run_id, BudgetOperation.kind == "public_search")
    authorizations = select(RunEvent).where(RunEvent.run_id == run_id, RunEvent.event_type == "research.query_authorized")
    worker_sessions, rollbacks, deferral_faults = [], [], []
    lease_id = lease_until = None
    lock_work_run = research_service.lock_work_run

    def gate_before_first_query(session, identity):
        nonlocal now, lease_id, lease_until
        worker_sessions.append(session)
        if len(worker_sessions) == 2:
            # The new transaction has yet to acquire policy locks. A separate
            # session must already see the lease and the original publication.
            with sessions() as persisted:
                config = persisted.get(Run, identity).configuration
                assert config["research_state"] == "running"
                assert config["research_operation_ids"] == []
                lease_id, lease_until = config["research_lease_id"], config["research_lease_until"]
                assert lease_id and datetime.fromisoformat(lease_until) == started_at + timedelta(seconds=110)
                assert persisted.scalars(search_ledger).first() is None
                assert_original(persisted, "published", 1)
            assert not durability.marker_pending(artifacts, control_directory=control)
            now += timedelta(seconds=1)
            assert durability.mark_failure(
                sessions, "artifact_storage_failed", artifact_directory=artifacts, control_directory=control,
            )
            assert durability.marker_pending(artifacts, control_directory=control)
        return lock_work_run(session, identity)

    def note_rollback(session):
        if session in worker_sessions:
            rollbacks.append(session)

    def lose_deferral_commit(session):
        if len(worker_sessions) != 3 or session is not worker_sessions[2]:
            return
        assert rollbacks == worker_sessions[1:2]
        _assert_unsent(session, run_id, search)
        config = session.get(Run, run_id).configuration
        assert config["research_lease_id"] is None and config["research_lease_until"] is None
        session.flush()
        deferral_faults.append(session)
        raise SQLAlchemyError("synthetic deferral commit failure")

    monkeypatch.setattr(
        research_tasks, "execute_research",
        lambda identity: execute_research(identity, session_factory=sessions, search=search),
    )
    with monkeypatch.context() as patch:
        patch.setattr(research_service, "lock_work_run", gate_before_first_query)
        event.listen(sessions, "before_commit", lose_deferral_commit)
        event.listen(sessions, "after_rollback", note_rollback)
        try:
            assert research_tasks.research_task(run_id) == {
                "status": "storage_unavailable", "outcome": "reconcile_existing_lease",
            }
        finally:
            event.remove(sessions, "before_commit", lose_deferral_commit)
            event.remove(sessions, "after_rollback", note_rollback)

    assert len(set(worker_sessions)) == len(worker_sessions) == 3
    assert deferral_faults == worker_sessions[2:] and rollbacks == worker_sessions[1:]

    def assert_held_lease():
        with sessions() as session:
            config = session.get(Run, run_id).configuration
            assert config["research_state"] == "running"
            assert (config["research_lease_id"], config["research_lease_until"]) == (lease_id, lease_until)
            assert config["research_operation_ids"] == []
            assert session.scalars(search_ledger).first() is None
            assert session.scalars(authorizations).first() is None
            assert_original(session, "published", 1)
        assert search.queries == [] and publications == [run_id]

    assert_held_lease()
    reconcile_once(session_factory=sessions)
    assert dispatch_once(session_factory=sessions, sender=capture_research) == 0
    assert_held_lease()

    assert durability.storage_check(sessions, artifacts, clear=True, control_directory=control)["durability_gate_cleared"]
    reconcile_once(session_factory=sessions)
    assert_held_lease()
    set_policy_flag(sessions, name="spending_locked", value=False)

    expires_at = datetime.fromisoformat(lease_until)
    now = expires_at - timedelta(seconds=1)
    reconcile_once(session_factory=sessions)
    assert_held_lease()

    now = expires_at + timedelta(seconds=1)
    reconcile_once(session_factory=sessions)
    with sessions() as session:
        _assert_unsent(session, run_id, search)
        config = session.get(Run, run_id).configuration
        assert config["research_lease_id"] is None and config["research_lease_until"] is None
        assert_original(session, "pending", 1)

    dispatch_once(session_factory=sessions, sender=capture_research)
    assert publications == [run_id, run_id]
    with sessions() as session:
        assert_original(session, "published", 2)
    assert research_tasks.research_task(publications[-1]) is True
    assert research_tasks.research_task(run_id) is False
    reconcile_once(session_factory=sessions)
    dispatch_once(session_factory=sessions, sender=capture_research)

    assert publications == [run_id, run_id] and search.queries == expected_queries
    with sessions() as session:
        assert_original(session, "done", 2)
        assert session.get(Run, run_id).configuration["research_state"] == "done"
        operations = session.scalars(search_ledger).all()
        assert len(operations) == len(expected_queries) and all(row.status == "settled" for row in operations)
        assert all(Decimal(row.settled_usd) == Decimal(row.reserved_usd) == Decimal("0.01") for row in operations)
        assert len(session.scalars(authorizations).all()) == len(expected_queries)


def test_research_funding_hold_reuses_one_delivery(researching, tmp_path):
    sessions, run_id = researching
    artifacts, control = tmp_path / "artifacts", tmp_path / "control"
    sessions.configure(info={"artifact_directory": artifacts, "durability_control_directory": control})
    with sessions() as session:
        original_id = session.scalars(_deliveries(run_id)).one().id

    assert durability.mark_failure(
        sessions, "artifact_storage_failed", artifact_directory=artifacts, control_directory=control,
    )
    assert durability.storage_check(sessions, artifacts, clear=True, control_directory=control)["durability_gate_cleared"]
    assert not durability.marker_pending(artifacts, control_directory=control)

    search = OfflineSearch()
    observed_rows = []
    priority_time = utcnow() - timedelta(minutes=1)
    for _ in range(4):
        with sessions.begin() as session:
            for row in session.scalars(_deliveries(run_id).where(Outbox.status == "published")):
                row.published_at = priority_time
        reconcile_once(session_factory=sessions)
        with sessions.begin() as session:
            for row in session.scalars(_deliveries(run_id).where(Outbox.status == "pending")):
                row.due_at = priority_time

        sent = []
        dispatch_once(session_factory=sessions, sender=lambda kind, identity: sent.append((kind, identity)), limit=1)
        # Deliver only after dispatch commits the outbox update.
        for kind, identity in sent:
            if kind == "research":
                assert identity == run_id
                assert not execute_research(identity, session_factory=sessions, search=search)
        with sessions() as session:
            _assert_unsent(session, run_id, search)
            assert session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment")).spending_locked
            observed_rows.append([row.id for row in session.scalars(_deliveries(run_id))])

    assert observed_rows == [[original_id]] * 4
    set_policy_flag(sessions, name="spending_locked", value=False)
    _recover_original_delivery(sessions, run_id, original_id, search)


def _close_legacy_research_deliveries(sessions, run_id, *, add_newer=False):
    priority_time = utcnow() - timedelta(minutes=1)
    with sessions.begin() as session:
        original = session.scalars(_deliveries(run_id)).one()
        original.due_at = priority_time
        if add_newer:
            enqueue(session, session.get(Run, run_id), "research", due_at=priority_time + timedelta(seconds=1))

    publication_count = 2 if add_newer else 1
    sent = []
    assert dispatch_once(
        session_factory=sessions, sender=lambda kind, identity: sent.append((kind, identity)), limit=publication_count,
    ) == publication_count
    assert sent == [("research", run_id)] * publication_count

    with sessions.begin() as session:
        rows = session.scalars(_deliveries(run_id).order_by(Outbox.due_at, Outbox.id)).all()
        assert len(rows) == publication_count
        for row in rows:
            assert (row.status, row.publication_attempts) == ("published", 1)
            # The old reconciler could close a publication without a worker receipt.
            row.status, row.published_at = "done", row.due_at
        return [row.id for row in rows]


def test_legacy_done_research_rearms_oldest_delivery_after_reopening(researching, tmp_path):
    sessions, run_id = researching
    artifacts, control = tmp_path / "artifacts", tmp_path / "control"
    sessions.configure(info={"artifact_directory": artifacts, "durability_control_directory": control})
    original_id, newer_id = _close_legacy_research_deliveries(sessions, run_id, add_newer=True)
    search = OfflineSearch()
    sent = []

    def capture_research(kind, identity):
        if kind == "research":
            sent.append(identity)

    with sessions() as session:
        run = session.get(Run, run_id)
        assert run.configuration.get("research_lease_id") is None
        assert run.configuration.get("research_lease_until") is None
        assert run.configuration.get("research_operation_ids", []) == []
        assert research_seconds_available(run) > 0
        queries = [item["query"] for item in run.configuration["research_plan"]]
        assert queries

    assert durability.mark_failure(
        sessions, "artifact_storage_failed", artifact_directory=artifacts, control_directory=control,
    )
    for _ in range(2):
        reconcile_once(session_factory=sessions)
        assert dispatch_once(session_factory=sessions, sender=capture_research) == 0
        with sessions() as session:
            _assert_unsent(session, run_id, search)
            assert {row.id: (row.status, row.publication_attempts) for row in session.scalars(_deliveries(run_id))} == {
                original_id: ("done", 1), newer_id: ("done", 1),
            }

    assert durability.storage_check(sessions, artifacts, clear=True, control_directory=control)["durability_gate_cleared"]
    reconcile_once(session_factory=sessions)
    dispatch_once(session_factory=sessions, sender=capture_research)
    assert sent == []
    with sessions() as session:
        _assert_unsent(session, run_id, search)
        assert {row.id: (row.status, row.publication_attempts) for row in session.scalars(_deliveries(run_id))} == {
            original_id: ("done", 1), newer_id: ("done", 1),
        }

    set_policy_flag(sessions, name="spending_locked", value=False)
    for _ in range(2):
        reconcile_once(session_factory=sessions)
        with sessions() as session:
            _assert_unsent(session, run_id, search)
            assert {row.id: (row.status, row.publication_attempts) for row in session.scalars(_deliveries(run_id))} == {
                original_id: ("pending", 1), newer_id: ("done", 1),
            }

    dispatch_once(session_factory=sessions, sender=capture_research)
    assert sent == [run_id]
    assert execute_research(sent[0], session_factory=sessions, search=search)
    assert not execute_research(run_id, session_factory=sessions, search=search)
    reconcile_once(session_factory=sessions)
    dispatch_once(session_factory=sessions, sender=capture_research)
    assert sent == [run_id] and search.queries == queries
    with sessions() as session:
        assert session.get(Run, run_id).configuration["research_state"] == "done"
        assert {row.id: (row.status, row.publication_attempts) for row in session.scalars(_deliveries(run_id))} == {
            original_id: ("done", 2), newer_id: ("done", 1),
        }
        operations = session.scalars(select(BudgetOperation).where(
            BudgetOperation.run_id == run_id, BudgetOperation.kind == "public_search",
        )).all()
        assert len(operations) == len(queries) and all(row.status == "settled" for row in operations)
        assert all(Decimal(row.settled_usd) == Decimal(row.reserved_usd) == Decimal("0.01") for row in operations)


@pytest.mark.parametrize("prior_status", ["reserved", "unknown"])
def test_legacy_done_research_does_not_retry_after_paid_authorization(researching, prior_status):
    sessions, run_id = researching
    original_id, = _close_legacy_research_deliveries(sessions, run_id)
    with sessions.begin() as session:
        run = session.get(Run, run_id)
        assert research_seconds_available(run) > 0
        assert run.configuration.get("research_operation_ids", []) == []
        operation = authorize_operation(
            session, run, "search_prior_authorization", "public_search",
            run.configuration["research"]["per_request_usd"], model_call=False,
        )
        operation_id = operation.id
        if prior_status == "unknown":
            reconcile_operation(session, operation_id, None, "unknown")

    sent = []
    for _ in range(2):
        reconcile_once(session_factory=sessions)
        dispatch_once(session_factory=sessions, sender=lambda kind, identity: sent.append((kind, identity)))
        assert ("research", run_id) not in sent
        with sessions() as session:
            original = session.scalars(_deliveries(run_id)).one()
            assert (original.id, original.status, original.publication_attempts) == (original_id, "done", 1)
            assert session.get(Run, run_id).configuration["research_state"] == "pending"
            operation = session.get(BudgetOperation, operation_id)
            assert (operation.status, operation.settled_usd) == (prior_status, None)
