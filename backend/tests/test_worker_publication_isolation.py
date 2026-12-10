"""Report construction cannot undo an acknowledged provider receipt."""

from dataclasses import replace
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError

from backend.tests.test_orchestration import elapse_retry_wait, factory, seed
from backend.tests.test_providers import configuration as provider_configuration, response_for
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Event, Outbox, ReportVersion, Run, Step
from round_robin.database.services import lock_policies
from round_robin.dispatcher import service
from round_robin.orchestration import controller
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import BudgetDenied
from round_robin.providers.base import ProviderFailure
from round_robin.providers.http import HTTPProvider
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker import tasks


def _funded_run(factory, monkeypatch):
    # The owned temporary database uses synthetic prices and adapters only.
    # No operator file or real credential is needed for this receipt test.
    from round_robin.orchestration import configuration as runtime_configuration
    monkeypatch.setattr(runtime_configuration, "settings", replace(runtime_configuration.settings, execution_mode="live"))
    monkeypatch.setattr("round_robin.orchestration.configuration.verify_frozen_configuration", lambda _: None)
    configuration = run_configuration(Settings(provider_config_file=None), "simulated")
    configuration.update(mode="live", funded=True)
    run_id = seed(factory, config=configuration)
    with factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked, policy.limit_usd = False, "10"
            policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}
    return run_id


class SyntheticReceipt(SimulatedProvider):
    def conservative_bound(self, request):
        return Decimal("0.10")

    def generate(self, request):
        result = super().generate(request)
        return replace(result, cost_usd=Decimal("0.07"), simulated=False, provider_request_id=f"synthetic-{request.step_id}")


def _audit_ready(factory, run_id, registry):
    for _ in range(12):
        with factory.begin() as session:
            controller.advance_run(session, lock_work_run(session, run_id))
            pending = list(session.scalars(select(Step).where(Step.run_id == run_id, Step.status == "pending")))
        for step in pending:
            if step.stage == "audit":
                return step.id
            elapse_retry_wait(factory, step.id)
            assert tasks.execute_step(step.id, session_factory=factory, adapter_registry=registry)["status"] == "persisted"
    raise AssertionError("Synthetic run never reached audit")


@pytest.mark.parametrize("outcome", ["success", "reported_failure", "unknown_failure"])
def test_publication_failure_observes_committed_receipt_and_never_resends(factory, monkeypatch, outcome):
    run_id = _funded_run(factory, monkeypatch)
    registry = {name: SyntheticReceipt(name) for name in ("openai", "anthropic", "google")}
    audit_id = _audit_ready(factory, run_id, registry)
    with factory() as session:
        audit_provider = session.get(Step, audit_id).provider

    class AuditReceipt(SyntheticReceipt):
        def generate(self, request):
            result = super().generate(request)
            if outcome != "success":
                raise ProviderFailure("refusal", may_have_sent=True,
                    cost_usd=Decimal("0.07") if outcome == "reported_failure" else None,
                    provider_request_id="synthetic-audit-refusal")
            return result

    adapter = AuditReceipt(audit_provider)
    registry[audit_provider] = adapter
    observed = []

    def reject_report(*_args, **_kwargs):
        # A separate connection can see the paid outcome before T3 starts.
        with factory() as observer:
            attempt = observer.scalars(select(Attempt).where(Attempt.step_id == audit_id)).one()
            ledger = observer.get(BudgetOperation, attempt.id)
            step = observer.get(Step, audit_id)
            observed.append((attempt.completed_at is not None, attempt.status,
                attempt.usage_certainty, ledger.status, ledger.settled_usd, bool(step.result_json)))
        raise ValueError("PRIVATE_SENTINEL report-builder failure")

    monkeypatch.setattr(controller, "build_report", reject_report)
    assert tasks.execute_step(audit_id, session_factory=factory, adapter_registry=registry)["status"] == "persisted"
    assert observed == [(True,
        "succeeded" if outcome == "success" else "unknown" if outcome == "unknown_failure" else "failed",
        "unknown" if outcome == "unknown_failure" else "reported",
        "unknown" if outcome == "unknown_failure" else "settled",
        None if outcome == "unknown_failure" else "0.07", outcome == "success")]
    assert tasks.execute_step(audit_id, session_factory=factory, adapter_registry=registry)["status"] == "settled"
    assert adapter.calls == 1
    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stage, run.stop_reason) == ("failed", "finished", "report_publication_blocked")
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == audit_id)).one()
        assert attempt.response_json and attempt.provider_request_id
        diagnostic = session.scalars(select(Event).where(Event.run_id == run_id,
            Event.event_type == "run.report_publication_blocked")).one()
        assert "PRIVATE_SENTINEL" not in str(diagnostic.payload)


