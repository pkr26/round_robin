"""Image completion retries preserve erasure and finite executor occupancy."""

from collections import Counter
from copy import deepcopy
from datetime import timedelta
import importlib

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import SQLAlchemyError

from backend.tests.test_image_provider import image_configuration
from backend.tests.test_image_worker import FakeImageAdapter, image_factory, seed_image
from backend.tests.test_orchestration import drain, seed
from round_robin.database.models import Attempt, BudgetOperation, Run, Step, utcnow
from round_robin.database.visual_models import (
    DesignOperation,
    DesignSession,
    DesignVersion,
)
from round_robin.orchestration import admission
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import active_elapsed, aware, operations_exposure
from round_robin.orchestration.controller import advance_run
from round_robin.providers.simulated import SimulatedProvider
from round_robin.visual.service import purge_designs
from round_robin.worker import image_tasks


PROVIDERS = ("openai", "anthropic", "google")


def clock(monkeypatch, now):
    for suffix in (
        "database.services",
        "orchestration.admission",
        "orchestration.budget",
        "orchestration.controller",
        "worker.tasks",
        "worker.image_tasks",
    ):
        module = importlib.import_module("round_robin." + suffix)
        if hasattr(module, "utcnow"):
            monkeypatch.setattr(module, "utcnow", lambda: now)


def external(identity, provider, now):
    return BudgetOperation(
        id=identity,
        run_id="design_" + identity,
        owner_id="owner_test",
        kind="visual_edit",
        status="unknown",
        reserved_usd="0.173",
        authorized_at=now,
        metadata_json={
            "model_call": True,
            "session_id": "design_" + identity,
            "provider": provider,
            "fence": 2,
            "epoch": 3,
            "executor_capacity": {"completed": False},
        },
    )


def money(sessions, identities):
    with sessions() as session:
        return {
            identity: {
                c.name: deepcopy(
                    getattr(session.get(BudgetOperation, identity), c.name)
                )
                for c in BudgetOperation.__table__.columns
            }
            for identity in identities
        }


def queued(sessions, identity):
    with sessions() as session:
        row = session.get(Run, identity)
        return (
            row.status,
            row.first_admitted_at,
            row.active_started_at,
            active_elapsed(row),
            len(list(session.scalars(select(Step.id).where(Step.run_id == identity)))),
            len(
                list(
                    session.scalars(
                        select(Attempt.id).where(Attempt.run_id == identity)
                    )
                )
            ),
        )


def advance(sessions, identity):
    with sessions.begin() as session:
        advance_run(session, lock_work_run(session, identity))


def observe(sessions, records):
    class Capture(SimulatedProvider):
        def generate(self, request):
            with sessions() as session:
                pending = list(
                    session.scalars(
                        select(Attempt).where(
                            Attempt.status == "authorized",
                            Attempt.completed_at.is_(None),
                        )
                    )
                )
                # Capture in provider; all assertions below are outside the error
                # boundary.
                records.append(
                    (
                        request.run_id,
                        list(admission.external_executor_providers(session)),
                        [item.provider for item in pending],
                    )
                )
            return super().generate(request)

    return {provider: Capture(provider) for provider in PROVIDERS}


def assert_complete(sessions, identities, records):
    assert Counter(row[0] for row in records) == Counter(
        {identity: 6 for identity in identities}
    )
    assert all(len(external) + len(pending) <= 3 for _, external, pending in records)
    assert all(
        sum(item is None or item == provider for item in external)
        + pending.count(provider)
        <= 2
        for _, external, pending in records
        for provider in PROVIDERS
    )
    with sessions() as session:
        for identity in identities:
            run = session.get(Run, identity)
            assert (run.status, run.stop_reason) == ("completed", "protocol_complete")
            proposals = list(
                session.scalars(
                    select(Step).where(
                        Step.run_id == identity, Step.stage == "proposal"
                    )
                )
            )
            assert Counter(row.provider for row in proposals) == Counter(PROVIDERS)
            assert all(
                row.status == "succeeded" and row.calls == 1 for row in proposals
            )


