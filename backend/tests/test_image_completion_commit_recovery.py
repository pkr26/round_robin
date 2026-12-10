"""Returned image executor receipts recover from failed commits without resending."""

from collections import Counter
from copy import deepcopy
from datetime import timedelta
import importlib

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import SQLAlchemyError

from backend.tests.test_image_provider import image_configuration
from backend.tests.test_image_worker import FakeImageAdapter, image_factory, seed_image
from backend.tests.test_orchestration import drain, factory, seed
from round_robin.database.models import Attempt, BudgetOperation, Run, Step, utcnow
from round_robin.database.visual_models import DesignOperation, DesignVersion
from round_robin.orchestration import admission
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import active_elapsed, aware, operations_exposure
from round_robin.orchestration.controller import advance_run
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker import image_tasks


PROVIDERS = ("openai", "anthropic", "google")


def _clock(monkeypatch, instant):
    for name in (
        "database.services",
        "orchestration.admission",
        "orchestration.budget",
        "orchestration.controller",
        "worker.tasks",
        "worker.image_tasks",
    ):
        module = importlib.import_module("round_robin." + name)
        if hasattr(module, "utcnow"):
            monkeypatch.setattr(module, "utcnow", lambda: instant)


def _external(identity, provider, instant):
    return BudgetOperation(
        id=identity,
        run_id="design_" + identity,
        owner_id="owner_test",
        kind="visual_edit",
        status="unknown",
        reserved_usd="0.13",
        authorized_at=instant,
        metadata_json={
            "model_call": True,
            "provider": provider,
            "session_id": "design_" + identity,
            "fence": 0,
            "epoch": 1,
            "executor_capacity": {"completed": False},
        },
    )


def _money(factory, identities):
    with factory() as session:
        return {
            identity: deepcopy(
                {
                    column.name: getattr(
                        session.get(BudgetOperation, identity), column.name
                    )
                    for column in BudgetOperation.__table__.columns
                }
            )
            for identity in identities
        }


def _ticket(factory, identity):
    with factory() as session:
        run = session.get(Run, identity)
        return (
            run.status,
            run.first_admitted_at,
            run.active_started_at,
            active_elapsed(run),
            len(list(session.scalars(select(Step.id).where(Step.run_id == identity)))),
            len(
                list(
                    session.scalars(
                        select(Attempt.id).where(Attempt.run_id == identity)
                    )
                )
            ),
        )


def _observer(factory, observations):
    class ObserveText(SimulatedProvider):
        def generate(self, request):
            with factory() as session:
                external = admission.external_executor_providers(session)
                pending = list(
                    session.scalars(
                        select(Attempt).where(
                            Attempt.status == "authorized",
                            Attempt.completed_at.is_(None),
                        )
                    )
                )
                observations.append(
                    (
                        request.run_id,
                        list(external),
                        [row.provider for row in pending],
                    )
                )
            return super().generate(request)

    return {provider: ObserveText(provider) for provider in PROVIDERS}


def _assert_text(factory, identity, observations, expected_external):
    assert len(observations) == 6
    assert {row[0] for row in observations} == {identity}
    for _, external, pending in observations:
        assert Counter(external) == Counter(expected_external)
        assert len(external) + len(pending) <= 3
        assert all(
            sum(provider == item or item is None for item in external)
            + pending.count(provider)
            <= 2
            for provider in PROVIDERS
        )
    with factory() as session:
        run = session.get(Run, identity)
        assert (run.status, run.stop_reason) == ("completed", "protocol_complete")
        proposals = list(
            session.scalars(
                select(Step).where(
                    Step.run_id == identity,
                    Step.stage == "proposal",
                )
            )
        )
        assert len(proposals) == 3
        assert {row.provider for row in proposals} == set(PROVIDERS)
        assert all(row.status == "succeeded" and row.calls == 1 for row in proposals)


