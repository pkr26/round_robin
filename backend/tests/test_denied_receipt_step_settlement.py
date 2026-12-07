"""Denied authenticated receipts settle only their original authorization."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
import socket

import pytest
from sqlalchemy import select, text

from backend.tests.test_orchestration import factory as factory, seed  # noqa: PLC0414
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Event, Meeting, Outbox, PolicyBucket, ReportVersion, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.operations.durability import mark_failure, storage_check
from round_robin.ops import set_policy_flag
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import BudgetDenied
from round_robin.orchestration.controller import advance_run, finalize_run
from round_robin.providers.base import ProviderFailure
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker import tasks


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("network calls forbidden")

    for target, attribute in ((socket.socket, "connect"), (socket.socket, "connect_ex"),
                              (socket, "create_connection"), (socket, "getaddrinfo")):
        monkeypatch.setattr(target, attribute, forbidden)


def prepared(factory, tmp_path, monkeypatch):
    factory.configure(info={"artifact_directory": tmp_path / "artifacts", "durability_control_directory": tmp_path / "control"})
    from dataclasses import replace as _live_profile_replace
    from round_robin.orchestration import configuration as _live_profile_configuration
    monkeypatch.setattr(_live_profile_configuration, "settings", _live_profile_replace(_live_profile_configuration.settings, execution_mode="live"))
    monkeypatch.setattr("round_robin.orchestration.configuration.verify_frozen_configuration", lambda _, **_kwargs: None)
    config = run_configuration(Settings(), "simulated")
    config.update(mode="live", funded=True)
    run_id = seed(factory, config=config)
    with factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked, policy.limit_usd = False, "10"
            policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}
        advance_run(session, lock_work_run(session, run_id))
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id))
        for item in session.scalars(select(Outbox).where(Outbox.run_id == run_id)):
            item.status = "done"
    return run_id, step_id


def provider_for(factory, step_id, after_send, outcome="success"):
    class Provider(SimulatedProvider):
        def conservative_bound(self, request):
            return Decimal("0.40")

        def generate(self, request):
            result = super().generate(request)
            after_send(request)
            if outcome != "success":
                raise ProviderFailure("timeout", retryable=True, may_have_sent=True,
                                      cost_usd=Decimal("0.25") if outcome == "reported_failure" else None,
                                      provider_request_id="synthetic_receipt")
            return replace(result, cost_usd=Decimal("0.25"), simulated=False, provider_request_id="synthetic_receipt")

    return Provider("openai")


@pytest.mark.parametrize("denial", ["dispatch_paused", "frozen_configuration_unavailable", "durability_compromised"])
@pytest.mark.parametrize("outcome", ["success", "reported_failure", "unknown_failure"])
def test_post_send_denial_settles_receipt_without_retry(factory, tmp_path, monkeypatch, denial, outcome):
    run_id, step_id = prepared(factory, tmp_path, monkeypatch)
    after = {"sent": False, "denied": False}
    original = tasks.check_eligible
    durability_receipt = denial == "durability_compromised"
    paused = denial == "dispatch_paused" or durability_receipt

    def eligibility(session, run, **kwargs):
        # Keep the independent non-pause denial. Pause cases use real persisted
        # gates below and must exercise the native receipt authority checks.
        if after["sent"] and not after["denied"]:
            after["denied"] = True
            raise BudgetDenied(denial)
        return original(session, run, **kwargs)

    if not paused:
        monkeypatch.setattr(tasks, "check_eligible", eligibility)

    def sent(request):
        after["sent"] = True
        if denial == "dispatch_paused":
            with factory.begin() as session:
                deployment, _ = lock_policies(session, "owner_test")
                deployment.metadata_json = {**deployment.metadata_json, "dispatch_locked": True}
        elif denial == "durability_compromised":
            assert mark_failure(factory, "artifact_storage_failed", artifact_directory=tmp_path / "artifacts", control_directory=tmp_path / "control")

    provider = provider_for(factory, step_id, sent, outcome)
    result = tasks.execute_step(step_id, session_factory=factory, adapter_registry={"openai": provider})
    assert result["status"] == ("persisted" if durability_receipt else "late_result_fenced") and provider.calls == 1
    known = outcome != "unknown_failure"
    retained = durability_receipt and outcome == "success"
    deferred_retry = durability_receipt and outcome != "success"
    expected_status = "succeeded" if retained else "pending" if deferred_retry else "failed"
    with factory() as session:
        step = session.get(Step, step_id)
        expected_error = None if retained else "timeout" if durability_receipt else denial
        assert (step.status, step.error_code, step.lease_owner, step.lease_expires_at) == (expected_status, expected_error, None, None)
        assert step.calls == 1 and step.infrastructure_claims == 1
        if not retained:
            assert step.result_json is None
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
        ledger = session.get(BudgetOperation, attempt.id)
        assert attempt.completed_at
        if retained:
            assert attempt.response_json == step.result_json
            assert attempt.response_json["output"]["summary"] and attempt.response_json["simulated"] is False
        elif durability_receipt:
            assert attempt.response_json == {
                "error_code": "timeout", "requested_model": "simulated-openai-v1",
                "reported_model": None, "reasoning_tokens": None,
                "provider_request_id": "synthetic_receipt", "provider_response_id": None,
                "provider_request_id_source": None,
            }
        else:
            assert attempt.response_json["content_discarded"] is True
        assert attempt.usage_certainty == ("reported" if known else "unknown")
        assert attempt.status == ("succeeded" if outcome == "success" else "failed" if known else "unknown")
        assert (ledger.status, ledger.settled_usd, ledger.reserved_usd) == ("settled" if known else "unknown", "0.25" if known else None, "0.40")
        failed = list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "step.failed")))
        content = list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "content.committed")))
        assert len(failed) == int(expected_status == "failed")
        if failed:
            assert failed[0].payload["error_code"] == expected_error and failed[0].payload["step_id"] == step_id
        assert len(content) == int(retained)
        if content:
            assert content[0].payload["step_id"] == step_id
        retries = list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "step.retry_scheduled")))
        assert len(retries) == int(deferred_retry)
        assert not list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "role.reassigned")))
        executions = list(session.scalars(select(Outbox).where(Outbox.run_id == run_id, Outbox.kind == "execute", Outbox.status.in_(["pending", "published"]))))
        assert len(executions) == int(deferred_retry)
        if deferred_retry:
            assert executions[0].payload["dispatch_generation"] == 1
            assert retries[0].payload["step_id"] == step_id
        advances = list(session.scalars(select(Outbox).where(Outbox.run_id == run_id, Outbox.kind == "advance", Outbox.status == "pending")))
        assert bool(advances) == (not deferred_retry)
        receipt = (attempt.status, attempt.completed_at, attempt.response_json, attempt.usage_certainty, ledger.status, ledger.settled_usd)
        event_ids = [row.id for row in failed], [row.id for row in content]
        assert len(list(session.scalars(select(Attempt).where(Attempt.step_id == step_id)))) == 1
        assert session.get(Run, run_id).status == ("running" if paused else "failed")
    duplicate = tasks.execute_step(step_id, session_factory=factory, adapter_registry={"openai": provider}, dispatch_generation=0)
    assert duplicate["status"] == ("stale_dispatch_generation" if deferred_retry else "settled")
    assert provider.calls == 1
    if denial == "durability_compromised":
        cleared = storage_check(factory, tmp_path / "artifacts", clear=True, control_directory=tmp_path / "control")
        assert cleared["durability_gate_cleared"] and not cleared["spending_unlocked"]
        with factory.begin() as session:
            advance_run(session, lock_work_run(session, run_id))
            assert session.get(Run, run_id).status == "running"
            assert session.get(Step, step_id).calls == session.get(Step, step_id).infrastructure_claims == 1
        assert provider.calls == 1
        set_policy_flag(factory, name="spending_locked", value=False)
    elif denial == "dispatch_paused":
        set_policy_flag(factory, name="dispatch_locked", value=False)
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
    with factory() as session:
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
        ledger = session.get(BudgetOperation, attempt.id)
        run = session.get(Run, run_id)
        assert run.status == ("running" if retained or deferred_retry else "failed")
        if retained:
            assert run.stage == "proposals" and session.get(Step, step_id).status == "succeeded"
        if deferred_retry:
            assert run.stage == "intake" and session.get(Step, step_id).status == "pending"
        assert (attempt.status, attempt.completed_at, attempt.response_json, attempt.usage_certainty, ledger.status, ledger.settled_usd) == receipt
        failed = list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "step.failed")))
        content = list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "content.committed")))
        assert len(failed) == int(expected_status == "failed") and len(content) == int(retained)
        assert ([row.id for row in failed], [row.id for row in content]) == event_ids
        assert len(list(session.scalars(select(Attempt).where(Attempt.step_id == step_id)))) == 1
        assert session.get(Step, step_id).calls == session.get(Step, step_id).infrastructure_claims == 1
    assert provider.calls == 1


@pytest.mark.parametrize("clear_before_return", [False, True], ids=["outage", "after-clear"])
def test_prior_dispatch_lock_fences_content_through_storage_recovery(factory, tmp_path, monkeypatch, clear_before_return):
    run_id, step_id = prepared(factory, tmp_path, monkeypatch)
    storage = {"artifact_directory": tmp_path / "artifacts", "control_directory": tmp_path / "control"}
    observations = []

    def sent(request):
        set_policy_flag(factory, name="dispatch_locked", value=True)
        recorded = mark_failure(factory, "artifact_storage_failed", **storage)
        with factory() as session:
            deployment = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
            prior_lock = deployment.metadata_json.get("durability_prior_dispatch_locked")
        cleared = storage_check(factory, clear=True, **storage) if clear_before_return else None
        observations.append((recorded, prior_lock, cleared))

    provider = provider_for(factory, step_id, sent)
    result = tasks.execute_step(step_id, session_factory=factory, adapter_registry={"openai": provider})
    assert len(observations) == 1
    recorded, prior_lock, cleared = observations[0]
    assert recorded is True and prior_lock is True
    if clear_before_return:
        assert cleared["durability_gate_cleared"] and not cleared["spending_unlocked"]
    assert result["status"] == "late_result_fenced" and provider.calls == 1
    with factory() as session:
        deployment = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
        assert deployment.metadata_json["dispatch_locked"] is True
        assert deployment.spending_locked is True
        step = session.get(Step, step_id)
        assert (step.status, step.error_code, step.result_json) == ("failed", "dispatch_paused", None)
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == step_id)).one()
        ledger = session.get(BudgetOperation, attempt.id)
        assert attempt.completed_at and attempt.response_json["content_discarded"] is True
        assert (ledger.status, ledger.settled_usd) == ("settled", "0.25")
        assert not list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type.in_(
            ["content.committed", "step.retry_scheduled", "role.reassigned"]))))
    assert tasks.execute_step(step_id, session_factory=factory, adapter_registry={"openai": provider})["status"] == "settled"
    assert provider.calls == 1


def test_expired_original_lease_allows_failure_settlement_only(factory, tmp_path, monkeypatch):
    run_id, step_id = prepared(factory, tmp_path, monkeypatch)

    def sent(request):
        with factory.begin() as session:
            session.get(Step, step_id).lease_expires_at = utcnow() - timedelta(seconds=1)

    provider = provider_for(factory, step_id, sent)
    result = tasks.execute_step(step_id, session_factory=factory, adapter_registry={"openai": provider})
    assert result["status"] == "late_result_fenced" and provider.calls == 1
    with factory() as session:
        step = session.get(Step, step_id)
        assert (step.status, step.error_code, step.lease_owner, step.lease_expires_at) == ("failed", "late_result_fenced", None, None)
        assert step.result_json is None
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
        assert attempt.completed_at and session.get(BudgetOperation, attempt.id).status == "settled"
        assert not list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type.in_(["content.committed", "step.retry_scheduled", "role.reassigned"]))))
    tasks.execute_step(step_id, session_factory=factory, adapter_registry={"openai": provider})
    assert provider.calls == 1


@pytest.mark.parametrize("damage", ["lease", "generation", "fence", "epoch", "iteration", "round", "provider", "stage", "run_stage", "role", "status", "meeting_owner"])
def test_denied_receipt_does_not_settle_changed_step_authority(factory, tmp_path, monkeypatch, damage):
    run_id, step_id = prepared(factory, tmp_path, monkeypatch)
    def sent(request):
        with factory.begin() as session:
            run, step = session.get(Run, run_id), session.get(Step, step_id)
            if damage == "lease": step.lease_owner = "replacement_lease"
            elif damage == "generation":
                run.recovery_generation += 1
                step.generation = run.recovery_generation
            elif damage == "fence": run.execution_fence += 1
            elif damage == "epoch": run.deployment_epoch += 1
            elif damage == "iteration":
                step.stage_iteration += 1
                run.configuration = {**run.configuration, "stage_iteration": step.stage_iteration}
            elif damage == "round": step.round += 1
            elif damage == "provider": step.provider = "google"
            elif damage == "stage": step.stage = "proposal"
            elif damage == "run_stage": run.stage = "proposals"
            elif damage == "role": step.role_slot_id = "replacement_role"
            elif damage == "status": step.status = "skipped"
            elif damage == "meeting_owner": session.get(Meeting, run.meeting_id).owner_id = "foreign_owner"
            deployment, _ = lock_policies(session, "owner_test")
            deployment.metadata_json = {**deployment.metadata_json, "dispatch_locked": True}

    provider = provider_for(factory, step_id, sent)
    result = tasks.execute_step(step_id, session_factory=factory, adapter_registry={"openai": provider})
    assert result["status"] == "late_result_fenced" and provider.calls == 1
    with factory() as session:
        step = session.get(Step, step_id)
        assert step.status == ("skipped" if damage == "status" else "authorized") and step.lease_owner and step.result_json is None
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
        assert attempt.completed_at and session.get(BudgetOperation, attempt.id).status == "settled"
        assert not list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type.in_(["step.failed", "content.committed", "step.retry_scheduled"]))))
        assert not list(session.scalars(select(Outbox).where(Outbox.run_id == run_id, Outbox.status.in_(["pending", "published"]))))
    tasks.execute_step(step_id, session_factory=factory, adapter_registry={"openai": provider})
    assert provider.calls == 1


@pytest.mark.parametrize("damage", ["ledger_owner", "attempt_lease", "attempt_configuration", "attempt_request"])
def test_denial_never_bypasses_immutable_receipt_identity(factory, tmp_path, monkeypatch, damage):
    run_id, step_id = prepared(factory, tmp_path, monkeypatch)

    def sent(request):
        with factory.begin() as session:
            attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
            if damage == "ledger_owner": session.get(BudgetOperation, attempt.id).owner_id = "foreign_owner"
            elif damage == "attempt_lease": attempt.lease_owner = "foreign_lease"
            elif damage == "attempt_configuration": attempt.configuration = {**attempt.configuration, "execution_fence": 999}
            elif damage == "attempt_request": attempt.request_json = {**attempt.request_json, "role": "foreign_role"}
            deployment, _ = lock_policies(session, "owner_test")
            deployment.metadata_json = {**deployment.metadata_json, "dispatch_locked": True}

    provider = provider_for(factory, step_id, sent)
    result = tasks.execute_step(step_id, session_factory=factory, adapter_registry={"openai": provider})
    assert result["status"] == "persistence_unconfirmed" and provider.calls == 1
    with factory() as session:
        step = session.get(Step, step_id)
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
        assert step.status == "authorized" and step.lease_owner
        assert attempt.completed_at is None and attempt.response_json is None
        assert session.get(BudgetOperation, attempt.id).status == "reserved"
        assert not list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "step.failed")))


@pytest.mark.parametrize("state", ["cancel_requested", "cancelled", "deleted", "unreadable"])
def test_denied_receipt_preserves_terminal_deleted_and_saved_state_fences(factory, tmp_path, monkeypatch, state):
    run_id, step_id = prepared(factory, tmp_path, monkeypatch)
    saved_reports = []

    def sent(request):
        with factory.begin() as session:
            run = lock_work_run(session, run_id)
            if state == "unreadable":
                session.execute(text("UPDATE steps SET result_json=:raw WHERE id=:id"), {"raw": '{"PRIVATE_SENTINEL":', "id": step_id})
            else:
                run.status, run.stop_reason = "cancel_requested", "user_cancellation"
                run.execution_fence += 1
                if state in {"cancelled", "deleted"}:
                    finalize_run(session, run)
                    saved_reports.extend(json.dumps(report.content, sort_keys=True) for report in session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)))
                if state == "deleted":
                    session.get(Meeting, run.meeting_id).deleted_at = utcnow()
                    run.stop_reason = "meeting_deleted"
            deployment, _ = lock_policies(session, "owner_test")
            deployment.metadata_json = {**deployment.metadata_json, "dispatch_locked": True}

    provider = provider_for(factory, step_id, sent, "unknown_failure")
    result = tasks.execute_step(step_id, session_factory=factory, adapter_registry={"openai": provider})
    assert result["status"] == ("receipt_persisted_state_unavailable" if state == "unreadable" else "late_result_fenced")
    assert provider.calls == 1
    with factory() as session:
        run = session.get(Run, run_id)
        assert run.status == ("failed" if state == "unreadable" else "cancel_requested" if state == "cancel_requested" else "cancelled")
        if state == "unreadable": assert run.configuration["saved_state_unavailable"] is True
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
        assert attempt.completed_at and attempt.usage_certainty == "unknown"
        assert session.get(BudgetOperation, attempt.id).status == "unknown"
        # A published terminal fence must classify already sent work as failed
        # while retaining its authenticated receipt and immutable saved report.
        assert session.scalar(select(Step.status).where(Step.id == step_id)) == ("authorized" if state in {"unreadable", "cancel_requested"} else "failed")
        if state in {"cancelled", "deleted"}:
            step = session.get(Step, step_id)
            assert step.error_code == "user_cancellation" and step.result_json is None
            assert step.lease_owner is None and step.lease_expires_at is None
        assert not list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type.in_(["step.failed", "content.committed", "step.retry_scheduled"]))))
        assert [json.dumps(report.content, sort_keys=True) for report in session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id))] == saved_reports
    tasks.execute_step(step_id, session_factory=factory, adapter_registry={"openai": provider})
    assert provider.calls == 1
