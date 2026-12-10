"""Executor completion receipts retain scope and release capacity after late returns."""

from copy import deepcopy
from datetime import timedelta
import importlib

import pytest
from sqlalchemy import select

from backend.tests.test_image_provider import image_configuration
from backend.tests.test_image_worker import FakeImageAdapter, image_factory, seed_image
from backend.tests.test_orchestration import drain, factory, seed
from round_robin.database.models import Attempt, BudgetOperation, Run, Step, utcnow
from round_robin.database.visual_models import DesignOperation, DesignVersion
from round_robin.orchestration import admission
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import active_elapsed, operations_exposure
from round_robin.orchestration.controller import advance_run
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker import image_tasks


@pytest.mark.parametrize(
    "damage",
    [
        "wrong_session",
        "model_call_zero",
        "fence_true",
        "epoch_true",
        "provider_list",
        "empty_owner",
    ],
)
def test_literal_completion_requires_scoped_authorization_at_microsecond_boundary(
    factory, monkeypatch, damage
):
    t0 = utcnow()
    run_id = seed(factory, suffix="scope_receipt")
    with factory.begin() as s:
        for n in range(2):
            meta = {
                "model_call": True,
                "provider": "google",
                "session_id": "scope_design",
                "fence": 0,
                "epoch": 1,
                "executor_capacity": {"completed": True},
            }
            owner = "owner_test"
            if damage == "wrong_session":
                meta["session_id"] = "foreign"
            if damage == "model_call_zero":
                meta["model_call"] = 0
            if damage == "fence_true":
                meta["fence"] = True
            if damage == "epoch_true":
                meta["epoch"] = True
            if damage == "provider_list":
                meta["provider"] = ["google"]
            if damage == "empty_owner":
                owner = ""
            s.add(
                BudgetOperation(
                    id=f"scope_{n}",
                    run_id="scope_design",
                    owner_id=owner,
                    kind="visual_vision",
                    status="unknown",
                    reserved_usd="0.07",
                    authorized_at=t0,
                    metadata_json=meta,
                )
            )

    def snapshot():
        with factory() as s:
            return [
                deepcopy(
                    {
                        c.name: getattr(r, c.name)
                        for c in BudgetOperation.__table__.columns
                    }
                )
                for r in s.scalars(
                    select(BudgetOperation)
                    .where(BudgetOperation.id.like("scope_%"))
                    .order_by(BudgetOperation.id)
                )
            ]

    before = snapshot()
    now = t0 + timedelta(seconds=720, microseconds=-1)
    for name in (
        "orchestration.admission",
        "orchestration.budget",
        "orchestration.controller",
        "worker.tasks",
        "database.services",
    ):
        mod = importlib.import_module("round_robin." + name)
        if hasattr(mod, "utcnow"):
            monkeypatch.setattr(mod, "utcnow", lambda: now)
    with factory.begin() as s:
        assert admission.external_executor_providers(s) == [None, None]
        assert not any(
            admission.provider_capacity_available(s, p, mandatory=True)
            for p in ("openai", "anthropic", "google")
        )
        advance_run(s, lock_work_run(s, run_id))
    with factory() as s:
        r = s.get(Run, run_id)
        assert (
            r.status == "queued"
            and r.first_admitted_at is None
            and r.active_started_at is None
            and active_elapsed(r) == 0
        )
        assert (
            s.scalar(select(Step.id)) is None
            and s.scalar(select(Attempt.id)) is None
        )
    now = t0 + timedelta(seconds=720)
    with factory() as s:
        assert admission.external_executor_providers(s) == []
    # Release the same queue ticket at exact equality with every production clock
    # consistent.
    drain(factory)
    with factory() as s:
        assert s.get(Run, run_id).status == "completed"
        assert (
            operations_exposure(
                list(
                    s.scalars(
                        select(BudgetOperation).where(
                            BudgetOperation.id.like("scope_%")
                        )
                    )
                )
            )
            > 0
        )
    assert snapshot() == before


def test_early_lost_reconcile_then_unknown_billed_return_releases_executor_immediately(
    image_factory, image_configuration, tmp_path
):
    f = image_factory
    _, operation_id = seed_image(f, image_configuration)
    tickets = []
    seen = []

    def during_send(packet, authorization):
        rid = seed(f, suffix="late_reconcile")
        tickets.append(rid)
        with f.begin() as s:
            s.add(
                BudgetOperation(
                    id="parallel_openai",
                    run_id="parallel_design",
                    owner_id="owner_test",
                    kind="visual_edit",
                    status="unknown",
                    reserved_usd="0.09",
                    metadata_json={
                        "model_call": True,
                        "provider": "openai",
                        "session_id": "parallel_design",
                        "fence": 0,
                        "epoch": 1,
                        "executor_capacity": {"completed": False},
                    },
                )
            )
            op = s.get(DesignOperation, operation_id)
            op.payload = {
                **op.payload,
                "lease_expires_at": (utcnow() - timedelta(seconds=2)).isoformat(),
            }
        assert image_tasks.reconcile_image_operations(session_factory=f) == 1
        with f.begin() as s:
            assert s.get(DesignOperation, operation_id).payload["status"] == "unknown"
            assert admission.external_executor_providers(s) == ["openai", "openai"]
            advance_run(s, lock_work_run(s, rid))
        with f() as s:
            r = s.get(Run, rid)
            assert (
                r.status == "queued"
                and r.first_admitted_at is None
                and r.active_started_at is None
            )
            assert s.scalar(select(Step.id).where(Step.run_id == rid)) is None

    adapter = FakeImageAdapter(
        "openai", image_configuration, f, callback=during_send
    )
    result = image_tasks.execute_image_operation(
        operation_id,
        session_factory=f,
        provider_registry={"openai": adapter},
        artifact_directory=tmp_path,
    )
    assert result == {"status": "late_or_already_settled"}
    with f() as s:
        row = s.get(BudgetOperation, operation_id)
        assert (
            row.status == "unknown"
            and row.settled_usd is None
            and row.metadata_json["executor_capacity"] == {"completed": True}
        )
        assert admission.external_executor_providers(s) == ["openai"]
        assert (
            operations_exposure([row]) > 0
            and s.scalar(select(DesignVersion)) is None
        )
        before = deepcopy(
            {c.name: getattr(row, c.name) for c in BudgetOperation.__table__.columns}
        )

    class Observe(SimulatedProvider):
        def generate(self, request):
            with f() as s:
                assert admission.external_executor_providers(s) == ["openai"]
                pending = list(
                    s.scalars(
                        select(Attempt).where(
                            Attempt.status == "authorized",
                            Attempt.completed_at.is_(None),
                        )
                    )
                )
                assert (
                    len(pending) + 1 <= 3
                    and sum(a.provider == "openai" for a in pending) + 1 <= 2
                )
                seen.append(request.run_id)
            return super().generate(request)

    drain(f, registry={p: Observe(p) for p in ("openai", "anthropic", "google")})
    with f() as s:
        assert s.get(Run, tickets[0]).status == "completed"
        row = s.get(BudgetOperation, operation_id)
        assert {
            c.name: getattr(row, c.name) for c in BudgetOperation.__table__.columns
        } == before
    assert seen and set(seen) == set(tickets)
    image_tasks.execute_image_operation(
        operation_id,
        session_factory=f,
        provider_registry={"openai": adapter},
        artifact_directory=tmp_path,
    )
    assert adapter.calls == 1
