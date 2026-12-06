"""Fix21 behavioral proposal: SQLite + funded MockHTTP, never real providers.

No future product helper/field is imported. The accepted parent must collect
and reach behavioral assertions. Kept outside tracked source until reviewed.
"""

from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, Phase, given, settings
from hypothesis import strategies as st
from round_robin.database.models import (
    Attempt,
    Base,
    BudgetOperation,
    ReportVersion,
    Run,
    Step,
    utcnow,
)
from round_robin.dispatcher.service import dispatch_once, reconcile_once
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import checked_finish_hold, operations_exposure
from round_robin.orchestration.controller import advance_run
from round_robin.orchestration.policies import retryable_steps
from round_robin.providers.base import ProviderFailure
from round_robin.worker.tasks import execute_step
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from backend.tests.test_orchestration import drain, seed
from backend.tests.test_orchestration import factory as factory  # noqa: PLC0414
from backend.tests.test_runtime_regressions import live_app, start_live
from backend.tests.test_study_runner import mock_registry


def clock(monkeypatch, now):
    # Patch only application clock aliases. Never patch datetime/stdlib time.
    for module in (
        "round_robin.dispatcher.service",
        "round_robin.orchestration.policies",
        "round_robin.orchestration.budget",
        "round_robin.orchestration.controller",
        "round_robin.database.services",
    ):
        monkeypatch.setattr(f"{module}.utcnow", lambda: now)


def ledger_snapshot(session, run_id, *, include_finish=False):
    return {
        operation.id: {
            key: deepcopy(getattr(operation, key))
            for key in ("run_id", "owner_id", "kind", "status", "reserved_usd",
                        "settled_usd", "authorized_at", "metadata_json")
        }
        for operation in session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id))
        if include_finish or operation.kind != "finish_hold"
    }


def receipt_snapshot(session, run_id):
    return {
        attempt.id: {
            key: deepcopy(getattr(attempt, key))
            for key in ("step_id", "provider", "status", "completed_at", "reserved_usd",
                        "settled_usd", "usage_certainty", "request_json", "response_json")
        }
        for attempt in session.scalars(select(Attempt).where(Attempt.run_id == run_id))
    }


def report_snapshot(session, run_id):
    return {
        report.id: (report.version, report.event_cutoff, deepcopy(report.content),
                    report.content_sha256, report.content_mac)
        for report in session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id))
    }


def empty_sender(kind, argument):
    # Explicit dispatcher sink: no Celery/Redis broker is ever contacted.
    return None


@pytest.mark.parametrize("usage", ["reported", "unknown"])
def test_quarantined_funded_receipt_releases_only_unused_reserve_after_window(
    tmp_path, monkeypatch, usage
):
    app, configuration = live_app(tmp_path, monkeypatch)
    session_factory = app.state.session_factory
    base = utcnow()
    clock(monkeypatch, base)
    registry, sent = mock_registry(configuration)
    original_generate = registry["openai"].generate
    with TestClient(app) as client:
        _, run_id = start_live(client)
        with session_factory.begin() as session:
            advance_run(session, lock_work_run(session, run_id))
            step_id = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))
            hold = checked_finish_hold(session, session.get(Run, run_id))
            assert hold.status == "held" and Decimal(hold.reserved_usd) > 0

        def received_then_corrupt(request):
            original_generate(request)  # One real adapter call, only MockTransport.
            with session_factory.begin() as session:
                bad = Step(id=f"bad_{uuid4().hex}", run_id=run_id, stage="proposal",
                           role_slot_id="synthetic_corrupt_saved_state", provider="google",
                           status="failed", result_json={})
                session.add(bad)
                session.flush()
                session.execute(text("UPDATE steps SET result_json=:raw WHERE id=:id"),
                                {"raw": '{"incomplete":', "id": bad.id})
            raise ProviderFailure("refusal", may_have_sent=True,
                                  cost_usd=Decimal("0.0002") if usage == "reported" else None)

        monkeypatch.setattr(registry["openai"], "generate", received_then_corrupt)
        outcome = execute_step(step_id, session_factory=session_factory, adapter_registry=registry)
        with session_factory() as session:
            run = session.get(Run, run_id)
            assert run.status == "failed" and run.configuration.get("saved_state_unavailable") is True, outcome
            assert retryable_steps(session, run) == []
            attempt = session.scalar(select(Attempt).where(Attempt.run_id == run_id))
            assert attempt.completed_at is not None and attempt.usage_certainty == usage
            operation = session.get(BudgetOperation, attempt.id)
            assert operation.status == ("settled" if usage == "reported" else "unknown")
            assert operations_exposure([operation]) > 0
            before_ledger = ledger_snapshot(session, run_id)
            before_receipts = receipt_snapshot(session, run_id)
            before_reports = report_snapshot(session, run_id)
            before_fence = run.execution_fence
            assert before_reports == {} and len(before_receipts) == len(sent) == 1

        clock(monkeypatch, base + timedelta(minutes=31))
        for _ in range(2):
            reconcile_once(session_factory=session_factory)
        dispatch_once(session_factory=session_factory, sender=empty_sender)
        execute_step(step_id, session_factory=session_factory, adapter_registry=registry)
        with session_factory() as session:
            run = session.get(Run, run_id)
            hold = session.get(BudgetOperation, f"finish_{run_id}")
            assert run.status == "failed" and run.configuration.get("saved_state_unavailable") is True
            assert run.execution_fence >= before_fence
            assert ledger_snapshot(session, run_id) == before_ledger
            assert receipt_snapshot(session, run_id) == before_receipts
            assert report_snapshot(session, run_id) == before_reports
            assert len(sent) == 1, "cleanup or replay repeated a received provider request"
            print("FIX21_BEHAVIOR", {"case": "saved_state_unavailable", "usage": usage,
                                     "hold_status": hold.status, "hold_reserved": hold.reserved_usd,
                                     "requests": len(sent), "separate_liability_unchanged": True})
            assert (hold.status, Decimal(hold.reserved_usd)) == ("released", Decimal(0)), (
                "unused canonical finishing reserve remains held beyond the terminal window",
                hold.status, hold.reserved_usd,
            )