@pytest.mark.parametrize("lost_commits", [1, 3])
def test_return_receipt_commit_failure_rolls_back_before_retry_without_resending(
    image_factory, image_configuration, tmp_path, monkeypatch, lost_commits
):
    """A returned call releases capacity only when its receipt commits durably."""
    sessions = image_factory
    _, operation_id = seed_image(sessions, image_configuration)
    callback_records, queued, commit_records = [], [], []
    parallel_id = "receipt_commit_parallel"

    def during_send(packet, authorization):
        identity = seed(sessions, suffix="receipt_commit")
        queued.append(identity)
        with sessions.begin() as session:
            session.add(_external(parallel_id, "openai", utcnow()))
        with sessions.begin() as session:
            advance_run(session, lock_work_run(session, identity))
        with sessions() as session:
            callback_records.append(
                (
                    admission.external_executor_providers(session),
                    session.get(BudgetOperation, operation_id).metadata_json[
                        "executor_capacity"
                    ],
                )
            )

    def lose_commit(session):
        # Ignore admission/authorization commits and publication savepoints.
        if session.in_nested_transaction():
            return
        row = session.get(BudgetOperation, operation_id)
        if row is None or row.metadata_json.get("executor_capacity") != {
            "completed": True
        }:
            return
        if len(commit_records) >= lost_commits:
            return
        # The writer has a completion receipt but another transaction must still
        # see the original authorization until the final transaction commits.
        with sessions() as reader:
            saved = reader.get(BudgetOperation, operation_id)
            commit_records.append(
                (
                    deepcopy(saved.metadata_json["executor_capacity"]),
                    list(admission.external_executor_providers(reader)),
                    reader.get(Run, queued[0]).status,
                )
            )
        raise SQLAlchemyError("independent injected executor-receipt commit loss")

    adapter = FakeImageAdapter(
        "openai", image_configuration, sessions, callback=during_send
    )
    event.listen(sessions.class_, "before_commit", lose_commit)
    monkeypatch.setattr(image_tasks.time, "sleep", lambda seconds: None)
    try:
        result = image_tasks.execute_image_operation(
            operation_id,
            session_factory=sessions,
            provider_registry={"openai": adapter},
            artifact_directory=tmp_path,
        )
    finally:
        event.remove(sessions.class_, "before_commit", lose_commit)

    # These checks live outside both the provider and persistence retry handlers.
    assert len(queued) == 1 and adapter.calls == 1
    assert callback_records == [(["openai", "openai"], {"completed": False})]
    assert len(commit_records) == lost_commits
    assert all(
        record == ({"completed": False}, ["openai", "openai"], "queued")
        for record in commit_records
    )
    assert _ticket(sessions, queued[0]) == ("queued", None, None, 0, 0, 0)
    assert result == {
        "status": "persisted" if lost_commits == 1 else "persistence_unconfirmed"
    }
    with sessions() as session:
        ledger = session.get(BudgetOperation, operation_id)
        assert ledger.metadata_json["executor_capacity"] == {
            "completed": lost_commits == 1
        }
        assert ledger.status == ("unknown" if lost_commits == 1 else "reserved")
        assert ledger.settled_usd is None and operations_exposure([ledger]) > 0
        assert len(list(session.scalars(select(DesignVersion.id)))) == (
            1 if lost_commits == 1 else 0
        )
        external = admission.external_executor_providers(session)
        assert external == (["openai"] if lost_commits == 1 else ["openai", "openai"])
        expiry = max(
            aware(session.get(BudgetOperation, identity).authorized_at)
            for identity in (operation_id, parallel_id)
        ) + timedelta(seconds=720)
    preserved_money = _money(sessions, (operation_id, parallel_id))

    expected = ["openai"]
    if lost_commits == 3:
        # No receipt committed: retain both bounded occupancies until original
        # expiry, then permit the same unadmitted ticket without settling money.
        _clock(monkeypatch, expiry)
        expected = []
    observations = []
    drain(sessions, registry=_observer(sessions, observations))
    _assert_text(sessions, queued[0], observations, expected)
    assert _money(sessions, (operation_id, parallel_id)) == preserved_money
    replay = image_tasks.execute_image_operation(
        operation_id,
        session_factory=sessions,
        provider_registry={"openai": adapter},
        artifact_directory=tmp_path,
    )
    assert replay == {"status": "already_authorized_or_settled"}
    assert adapter.calls == 1
    assert _money(sessions, (operation_id, parallel_id)) == preserved_money
