"""Publication rollback preserves paid receipts and fences in-flight content."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError

from backend.tests.test_orchestration import drain, factory, seed
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database import record_integrity
from round_robin.database.models import Attempt, BudgetOperation, Event, ReportVersion, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.dispatcher import service
from round_robin.fixtures import sample_brief
from round_robin.orchestration import controller
from round_robin.orchestration.admission import lock_work_run
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker import tasks

PRIVATE = "tester private malformed publication body"


class MeteredAdapter(SimulatedProvider):
    def conservative_bound(self, request):
        return Decimal("0.08")

    def generate(self, request):
        result = super().generate(request)
        return replace(result, cost_usd=Decimal("0.03125"), simulated=False,
                       provider_request_id="tester-" + request.step_id)


def funded(factory, monkeypatch, suffix):
    from round_robin.orchestration import configuration as runtime_configuration
    monkeypatch.setattr(runtime_configuration, "settings", replace(runtime_configuration.settings, execution_mode="live"))
    monkeypatch.setattr("round_robin.orchestration.configuration.verify_frozen_configuration", lambda _: None)
    config = run_configuration(Settings(provider_config_file=None), "simulated")
    config.update(mode="live", funded=True)
    brief = sample_brief(horizon=19).model_copy(update={"title": "Tester nineteen month comparison"})
    identity = seed(factory, brief=brief, suffix=suffix, config=config)
    with factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked, policy.limit_usd = False, "8"
            policy.metadata_json = {"daily_usd": "8", "monthly_usd": "40"}
    return identity


def assert_sequences(session, run_id):
    values = list(session.scalars(select(Event.sequence).where(Event.run_id == run_id).order_by(Event.sequence)))
    assert values == list(range(1, session.get(Run, run_id).event_sequence + 1))


def test_late_publication_event_fault_rolls_back_report_only(factory, monkeypatch, caplog):
    run_id = funded(factory, monkeypatch, "late_event")
    original = record_integrity.append_event
    rejected = []

    def reject_published_event(session, run, kind, payload):
        if run.id == run_id and kind == "report.published":
            # At this point the report row was added and run.report_version changed.
            assert run.report_version == 1
            rejected.append(True)
            raise LookupError(PRIVATE)
        return original(session, run, kind, payload)

    monkeypatch.setattr(record_integrity, "append_event", reject_published_event)
    registry = {p: MeteredAdapter(p) for p in ("google", "anthropic", "openai")}
    drain(factory, registry)
    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.report_version, run.stop_reason) == ("failed", 0, "report_publication_blocked")
        assert rejected == [True]
        assert session.scalar(select(ReportVersion.id).where(ReportVersion.run_id == run_id)) is None
        audit = session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "audit")).one()
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == audit.id)).one()
        assert audit.status == "succeeded" and audit.result_json
        assert attempt.status == "succeeded" and attempt.completed_at
        ledger = session.get(BudgetOperation, attempt.id)
        assert (ledger.status, Decimal(ledger.settled_usd)) == ("settled", Decimal("0.03125"))
        assert_sequences(session, run_id)
        assert PRIVATE not in str([x.payload for x in session.scalars(select(Event).where(Event.run_id == run_id))])
    assert tasks.execute_step(audit.id, session_factory=factory, adapter_registry=registry)["status"] == "settled"
    assert sum(adapter.calls for adapter in registry.values()) == 6
    healthy = seed(factory, suffix="later_good", brief=sample_brief(horizon=7))
    drain(factory)
    with factory() as session:
        assert session.get(Run, healthy).status == "completed"
    assert PRIVATE not in caplog.text


def test_transient_report_insert_fault_recovers_without_replaying_receipt(factory, monkeypatch):
    run_id = funded(factory, monkeypatch, "report_insert")
    registry = {p: MeteredAdapter(p) for p in ("google", "anthropic", "openai")}
    intercepted = []
    engine = factory.kw["bind"]

    def fail_insert(_conn, _cursor, sql, _parameters, _context, _many):
        if "insert into report_versions" in sql.lower() and not intercepted:
            intercepted.append(True)
            raise OperationalError("synthetic report row write interruption", {}, Exception("offline tester"))

    event.listen(engine, "before_cursor_execute", fail_insert)
    try:
        # A bounded driver stops immediately after the audit receipt. Execute
        # the other providers in reverse lexical order, unlike repo drain().
        for _ in range(20):
            with factory.begin() as session:
                controller.advance_run(session, lock_work_run(session, run_id))
                pending = list(session.scalars(select(Step).where(Step.run_id == run_id, Step.status == "pending").order_by(Step.provider.desc())))
            for step in pending:
                outcome = tasks.execute_step(step.id, session_factory=factory, adapter_registry=registry)
                assert outcome["status"] == "persisted"
                if step.stage == "audit":
                    break
            if intercepted:
                break
        assert intercepted == [True]
    finally:
        event.remove(engine, "before_cursor_execute", fail_insert)
    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stage, run.report_version) == ("running", "audit", 0)
        audit = session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "audit")).one()
        assert audit.status == "succeeded"
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == audit.id)).one()
        assert attempt.status == "succeeded" and attempt.completed_at
        assert session.get(BudgetOperation, attempt.id).status == "settled"
    for _ in range(3):
        service.reconcile_once(session_factory=factory)
    with factory() as session:
        assert (session.get(Run, run_id).status, session.get(Run, run_id).report_version) == ("completed", 1)
        assert len(list(session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)))) == 1
        assert_sequences(session, run_id)
    assert sum(adapter.calls for adapter in registry.values()) == 6


@pytest.mark.parametrize("receipt_returns", [True, False])
def test_quarantine_during_inflight_call_retains_exposure_and_fences_content(factory, monkeypatch, receipt_returns):
    run_id = funded(factory, monkeypatch, "inflight")
    with factory.begin() as session:
        controller.advance_run(session, lock_work_run(session, run_id))
        intake = session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "intake")).one()
        step_id, provider = intake.id, intake.provider
    monkeypatch.setattr(tasks, "SessionLocal", factory)
    original = record_integrity.append_event
    raised = []

    def reject_publication(session, run, kind, payload):
        if run.id == run_id and kind == "report.published":
            raised.append(True)
            raise ArithmeticError(PRIVATE)
        return original(session, run, kind, payload)

    monkeypatch.setattr(record_integrity, "append_event", reject_publication)

    class Inflight(MeteredAdapter):
        def generate(self, request):
            response = super().generate(request)
            with factory.begin() as session:
                run = session.get(Run, run_id)
                run.active_seconds = 601
            service.reconcile_once(session_factory=factory)
            with factory() as observer:
                run = observer.get(Run, run_id)
                assert run.status == "failed" and run.stop_reason == "report_publication_blocked"
                attempt = observer.scalars(select(Attempt).where(Attempt.step_id == step_id)).one()
                assert attempt.status == "authorized" and attempt.completed_at is None
                assert observer.get(BudgetOperation, attempt.id).status == "reserved"
                assert observer.get(Step, step_id).status == "authorized"
            if not receipt_returns:
                raise KeyboardInterrupt()
            return response

    adapter = Inflight(provider)
    if receipt_returns:
        assert tasks.execute_step(step_id, session_factory=factory, adapter_registry={provider: adapter})["status"] == "late_result_fenced"
    else:
        with pytest.raises(KeyboardInterrupt):
            tasks.execute_step(step_id, session_factory=factory, adapter_registry={provider: adapter})
        with factory.begin() as session:
            session.get(Step, step_id).lease_expires_at = utcnow() - timedelta(seconds=1)
        service.reconcile_once(session_factory=factory)
    with factory() as session:
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == step_id)).one()
        assert attempt.completed_at
        ledger = session.get(BudgetOperation, attempt.id)
        assert ledger.status == ("settled" if receipt_returns else "unknown")
        assert attempt.status == ("succeeded" if receipt_returns else "unknown")
        assert session.get(Step, step_id).result_json is None
        assert session.get(Run, run_id).report_version == 0
        assert raised == [True]
        assert_sequences(session, run_id)
    assert adapter.calls == 1