@pytest.mark.parametrize("delivery", ["matching", "new_fence", "new_generation", "boolean_fence", "partial_binding"])
def test_policy_finalization_reason_and_binding_survive_deferred_delivery(factory, monkeypatch, delivery):
    run_id = seed(factory)
    registry = {name: SimulatedProvider(name) for name in ("openai", "anthropic", "google")}
    audit_id = _audit_ready(factory, run_id, registry)
    with factory.begin() as session:
        synthesizer = session.scalar(select(Step.provider).where(Step.run_id == run_id, Step.stage == "synthesis"))
        session.get(Step, audit_id).provider = synthesizer
        run = session.get(Run, run_id)
        binding = {"execution_fence": run.execution_fence, "recovery_generation": run.recovery_generation}
    with monkeypatch.context() as patch:
        patch.setattr(tasks, "_progress_committed_run", lambda *_args, **_kwargs: None)
        result = tasks.execute_step(audit_id, session_factory=factory, adapter_registry=registry)
    assert result == {"status": "policy_blocked", "code": "independent_auditor_unavailable"}
    with factory() as session:
        intent = session.scalars(select(Outbox).where(Outbox.run_id == run_id, Outbox.kind == "finalize")).one()
        payload = intent.payload
        assert payload == {"run_id": run_id, "reason": "independent_auditor_unavailable", **binding}
        assert session.get(Run, run_id).status == "running"
        assert session.scalar(select(Attempt.id).where(Attempt.step_id == audit_id)) is None
    monkeypatch.setattr(tasks, "SessionLocal", factory)
    delivered = []
    assert service.dispatch_once(session_factory=factory, sender=lambda *args: delivered.append(args)) > 0
    finalizations = [argument for kind, argument in delivered if kind == "finalize"]
    assert finalizations == [payload]
    argument = dict(finalizations[0])
    if delivery in {"new_fence", "new_generation"}:
        # This bounded fixture models the saved generation change made by an
        # explicit retry/recovery while an older broker delivery is delayed.
        with factory.begin() as session:
            run = session.get(Run, run_id)
            if delivery == "new_fence":
                run.execution_fence += 1
            else:
                run.recovery_generation += 1
    elif delivery == "boolean_fence":
        argument["execution_fence"] = bool(argument["execution_fence"])
    elif delivery == "partial_binding":
        del argument["recovery_generation"]
    with factory() as session:
        run = session.get(Run, run_id)
        before = {column.name: getattr(run, column.name) for column in Run.__table__.columns}
        before_events = list(session.scalars(select(Event.id).where(Event.run_id == run_id).order_by(Event.sequence)))
    expected = "finalized" if delivery == "matching" else "stale_finalization"
    assert tasks.finalize_task(argument) == {"status": expected}
    with factory() as session:
        run = session.get(Run, run_id)
        if delivery == "matching":
            assert run.stage == "finished" and run.stop_reason == "independent_auditor_unavailable"
        else:
            after = {column.name: getattr(run, column.name) for column in Run.__table__.columns}
            assert after == before
            assert list(session.scalars(select(Event.id).where(Event.run_id == run_id).order_by(Event.sequence))) == before_events
            assert session.scalar(select(ReportVersion.id).where(ReportVersion.run_id == run_id)) is None


def test_http_audit_receipt_is_committed_before_publication_gate_failure(factory, monkeypatch):
    run_id = _funded_run(factory, monkeypatch)
    registry = {name: SyntheticReceipt(name) for name in ("openai", "anthropic", "google")}
    audit_id = _audit_ready(factory, run_id, registry)
    with factory() as session:
        provider = session.get(Step, audit_id).provider
    config = provider_configuration(provider)
    config["pricing"][provider]["billable_output_bound_tokens"] = 8192
    packets = []
    requests = []

    def respond(wire):
        requests.append(wire)
        content = SimulatedProvider(provider).generate(packets[-1]).output.model_dump(mode="json")
        body = response_for(provider, content)
        if provider == "google":
            body["usageMetadata"] = {"promptTokenCount": 10000, "totalTokenCount": 15000}
        else:
            body["usage"] = {"input_tokens": 10000, "output_tokens": 5000}
        return httpx.Response(200, headers={"x-request-id": "synthetic-http-audit"}, json=body)

    class OfflineHTTP(HTTPProvider):
        def generate(self, request):
            packets.append(request)
            return super().generate(request)

    registry[provider] = OfflineHTTP(provider, config, api_key="synthetic-offline",
        transport=httpx.MockTransport(respond))
    observed = []

    def reject_report(*_args, **_kwargs):
        with factory() as observer:
            attempt = observer.scalars(select(Attempt).where(Attempt.step_id == audit_id)).one()
            ledger = observer.get(BudgetOperation, attempt.id)
            observed.append((attempt.status, attempt.completed_at is not None,
                attempt.provider_request_id, attempt.settled_usd, ledger.status, ledger.settled_usd))
        raise ValueError("synthetic publication gate failure")

    monkeypatch.setattr(controller, "build_report", reject_report)
    assert tasks.execute_step(audit_id, session_factory=factory, adapter_registry=registry)["status"] == "persisted"
    assert observed == [("succeeded", True, "synthetic-http-audit", "0.07", "settled", "0.07")]
    assert tasks.execute_step(audit_id, session_factory=factory, adapter_registry=registry)["status"] == "settled"
    assert len(requests) == len(packets) == 1
    with factory() as session:
        run = session.get(Run, run_id)
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == audit_id)).one()
        assert run.stop_reason == "report_publication_blocked"
        assert attempt.response_json["actual_provider"] == provider
        assert attempt.response_json["simulated"] is False