@pytest.mark.parametrize("reported", [False, True])
def test_purge_between_failed_receipt_commit_and_retry_keeps_finite_executor_and_erasure(
    image_factory, image_configuration, tmp_path, monkeypatch, reported
):
    sessions = image_factory
    design_id, operation_id = seed_image(sessions, image_configuration)
    seen, tickets, failures = [], [], []

    def entered(packet, authorization):
        identity = seed(sessions, suffix="purged_during_commit_retry")
        tickets.append(identity)
        with sessions.begin() as session:
            session.add(
                external("parallel_younger", "openai", utcnow() + timedelta(seconds=19))
            )
        advance(sessions, identity)
        seen.append(queued(sessions, identity))

    class Result(FakeImageAdapter):
        def submit(self, packet, authorization, *, idempotency_key):
            result = super().submit(
                packet, authorization, idempotency_key=idempotency_key
            )
            return {**result, "actual_usd": "0.123" if reported else None}

    adapter = Result("openai", image_configuration, sessions, callback=entered)

    def fail_commit(session):
        if session.in_nested_transaction() or failures:
            return
        ledger = session.get(BudgetOperation, operation_id)
        if ledger is not None and ledger.metadata_json.get("executor_capacity") == {
            "completed": True
        }:
            failures.append(deepcopy(ledger.metadata_json))
            raise SQLAlchemyError(
                "independent receipt commit rollback followed by erasure"
            )

    purged = []

    def purge_during_retry(seconds):
        with sessions.begin() as session:
            purge_designs(session, "meeting_image", tmp_path)
        purged.append(seconds)

    event.listen(sessions.class_, "before_commit", fail_commit)
    monkeypatch.setattr(image_tasks.time, "sleep", purge_during_retry)
    try:
        result = image_tasks.execute_image_operation(
            operation_id,
            session_factory=sessions,
            provider_registry={"openai": adapter},
            artifact_directory=tmp_path,
        )
    finally:
        event.remove(sessions.class_, "before_commit", fail_commit)
    # Every callback/progress/result assertion remains outside the adapter handler.
    assert len(tickets) == 1 and seen == [("queued", None, None, 0, 0, 0)]
    assert adapter.calls == 1 and len(failures) == 1 and purged == [0.25]
    assert result == {"status": "persistence_unconfirmed"}
    assert queued(sessions, tickets[0]) == ("queued", None, None, 0, 0, 0)
    with sessions() as session:
        ledger = session.get(BudgetOperation, operation_id)
        assert ledger.metadata_json["executor_capacity"] == {"completed": False}
        assert ledger.status == "reserved" and ledger.settled_usd is None
        assert operations_exposure([ledger]) > 0
        expiry = aware(ledger.authorized_at) + timedelta(seconds=720)
        design = session.get(DesignSession, design_id)
        assert (
            design.status == "deleted"
            and design.frozen_brief == {}
            and design.preflight is None
        )
        assert session.scalar(select(DesignVersion.id)) is None
        payload = session.get(DesignOperation, operation_id).payload
        assert "kind" not in payload and "lease_owner" not in payload
    assert list(tmp_path.rglob("*.png")) == []
    before = money(sessions, (operation_id, "parallel_younger"))
    clock(monkeypatch, expiry)
    records = []
    drain(sessions, registry=observe(sessions, records))
    assert_complete(sessions, tickets, records)
    assert all(external == ["openai"] for _, external, _ in records)
    assert money(sessions, (operation_id, "parallel_younger")) == before
    assert image_tasks.execute_image_operation(
        operation_id,
        session_factory=sessions,
        provider_registry={"openai": adapter},
        artifact_directory=tmp_path,
    ) == {"status": "authorization_unconfirmed"}
    assert money(sessions, (operation_id, "parallel_younger")) == before
    with sessions() as session:
        assert session.get(DesignSession, design_id).status == "deleted"
        assert session.scalar(select(DesignVersion.id)) is None
    assert adapter.calls == 1 and list(tmp_path.rglob("*.png")) == []
