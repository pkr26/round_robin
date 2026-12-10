"""Unused terminal money restores real headroom without forgiving a sent call."""

from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from round_robin.database.models import Attempt, BudgetOperation, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.dispatcher.service import reconcile_once
from round_robin.orchestration.admission import admit_run, lock_work_run
from round_robin.orchestration.budget import (
    BudgetDenied,
    operations_exposure,
    reserve_finish,
)
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import ProviderFailure
from round_robin.worker.tasks import execute_step
from sqlalchemy import select, text

from backend.tests.test_runtime_regressions import live_app, start_live
from backend.tests.test_study_runner import mock_registry


@pytest.mark.parametrize("scope", ["owner", "deployment"])
def test_terminal_release_restores_exact_cap_headroom_but_unknown_receipt_still_blocks(
    tmp_path, monkeypatch, scope
):
    app, configuration = live_app(tmp_path, monkeypatch)
    factory = app.state.session_factory
    base = utcnow()
    if (base + timedelta(minutes=31)).date() != base.date():
        # This proof concerns one authorization period, not the accepted
        # period-attribution behavior. Keep its synthetic clock in that day.
        base -= timedelta(hours=1)
    clock = [base]
    for module in (
        "round_robin.api.preflight", "round_robin.api.events",
        "round_robin.orchestration.admission", "round_robin.orchestration.budget",
        "round_robin.orchestration.controller", "round_robin.orchestration.policies",
        "round_robin.database.services", "round_robin.dispatcher.service",
    ):
        monkeypatch.setattr(f"{module}.utcnow", lambda: clock[0])
    registry, sent = mock_registry(configuration)
    original_generate = registry["openai"].generate

    def receipt_then_saved_state_failure(request):
        original_generate(request)  # HTTPProvider executes only MockTransport.
        with factory.begin() as session:
            bad = Step(id="bad_" + uuid4().hex, run_id=request.run_id,
                       stage="proposal", role_slot_id="synthetic_corrupt_saved_state",
                       provider="google", status="failed", result_json={})
            session.add(bad)
            session.flush()
            session.execute(text("UPDATE steps SET result_json=:raw WHERE id=:id"),
                            {"raw": '{"damaged":', "id": bad.id})
        raise ProviderFailure("refusal", may_have_sent=True)

    monkeypatch.setattr(registry["openai"], "generate", receipt_then_saved_state_failure)

    def set_current_cap(value):
        with factory.begin() as session:
            deployment, owner = lock_policies(session, "owner_local")
            policy = owner if scope == "owner" else deployment
            policy.limit_usd = format(value, "f")
            policy.metadata_json = {**policy.metadata_json,
                                   "daily_usd": format(value, "f"),
                                   "monthly_usd": format(value, "f")}

    def unknown_state(session, operation_id):
        operation = session.get(BudgetOperation, operation_id)
        attempt = session.get(Attempt, operation_id)
        return (
            tuple(deepcopy(getattr(operation, key)) for key in (
                "run_id", "owner_id", "kind", "status", "reserved_usd", "settled_usd",
                "authorized_at", "metadata_json")),
            tuple(deepcopy(getattr(attempt, key)) for key in (
                "run_id", "step_id", "status", "usage_certainty", "reserved_usd",
                "settled_usd", "authorized_at", "completed_at", "response_json")),
        )

    with TestClient(app) as client:
        _, old_id = start_live(client)
        with factory.begin() as session:
            advance_run(session, lock_work_run(session, old_id))
            step_id = session.scalar(select(Step.id).where(Step.run_id == old_id, Step.stage == "intake"))
        execute_step(step_id, session_factory=factory, adapter_registry=registry)
        with factory() as session:
            old = session.get(Run, old_id)
            assert old.status == "failed" and old.configuration["saved_state_unavailable"] is True
            old_hold = session.get(BudgetOperation, "finish_" + old_id)
            unused = Decimal(old_hold.reserved_usd)
            assert old_hold.status == "held" and unused > 0
            operation = session.scalars(select(BudgetOperation).where(
                BudgetOperation.run_id == old_id, BudgetOperation.kind == "model")).one()
            assert operation.status == "unknown"
            unknown_id = operation.id
            liability = operations_exposure([operation])
            before_unknown = unknown_state(session, unknown_id)
            assert liability > 0 and len(sent) == 1

        # This is a genuine accepted candidate; no policy predicate is replaced.
        _, rejected_id = start_live(client)
        cap = unused + liability
        set_current_cap(cap)
        with pytest.raises(BudgetDenied, match=f"^{scope}_daily_budget_exhausted$"), factory.begin() as session:
            reserve_finish(session, lock_work_run(session, rejected_id))
        with factory() as session:
            assert session.get(BudgetOperation, "finish_" + rejected_id) is None
            assert unknown_state(session, unknown_id) == before_unknown

        clock[0] = base + timedelta(minutes=31)
        reconcile_once(session_factory=factory)
        with factory() as session:
            old_hold = session.get(BudgetOperation, "finish_" + old_id)
            assert (old_hold.status, Decimal(old_hold.reserved_usd)) == ("released", Decimal(0))
            assert unknown_state(session, unknown_id) == before_unknown

        # A fresh ticket is valid after cleanup. Real admission now fits the
        # exact cap, while the unknown receipt still uses its original amount.
        _, fresh_id = start_live(client)
        with factory.begin() as session:
            fresh = lock_work_run(session, fresh_id)
            assert admit_run(session, fresh) is True
            new_hold = session.get(BudgetOperation, "finish_" + fresh_id)
            new_reserved = Decimal(new_hold.reserved_usd)
            assert new_hold.status == "held" and new_reserved == unused
            operations = list(session.scalars(select(BudgetOperation)))
            scoped = [row for row in operations if scope == "deployment" or row.owner_id == fresh.owner_id]
            assert operations_exposure(scoped, period="daily", now=clock[0]) == cap
            assert unknown_state(session, unknown_id) == before_unknown

        # At a cap covering two full finish holds, only the independent unknown
        # receipt makes another accepted candidate unaffordable.
        _, blocked_id = start_live(client)
        set_current_cap(new_reserved * 2)
        with pytest.raises(BudgetDenied, match=f"^{scope}_daily_budget_exhausted$"), factory.begin() as session:
            reserve_finish(session, lock_work_run(session, blocked_id))
        with factory() as session:
            operations = list(session.scalars(select(BudgetOperation)))
            scoped = [row for row in operations if scope == "deployment" or row.owner_id == "owner_local"]
            without_unknown = [row for row in scoped if row.id != unknown_id]
            assert operations_exposure(without_unknown, period="daily", now=clock[0]) + new_reserved == new_reserved * 2
            assert operations_exposure(scoped, period="daily", now=clock[0]) + new_reserved > new_reserved * 2
            assert session.get(BudgetOperation, "finish_" + blocked_id) is None
            assert unknown_state(session, unknown_id) == before_unknown
            assert len(sent) == 1
