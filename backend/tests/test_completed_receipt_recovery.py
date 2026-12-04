"""Completed receipts and ambiguous leases cannot retain admission forever."""

from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified

from backend.tests.test_orchestration import drain, factory, seed
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Event, Meeting, Outbox, Owner, PreflightRecord, ReportVersion, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.dispatcher.service import reconcile_once
from round_robin.operations.durability import mark_failure, storage_check
from round_robin.ops import set_policy_flag
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import ProviderFailure
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker.tasks import execute_step


def legacy_receipt(factory, monkeypatch, outcome="success", *, storage_directory=None):
    """Reconstruct a historical receipt or exercise retention during storage recovery."""
    if storage_directory is not None:
        factory.configure(info={"artifact_directory": storage_directory / "artifacts",
                                "durability_control_directory": storage_directory / "control"})
    monkeypatch.setattr("round_robin.orchestration.configuration.verify_frozen_configuration", lambda _, **_kwargs: None)
    configuration = run_configuration(Settings(provider_config_file=None), "simulated")
    configuration.update(mode="live", funded=True)
    run_id = seed(factory, config=configuration)
    with factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked, policy.limit_usd = False, "10"
            policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}
        advance_run(session, lock_work_run(session, run_id))
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id))
    authorization = {}

    class PausedAdapter(SimulatedProvider):
        def conservative_bound(self, request):
            return Decimal("0.12")

        def generate(self, request):
            result = super().generate(request)
            with factory.begin() as session:
                step = session.get(Step, step_id)
                authorization["lease"] = step.lease_owner
                if storage_directory is None:
                    deployment, _ = lock_policies(session, "owner_test")
                    deployment.metadata_json = {**deployment.metadata_json, "dispatch_locked": True}
            if storage_directory is not None:
                assert mark_failure(factory, "artifact_storage_failed",
                                    artifact_directory=storage_directory / "artifacts",
                                    control_directory=storage_directory / "control")
            if outcome == "reported_failure":
                raise ProviderFailure("provider_rejected_request", cost_usd=Decimal("0.04"))
            if outcome == "unknown":
                raise ProviderFailure("timeout", retryable=True)
            if outcome == "not_sent":
                raise ProviderFailure("connection_failure", may_have_sent=False)
            return replace(result, simulated=False, cost_usd=Decimal("0.04"))

    adapter = PausedAdapter("openai")
    execute_step(step_id, session_factory=factory, adapter_registry={"openai": adapter})
    assert adapter.calls == 1
    with factory.begin() as session:
        run, step = session.get(Run, run_id), session.get(Step, step_id)
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == step_id)).one()
        assert run.status == "running"
        assert attempt.completed_at
        if storage_directory is not None:
            assert step.status == "succeeded" and step.result_json == attempt.response_json
            assert attempt.response_json["output"]["summary"]
            return run_id, step_id, attempt.id, adapter
        assert attempt.response_json["content_discarded"] is True
        step.status, step.error_code, step.result_json = "authorized", None, None
        step.lease_owner, step.lease_expires_at = authorization["lease"], utcnow() - timedelta(seconds=1)
        for work in session.scalars(select(Outbox).where(Outbox.step_id == step_id, Outbox.kind == "execute")):
            work.status = "done"
        attempt_id = attempt.id
    return run_id, step_id, attempt_id, adapter


def receipt_snapshot(session, attempt_id):
    attempt, ledger = session.get(Attempt, attempt_id), session.get(BudgetOperation, attempt_id)
    return deepcopy((attempt.status, attempt.completed_at, attempt.usage_certainty, attempt.settled_usd,
                     attempt.request_json, attempt.response_json, attempt.configuration, attempt.lease_owner,
                     ledger.owner_id, ledger.run_id, ledger.kind, ledger.status, ledger.reserved_usd, ledger.settled_usd))


