"""UNEXECUTED Fix15 draft: authorization-period transfers preserve every cap.

This file belongs in an isolated candidate only after its writer is opened.
The accepted public NativeWorkflow supplies funded API/worker setup; only the
historical hold's authorization date is changed to represent a resumed run.
"""

from copy import deepcopy
from datetime import timedelta, timezone
from decimal import Decimal, localcontext
from uuid import uuid4

import pytest
from sqlalchemy import select

from backend.tests.test_finish_reserve_preflight import native_workflow
from round_robin.database.models import BudgetOperation, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.orchestration.budget import (
    BudgetDenied, authorize_operation, operations_exposure,
)


@pytest.mark.parametrize("priced", [False, True], ids=["legacy", "priced"])
@pytest.mark.parametrize("period,age", [
    ("daily", timedelta(days=1)),
    ("monthly", timedelta(days=40)),
])
@pytest.mark.parametrize("allowed", [False, True], ids=["below-bound", "exact-bound"])
def test_old_finish_hold_does_not_finance_new_period_work(
    tmp_path, monkeypatch, priced, period, age, allowed,
):
    with native_workflow(tmp_path, monkeypatch, flagged=priced, cheap=True) as flow:
        assert flow.quote()["blockers"] == []
        accepted = flow.start()
        assert accepted.status_code == 202, accepted.text
        final_step = flow.until("synthesis")
        now = utcnow()
        operation_id = "period_transfer_" + uuid4().hex
        with flow.factory.begin() as session:
            run = session.get(Run, flow.run_id)
            step = session.get(Step, final_step.id)
            hold = session.get(BudgetOperation, "finish_" + run.id)
            hold.authorized_at = now - age
            run.first_admitted_at = hold.authorized_at
            original_hold = hold.reserved_usd
            original_metadata = deepcopy(hold.metadata_json)
            original_calls = step.calls
            before = list(session.scalars(select(BudgetOperation)))
            original_lifetime = operations_exposure(before)
            allocation = (
                Decimal(run.configuration["finish_cost_plan"]["per_role_call_bound_usd"]["synthesis"])
                if priced else Decimal(hold.metadata_json["initial_reserved_usd"]) / 2
            )
            with localcontext() as context:
                context.prec = 128
                bound = allocation / 2
                # All earlier actual sends still count in their own period.
                # Exclude only the deliberately historical held allocation.
                current_charges = sum(
                    (Decimal(row.settled_usd) for row in before
                     if row.status == "settled"
                     and ((row.authorized_at.replace(tzinfo=timezone.utc) if row.authorized_at.tzinfo is None
                           else row.authorized_at.astimezone(timezone.utc)).date() == now.date()
                          if period == "daily" else
                          (row.authorized_at.year, row.authorized_at.month) == (now.year, now.month))),
                    Decimal("0"),
                )
                ceiling = current_charges + (bound if allowed else bound / 2)
            for policy in lock_policies(session, run.owner_id):
                policy.metadata_json = {**policy.metadata_json, period + "_usd": str(ceiling)}
            if not allowed:
                with pytest.raises(BudgetDenied, match=period + "_budget_exhausted"):
                    authorize_operation(
                        session, run, operation_id, "model", str(bound),
                        step=step, finish_role="synthesis",
                    )
                assert session.get(BudgetOperation, operation_id) is None
                assert hold.reserved_usd == original_hold
                assert hold.metadata_json == original_metadata
                assert step.calls == original_calls
                assert len(list(session.scalars(select(BudgetOperation)))) == len(before)
            else:
                operation = authorize_operation(
                    session, run, operation_id, "model", str(bound),
                    step=step, finish_role="synthesis",
                )
                assert operation.authorized_at.date() == now.date()
                assert Decimal(operation.reserved_usd) == bound
                assert step.calls == original_calls + 1
                after = list(session.scalars(select(BudgetOperation)))
                assert operations_exposure(after, now=now, period=period) == current_charges + bound
                released = allocation if priced else bound
                assert Decimal(hold.reserved_usd) == Decimal(original_hold) - released
                assert operations_exposure(after) == original_lifetime - released + bound


@pytest.mark.parametrize("priced", [False, True], ids=["legacy", "priced"])
def test_same_period_transfer_is_checked_as_one_prospective_ledger_state(
    tmp_path, monkeypatch, priced,
):
    with native_workflow(tmp_path, monkeypatch, flagged=priced, cheap=True) as flow:
        assert flow.quote()["blockers"] == []
        assert flow.start().status_code == 202
        final_step = flow.until("synthesis")
        with flow.factory.begin() as session:
            run = session.get(Run, flow.run_id)
            step = session.get(Step, final_step.id)
            hold = session.get(BudgetOperation, "finish_" + run.id)
            original = Decimal(hold.reserved_usd)
            allocation = (
                Decimal(run.configuration["finish_cost_plan"]["per_role_call_bound_usd"]["synthesis"])
                if priced else Decimal(hold.metadata_json["initial_reserved_usd"]) / 2
            )
            bound = allocation / 2
            before = list(session.scalars(select(BudgetOperation)))
            # A priced call also releases unused allocation. Both the released
            # amount and its replacement belong to the same UTC period here.
            before_exposure = operations_exposure(before)
            released = allocation if priced else bound
            prospective = before_exposure - released + bound
            for policy in lock_policies(session, run.owner_id):
                policy.metadata_json = {
                    **policy.metadata_json,
                    "daily_usd": str(prospective), "monthly_usd": str(prospective),
                }
            operation = authorize_operation(
                session, run, "same_period_" + uuid4().hex, "model", str(bound),
                step=step, finish_role="synthesis",
            )
            assert operation.status == "reserved"
            assert step.calls == 1
            assert Decimal(hold.reserved_usd) == original - released
            assert operations_exposure(list(session.scalars(select(BudgetOperation)))) == prospective