def test_funded_manual_retry_window_does_not_follow_frozen_active_clock(tmp_path, monkeypatch):
    app, configuration = live_app(tmp_path, monkeypatch)
    session_factory = app.state.session_factory
    base = utcnow()
    clock(monkeypatch, base)
    registry, sent = mock_registry(configuration)
    original_generate = registry["openai"].generate
    failed = []

    def fail_synthesis_once(request):
        result = original_generate(request)
        if request.stage == "synthesis" and not failed:
            failed.append(True)
            # Too long for automatic recovery, but accepted-parent manual retry
            # ignores this wait and still has its frozen active-time allowance.
            raise ProviderFailure("rate_limit", retryable=True, retry_after=10000,
                                  may_have_sent=True, cost_usd=Decimal("0.0002"))
        return result

    monkeypatch.setattr(registry["openai"], "generate", fail_synthesis_once)
    with TestClient(app) as client:
        _, run_id = start_live(client)
        drain(session_factory, registry)
        with session_factory() as session:
            run = session.get(Run, run_id)
            assert failed and run.status in {"failed", "completed_with_limitations"}
            assert run.active_started_at is None
            assert retryable_steps(session, run), "healthy in-window manual recovery control"
            hold = checked_finish_hold(session, run)
            assert hold.status == "held" and Decimal(hold.reserved_usd) > 0
            before_ledger = ledger_snapshot(session, run_id)
            before_receipts = receipt_snapshot(session, run_id)
            before_reports = report_snapshot(session, run_id)
            assert before_reports
            original_active = run.active_seconds
            sends_before = len(sent)

        clock(monkeypatch, base + timedelta(minutes=29, seconds=59))
        reconcile_once(session_factory=session_factory)
        with session_factory() as session:
            assert retryable_steps(session, session.get(Run, run_id)), "retry expired before bounded window"

        clock(monkeypatch, base + timedelta(minutes=31))
        for _ in range(2):
            reconcile_once(session_factory=session_factory)
        dispatch_once(session_factory=session_factory, sender=empty_sender)
        with session_factory() as session:
            run = session.get(Run, run_id)
            hold = session.get(BudgetOperation, f"finish_{run_id}")
            assert run.active_seconds == original_active and run.active_started_at is None
            assert ledger_snapshot(session, run_id) == before_ledger
            assert receipt_snapshot(session, run_id) == before_receipts
            assert report_snapshot(session, run_id) == before_reports
            assert len(sent) == sends_before
            print("FIX21_BEHAVIOR", {"case": "retryable_terminal", "hold_status": hold.status,
                                     "hold_reserved": hold.reserved_usd,
                                     "retryable_after_31_minutes": bool(retryable_steps(session, run))})
            assert (hold.status, Decimal(hold.reserved_usd)) == ("released", Decimal(0)), (
                "unused canonical finishing reserve follows frozen active clock instead of bounded wall clock",
                hold.status, hold.reserved_usd,
            )
            assert retryable_steps(session, run) == []