@pytest.mark.parametrize("outcome", ["success", "reported_failure", "unknown", "not_sent"])
def test_reconciler_settles_only_the_step_of_a_completed_current_receipt(factory, monkeypatch, outcome):
    run_id, step_id, attempt_id, adapter = legacy_receipt(factory, monkeypatch, outcome)
    with factory() as session:
        before = receipt_snapshot(session, attempt_id)
        prior_failures = len(list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "step.failed"))))
    for _ in range(3):
        reconcile_once(session_factory=factory)
        execute_step(step_id, session_factory=factory, adapter_registry={"openai": adapter})
    with factory() as session:
        step = session.get(Step, step_id)
        assert step.status == "failed"
        assert step.lease_owner is None and step.lease_expires_at is None
        assert step.result_json is None
        assert receipt_snapshot(session, attempt_id) == before
        assert session.get(Run, run_id).status == "running"  # operator pause remains engaged
        assert len(list(session.scalars(select(Attempt).where(Attempt.step_id == step_id)))) == 1
        failures = list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "step.failed")))
        assert len(failures) == prior_failures + 1
        assert all(event.payload["step_id"] == step_id for event in failures)
        assert not list(session.scalars(select(Outbox).where(Outbox.step_id == step_id, Outbox.kind == "execute", Outbox.status == "pending")))
    assert adapter.calls == 1


@pytest.mark.parametrize("damage", [
    "attempt_run", "attempt_provider", "lease", "missing_lease", "generation", "epoch", "fence",
    "float_fence", "mode", "model", "pricing", "request_stage", "request_role", "not_discarded",
    "ledger_owner", "ledger_kind", "ledger_bound", "ledger_cost", "ledger_reserved", "missing_ledger",
])
def test_completed_receipt_recovery_refuses_ambiguous_authorization(factory, monkeypatch, damage):
    run_id, step_id, attempt_id, adapter = legacy_receipt(factory, monkeypatch)
    with factory.begin() as session:
        attempt, ledger = session.get(Attempt, attempt_id), session.get(BudgetOperation, attempt_id)
        if damage == "attempt_run": attempt.run_id = "foreign_run"
        elif damage == "attempt_provider": attempt.provider = "anthropic"
        elif damage == "lease": attempt.lease_owner = "other_lease"
        elif damage == "missing_lease": attempt.lease_owner = None
        elif damage == "generation": attempt.recovery_generation += 1
        elif damage == "epoch": attempt.authorization_epoch += 1
        elif damage == "fence": attempt.configuration = {**attempt.configuration, "execution_fence": 123}
        elif damage == "float_fence":
            attempt.configuration = {**attempt.configuration, "execution_fence": float(attempt.configuration["execution_fence"])}
            flag_modified(attempt, "configuration")
        elif damage in {"mode", "model", "pricing"}:
            key = "pricing_version" if damage == "pricing" else damage
            attempt.configuration = {**attempt.configuration, key: "other_value"}
        elif damage in {"request_stage", "request_role"}:
            key = "stage" if damage == "request_stage" else "role"
            attempt.request_json = {**attempt.request_json, key: "other_value"}
        elif damage == "not_discarded": attempt.response_json = {"content_discarded": 1}
        elif damage == "ledger_owner": ledger.owner_id = "foreign_owner"
        elif damage == "ledger_kind": ledger.kind = "search"
        elif damage == "ledger_bound": ledger.reserved_usd = "0.01"
        elif damage == "ledger_cost": ledger.settled_usd = "0.03"
        elif damage == "ledger_reserved": ledger.status, ledger.settled_usd = "reserved", None
        elif damage == "missing_ledger": session.delete(ledger)
        lease = session.get(Step, step_id).lease_owner
        prior_failures = len(list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "step.failed"))))
    reconcile_once(session_factory=factory)
    with factory() as session:
        step = session.get(Step, step_id)
        assert step.status == "authorized" and step.lease_owner == lease
        assert session.get(Run, run_id).status == "running"
        assert not list(session.scalars(select(Outbox).where(Outbox.step_id == step_id, Outbox.kind == "execute", Outbox.status == "pending")))
        assert len(list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "step.failed")))) == prior_failures
    assert adapter.calls == 1