@pytest.mark.parametrize("acknowledgment", ["recovered", "unconfirmed"])
def test_receipt_commit_ack_uncertainty_needs_confirmation_before_progress(factory, monkeypatch, acknowledgment):
    run_id = _funded_run(factory, monkeypatch)
    with factory.begin() as session:
        controller.advance_run(session, lock_work_run(session, run_id))
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id))
    armed = []

    class Receipt(SyntheticReceipt):
        def generate(self, request):
            result = super().generate(request)
            armed.append(True)
            return result

    provider = Receipt("openai")
    lost = []

    def lose_outer_ack(session):
        if armed and not session.in_nested_transaction() and (not lost or acknowledgment == "unconfirmed"):
            lost.append(True)
            raise OperationalError("synthetic lost receipt acknowledgment", {}, Exception("synthetic"))

    progressed = []
    monkeypatch.setattr(tasks, "_progress_committed_run", lambda *args, **kwargs: progressed.append(args))
    event.listen(factory.class_, "after_commit", lose_outer_ack)
    try:
        result = tasks.execute_step(step_id, session_factory=factory, adapter_registry={"openai": provider})
    finally:
        event.remove(factory.class_, "after_commit", lose_outer_ack)
    assert lost
    if acknowledgment == "recovered":
        assert result["status"] == "already_persisted" and len(progressed) == 1
    else:
        assert result["status"] == "persistence_unconfirmed" and not progressed
    with factory() as session:
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == step_id)).one()
        ledger = session.get(BudgetOperation, attempt.id)
        assert attempt.completed_at is not None and ledger.status == "settled" and ledger.settled_usd == "0.07"
        assert session.scalar(select(Outbox.id).where(Outbox.run_id == run_id, Outbox.kind == "advance",
            Outbox.status.in_(["pending", "published"]))) is not None
        assert session.get(Run, run_id).stage == "intake"
    tasks.execute_step(step_id, session_factory=factory, adapter_registry={"openai": provider})
    assert provider.calls == 1
    assert len(progressed) == (1 if acknowledgment == "recovered" else 0)


def test_rolled_back_receipt_does_not_execute_stale_finalization(factory, monkeypatch):
    run_id = seed(factory)
    with factory.begin() as session:
        controller.advance_run(session, lock_work_run(session, run_id))
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id))
    sent = []
    clock_failure = []
    write_failure = []
    original_elapsed = tasks.active_elapsed

    class Provider(SimulatedProvider):
        def generate(self, request):
            result = super().generate(request)
            sent.append(True)
            return result

    def one_unreliable_clock(run, now=None):
        if sent and not clock_failure:
            clock_failure.append(True)
            raise BudgetDenied("clock_regression")
        return original_elapsed(run, now=now)

    def rollback_first_receipt(_connection, _cursor, statement, _parameters, _context, _executemany):
        if sent and not write_failure and statement.startswith("UPDATE attempts") and "response_json" in statement:
            write_failure.append(True)
            raise OperationalError("synthetic receipt write failure", {}, Exception("synthetic"))

    monkeypatch.setattr(tasks, "active_elapsed", one_unreliable_clock)
    engine = factory.kw["bind"]
    event.listen(engine, "before_cursor_execute", rollback_first_receipt)
    provider = Provider("openai")
    try:
        result = tasks.execute_step(step_id, session_factory=factory, adapter_registry={"openai": provider})
    finally:
        event.remove(engine, "before_cursor_execute", rollback_first_receipt)
    assert result["status"] == "persisted" and provider.calls == 1 and clock_failure and write_failure
    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stage, run.stop_reason) == ("running", "proposals", None)
        assert not run.configuration.get("active_clock_invalid")
        assert session.scalar(select(Outbox.id).where(Outbox.run_id == run_id, Outbox.kind == "finalize")) is None
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == step_id)).one()
        assert attempt.completed_at is not None and session.get(BudgetOperation, attempt.id).status == "settled"