@contextmanager
def isolated_property_factory():
    """Each generated history owns its database and persisted maintenance clock."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    try:
        yield sessionmaker(engine, expire_on_commit=False)
    finally:
        engine.dispose()


@settings(max_examples=12, deadline=None, database=None, derandomize=True,
          phases=[Phase.generate], suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(status=st.sampled_from(["failed", "completed_with_limitations", "cancelled"]),
       quarantine=st.sampled_from(["saved_state_unavailable", "report_publication_blocked"]),
       unused_cents=st.integers(min_value=1, max_value=39))
def test_terminal_quarantine_cleanup_preserves_independent_unknown_liability(
    monkeypatch, status, quarantine, unused_cents
):
    with isolated_property_factory() as factory:
        # Legacy cleanup matrix, separate from the genuinely admitted funded cases.
        base = utcnow()
        clock(monkeypatch, base)
        run_id = seed(factory, suffix=uuid4().hex)
        unknown_id = f"unknown_{uuid4().hex}"
        with factory.begin() as session:
            run = lock_work_run(session, run_id)
            advance_run(session, run)
            run.status, run.stage, run.active_started_at = status, "finished", None
            run.execution_fence += 1
            run.configuration = {**run.configuration, "mode": "live", "funded": True,
                                 "expires_at": (base + timedelta(days=90)).isoformat(), quarantine: True}
            hold = session.get(BudgetOperation, f"finish_{run_id}")
            hold.reserved_usd = str(Decimal(unused_cents) / 100)
            hold.metadata_json = {"roles_remaining": ["synthesis", "audit"], "initial_reserved_usd": "0.40"}
            session.add(BudgetOperation(id=unknown_id, run_id=run_id, owner_id=run.owner_id,
                                       kind="model", status="unknown", reserved_usd="0.02",
                                       authorized_at=base, metadata_json={"model_call": True}))
            session.flush()
            assert checked_finish_hold(session, run, for_release=True).id == hold.id
            assert retryable_steps(session, run) == []
            before = ledger_snapshot(session, run_id)
            before_fence = run.execution_fence
        clock(monkeypatch, base + timedelta(minutes=31))
        for _ in range(2):
            reconcile_once(session_factory=factory)
        with factory() as session:
            run = session.get(Run, run_id)
            hold = session.get(BudgetOperation, f"finish_{run_id}")
            unknown = session.get(BudgetOperation, unknown_id)
            assert ledger_snapshot(session, run_id) == before
            assert run.status == status and run.configuration.get(quarantine) is True
            assert run.execution_fence >= before_fence and retryable_steps(session, run) == []
            assert not receipt_snapshot(session, run_id) and not report_snapshot(session, run_id)
            # Owner and deployment are independently filtered ledger views. Every
            # applicable booking period retains the unknown call, never its reserve.
            all_operations = list(session.scalars(select(BudgetOperation)))
            owner_operations = [operation for operation in all_operations if operation.owner_id == run.owner_id]
            for operations in (owner_operations, all_operations):
                assert unknown in operations
                assert operations_exposure([unknown]) == Decimal("0.02")
                for period in ("daily", "monthly"):
                    assert operations_exposure([unknown], period=period, now=base) == Decimal("0.02")
            assert (hold.status, Decimal(hold.reserved_usd)) == ("released", Decimal(0)), (
                "terminal quarantine indefinitely retains valid unused authorization",
                status, quarantine, unused_cents, hold.status, hold.reserved_usd,
            )


@pytest.mark.parametrize("damage", ["owner", "run", "unknown", "metadata", "amount", "config"])
def test_terminal_cleanup_leaves_ambiguous_or_misbound_hold_conservative(factory, monkeypatch, damage):
    base = utcnow()
    clock(monkeypatch, base)
    run_id = seed(factory, suffix=uuid4().hex)
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        advance_run(session, run)
        run.status, run.stage, run.active_started_at = "failed", "finished", None
        run.configuration = {**run.configuration, "mode": "live", "saved_state_unavailable": True}
        hold = session.get(BudgetOperation, f"finish_{run_id}")
        hold.reserved_usd = "0.38"
        hold.metadata_json = {"roles_remaining": ["audit"], "initial_reserved_usd": "0.40"}
        if damage == "owner":
            hold.owner_id = "another_owner"
        elif damage == "run":
            hold.run_id = "another_run"
        elif damage == "unknown":
            hold.status = "unknown"
        elif damage == "metadata":
            hold.metadata_json = {"model_call": True}
        elif damage == "amount":
            hold.reserved_usd = "NaN"
        else:
            run.configuration = {**run.configuration, "finish_reserve_policy": "unsupported"}
        fields = ("run_id", "owner_id", "kind", "status", "reserved_usd", "settled_usd", "metadata_json")
        before = {key: deepcopy(getattr(hold, key)) for key in fields}
    clock(monkeypatch, base + timedelta(minutes=31))
    for _ in range(2):
        reconcile_once(session_factory=factory)
    with factory() as session:
        hold = session.get(BudgetOperation, f"finish_{run_id}")
        assert {key: deepcopy(getattr(hold, key)) for key in fields} == before