@pytest.mark.parametrize("receipt", ["missing", "misbound"])
def test_deadline_releases_admission_despite_ambiguous_expired_authorization(factory, receipt):
    run_id = seed(factory)
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
        run = session.get(Run, run_id)
        run.active_started_at = utcnow() - timedelta(minutes=12)
        step = session.scalars(select(Step).where(Step.run_id == run_id)).one()
        step.status, step.lease_owner, step.lease_expires_at = "authorized", "lost", utcnow() - timedelta(seconds=1)
        if receipt == "misbound":
            session.add(Attempt(id="ambiguous_attempt", run_id=run_id, step_id=step.id, provider="anthropic", status="authorized",
                                lease_owner="foreign_lease", reserved_usd="0.12", authorized_at=utcnow() - timedelta(seconds=151)))
            session.add(BudgetOperation(id="ambiguous_attempt", run_id=run_id, owner_id=run.owner_id, kind="model", status="reserved",
                                        reserved_usd="0.12", metadata_json={"model_call": True}))
    waiting = seed(factory, suffix="waiting_owner")
    with factory.begin() as session:
        session.add(Owner(id="different_owner"))
        session.get(Run, waiting).owner_id = "different_owner"
        session.get(Meeting, "meeting_waiting_owner").owner_id = "different_owner"
        session.get(PreflightRecord, "preflight_waiting_owner").owner_id = "different_owner"
    for _ in range(3):
        reconcile_once(session_factory=factory)
    with factory() as session:
        expired = session.get(Run, run_id)
        assert expired.status == "failed" and expired.stop_reason == "active_deadline_exceeded"
        report = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one()
        frozen_report = deepcopy(report.content)
        if receipt == "misbound":
            ledger = session.get(BudgetOperation, "ambiguous_attempt")
            assert (ledger.status, ledger.reserved_usd, ledger.settled_usd) == ("reserved", "0.12", None)
            assert report.content["usage"]["status"] == "unknown"
            assert "ambiguous_attempt" in report.content["usage"]["unknown_operation_ids"]
    drain(factory)
    with factory() as session:
        assert session.get(Run, waiting).status == "completed"
        assert session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one().content == frozen_report


def test_valid_original_lease_durability_pause_keeps_paid_content_once(factory, monkeypatch, tmp_path):
    run_id, step_id, attempt_id, adapter = legacy_receipt(factory, monkeypatch, storage_directory=tmp_path)
    with factory() as session:
        before = receipt_snapshot(session, attempt_id)
        step = session.get(Step, step_id)
        assert step.status == "succeeded" and step.calls == step.infrastructure_claims == 1
        assert step.result_json["output"]["summary"]
        assert session.get(Attempt, attempt_id).settled_usd == "0.04"
        assert session.get(BudgetOperation, attempt_id).status == "settled"
        assert session.get(BudgetOperation, attempt_id).reserved_usd == "0.12"
        assert session.get(BudgetOperation, attempt_id).settled_usd == "0.04"
        content = list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "content.committed")))
        assert len(content) == 1 and content[0].payload["step_id"] == step_id
        assert not list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type.in_(["step.failed", "step.retry_scheduled", "role.reassigned"]))))
    assert execute_step(step_id, session_factory=factory, adapter_registry={"openai": adapter})["status"] == "settled"
    assert adapter.calls == 1
    cleared = storage_check(factory, tmp_path / "artifacts", clear=True, control_directory=tmp_path / "control")
    assert cleared["durability_gate_cleared"] and not cleared["spending_unlocked"]
    set_policy_flag(factory, name="spending_locked", value=False)
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
    with factory() as session:
        assert session.get(Run, run_id).status == "running" and session.get(Run, run_id).stage == "proposals"
        assert receipt_snapshot(session, attempt_id) == before
        assert len(list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "content.committed")))) == 1
        assert len(list(session.scalars(select(Attempt).where(Attempt.step_id == step_id)))) == 1
