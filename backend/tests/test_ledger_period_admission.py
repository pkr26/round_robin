"""Authorization-period accounting through native funded API and workers."""

from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select

from backend.tests.test_finish_reserve_preflight import NativeWorkflow, native_workflow
from round_robin.database.models import (
    BudgetOperation, PreflightRecord, ReportVersion, Run, Step, utcnow,
)
from round_robin.database.services import lock_policies
from round_robin.orchestration.budget import (
    BudgetDenied, authorize_operation, operations_exposure, reconcile_operation,
)


def _new_meeting(flow):
    return NativeWorkflow(flow.app, flow.client, flow.operator_path)


def _assert_current_audited(flow):
    with flow.factory() as session:
        run = session.get(Run, flow.run_id)
        report = session.scalar(
            select(ReportVersion).where(ReportVersion.run_id == run.id)
            .order_by(ReportVersion.version.desc())
        )
        assert report is not None and report.content["assessment"]["audit_succeeded"]
        operations = list(session.scalars(
            select(BudgetOperation).where(BudgetOperation.run_id == run.id),
        ))
        assert operations_exposure(operations) <= Decimal(run.configuration["limits"]["per_run_usd"])


def _historical_unknown(flow, value, *, days=40):
    """Persist an earlier lost-call history without forgiving its liability."""
    assert flow.quote()["blockers"] == []
    accepted = flow.start()
    assert accepted.status_code == 202, accepted.text
    intake = flow.until("intake")
    operation_id = "historical_" + uuid4().hex
    with flow.factory.begin() as session:
        run = session.get(Run, flow.run_id)
        step = session.get(Step, intake.id)
        operation = authorize_operation(
            session, run, operation_id, "model", str(value), step=step,
        )
        reconcile_operation(session, operation.id, None, "unknown")
        earlier = utcnow() - timedelta(days=days)
        operation.authorized_at = earlier
        hold = session.get(BudgetOperation, "finish_" + run.id)
        hold.authorized_at = earlier
        step.status, step.error_code = "failed", "worker_lost_after_authorization"
        run.status, run.active_started_at = "completed_with_limitations", None
        run.first_admitted_at = earlier
        assert operation.status == "unknown" and operation.settled_usd is None
        # Retain the earlier finishing hold too: Fix15 must attribute it,
        # rather than depend on the separately ordered terminal-hold repair.
        assert hold.status == "held"
    return operation_id


@pytest.mark.parametrize("period,days", [("daily", 2), ("monthly", 40)])
def test_old_unresolved_exposure_does_not_exhaust_a_new_period(
    tmp_path, monkeypatch, period, days,
):
    with native_workflow(
        tmp_path, monkeypatch, flagged=False, cheap=True,
        limits={"per_run_usd": "10"},
    ) as earlier:
        operation_id = _historical_unknown(earlier, Decimal("0.20"), days=days)
        current = _new_meeting(earlier)
        with current.factory.begin() as session:
            for policy in lock_policies(session, "owner_local"):
                policy.metadata_json = {**policy.metadata_json, period + "_usd": "0.45"}
        assert current.quote()["blockers"] == []
        accepted = current.start()
        assert accepted.status_code == 202, accepted.text
        current.finish()
        _assert_current_audited(current)
        with current.factory() as session:
            operation = session.get(BudgetOperation, operation_id)
            assert operation.status == "unknown"
            assert Decimal(operation.reserved_usd) == Decimal("0.20")
            all_operations = list(session.scalars(select(BudgetOperation)))
            current_operations = [row for row in all_operations if row.run_id == current.run_id]
            assert operations_exposure(all_operations, period=period) == operations_exposure(
                current_operations, period=period,
            )
            assert operations_exposure(all_operations) >= Decimal("0.60")


@pytest.mark.parametrize(
    "liability,blocked",
    [("4.999999", False), ("5", True), ("5.000001", True)],
    ids=["below-five", "exact-five", "above-five"],
)
def test_deployment_unknown_liability_gates_new_start_without_consuming_preflight(
    tmp_path, monkeypatch, liability, blocked,
):
    with native_workflow(
        tmp_path, monkeypatch, flagged=False, cheap=True,
        limits={"per_run_usd": "10"},
    ) as earlier:
        operation_id = _historical_unknown(earlier, Decimal(liability))
        current = _new_meeting(earlier)
        quote = current.quote()
        with current.factory() as session:
            before = set(session.scalars(select(Run.id)))
        result = current.start()
        assert result.status_code == (409 if blocked else 202), result.text
        with current.factory() as session:
            old = session.get(BudgetOperation, operation_id)
            assert old.status == "unknown" and old.settled_usd is None
            assert Decimal(old.reserved_usd) == Decimal(liability)
            preflight = session.get(PreflightRecord, quote["id"])
            runs = set(session.scalars(select(Run.id)))
            if blocked:
                assert preflight.consumed_by_run_id is None
                assert runs == before
            else:
                assert preflight.consumed_by_run_id == result.json()["id"]
                assert runs - before == {result.json()["id"]}


def test_crossing_liability_cap_does_not_fail_work_already_admitted(
    tmp_path, monkeypatch,
):
    with native_workflow(
        tmp_path, monkeypatch, flagged=False, cheap=True,
        limits={"per_run_usd": "10"},
    ) as earlier:
        operation_id = _historical_unknown(earlier, Decimal("4.9"))
        current = _new_meeting(earlier)
        assert current.quote()["blockers"] == []
        assert current.start().status_code == 202
        intake = current.until("intake")
        with current.factory.begin() as session:
            run = session.get(Run, current.run_id)
            assert run.first_admitted_at is not None and run.status == "running"
            reconcile_operation(session, operation_id, "5.1", "unknown")
            assert Decimal(session.get(BudgetOperation, operation_id).settled_usd) == Decimal("5.1")
        current.execute(intake.id)
        current.finish()
        _assert_current_audited(current)
        future = _new_meeting(current)
        future.quote()
        refusal = future.start()
        assert refusal.status_code == 409, refusal.text
        with current.factory() as session:
            operation = session.get(BudgetOperation, operation_id)
            assert operation.status == "unknown"
            assert operations_exposure([operation]) == Decimal("5.1")


def test_late_trusted_settlement_keeps_original_authorization_period(
    tmp_path, monkeypatch,
):
    with native_workflow(
        tmp_path, monkeypatch, flagged=False, cheap=True,
        limits={"per_run_usd": "10"},
    ) as flow:
        operation_id = _historical_unknown(flow, Decimal("0.20"))
        with flow.factory.begin() as session:
            operation = session.get(BudgetOperation, operation_id)
            original_date = operation.authorized_at
            assert operations_exposure([operation]) == Decimal("0.20")
            assert operations_exposure([operation], period="daily") == 0
            assert operations_exposure([operation], period="monthly") == 0
            reconcile_operation(session, operation_id, "0.15", "reported")
            assert operation.authorized_at == original_date
            assert operation.status == "settled"
            assert operations_exposure([operation]) == Decimal("0.15")
            assert operations_exposure([operation], period="daily") == 0
            assert operations_exposure([operation], period="monthly") == 0
            reconcile_operation(session, operation_id, "0.15", "reported")
            with pytest.raises(BudgetDenied, match="usage_reconciliation_conflict"):
                reconcile_operation(session, operation_id, "0.14", "reported")
