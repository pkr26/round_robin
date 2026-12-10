"""Independent denial-receipt transaction fault checks; synthetic providers only."""
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal

import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError

from backend.tests.test_orchestration import factory, seed
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Event, Outbox, Run, Step
from round_robin.database.services import lock_policies
from round_robin.operations.durability import mark_failure
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import ProviderFailure
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker import tasks


@pytest.mark.parametrize("usage", ["reported", "unknown"])
@pytest.mark.parametrize("boundary", ["savepoint_ack", "outer_ack", "failure_event_write", "advance_outbox_write"])
def test_paused_receipt_commit_faults_never_repeat_send_or_failure_event(factory, monkeypatch, tmp_path, usage, boundary):
    _paused_receipt_commit_fault(factory, monkeypatch, tmp_path, usage, boundary, durability=False)


@pytest.mark.parametrize("usage", ["reported", "unknown"])
@pytest.mark.parametrize("boundary", ["savepoint_ack", "outer_ack", "failure_event_write", "advance_outbox_write"])
def test_durability_receipt_commit_faults_never_repeat_send_or_receipt_event(factory, monkeypatch, tmp_path, usage, boundary):
    _paused_receipt_commit_fault(factory, monkeypatch, tmp_path, usage, boundary, durability=True)


def _paused_receipt_commit_fault(factory, monkeypatch, tmp_path, usage, boundary, *, durability):
    factory.configure(info={"artifact_directory": tmp_path / "artifacts", "durability_control_directory": tmp_path / "control"})
    from dataclasses import replace as _live_profile_replace
    from round_robin.orchestration import configuration as _live_profile_configuration
    monkeypatch.setattr(_live_profile_configuration, "settings", _live_profile_replace(_live_profile_configuration.settings, execution_mode="live"))
    monkeypatch.setattr("round_robin.orchestration.configuration.verify_frozen_configuration", lambda _, **_kwargs: None)
    configuration = run_configuration(Settings(provider_config_file=None), "simulated")
    configuration.update(mode="live", funded=True)
    run_id = seed(factory, suffix="independent_fault", config=configuration)
    with factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked, policy.limit_usd = False, "12"
            policy.metadata_json = {"daily_usd": "12", "monthly_usd": "60"}
        advance_run(session, lock_work_run(session, run_id))
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id))
        for work in session.scalars(select(Outbox).where(Outbox.run_id == run_id)):
            work.status = "done"
    armed, fired = [], []

    class Provider(SimulatedProvider):
        def conservative_bound(self, request):
            return Decimal("0.67")

        def generate(self, request):
            result = super().generate(request)
            if durability:
                assert mark_failure(factory, "artifact_storage_failed", artifact_directory=tmp_path / "artifacts",
                                    control_directory=tmp_path / "control")
            else:
                with factory.begin() as session:
                    deployment, _ = lock_policies(session, "owner_test")
                    deployment.metadata_json = {**deployment.metadata_json, "dispatch_locked": True}
            armed.append(True)
            if usage == "unknown":
                raise ProviderFailure("independent_timeout", may_have_sent=True)
            return replace(result, simulated=False, cost_usd=Decimal("0.31"))

    provider = Provider("openai")

    def ack_fault(session):
        if armed and not fired and session.in_nested_transaction() == (boundary == "savepoint_ack"):
            fired.append(boundary)
            raise OperationalError("independent acknowledgement loss", {}, Exception("synthetic"))

    def write_fault(connection, cursor, statement, parameters, context, executemany):
        # This boundary covers either receipt event in the durability cases.
        target = "INSERT INTO events" if boundary == "failure_event_write" else "INSERT INTO outbox"
        if armed and not fired and statement.startswith(target):
            fired.append(boundary)
            raise OperationalError("independent transaction write loss", {}, Exception("synthetic"))

    engine = factory.kw["bind"]
    if boundary.endswith("ack"):
        event.listen(factory.class_, "after_commit", ack_fault)
    else:
        event.listen(engine, "before_cursor_execute", write_fault)
    try:
        result = tasks.execute_step(step_id, session_factory=factory, adapter_registry={"openai": provider})
    finally:
        if boundary.endswith("ack"):
            event.remove(factory.class_, "after_commit", ack_fault)
        else:
            event.remove(engine, "before_cursor_execute", write_fault)
    assert fired == [boundary], (boundary, result)
    expected_status = "persisted" if durability else "late_result_fenced"
    assert result["status"] in {expected_status, "already_persisted"}, result
    assert provider.calls == 1
    retained = durability and usage == "reported"
    error_code = None if retained else "independent_timeout" if durability else "dispatch_paused"
    with factory() as session:
        step = session.get(Step, step_id)
        assert (step.status, step.error_code, step.lease_owner, step.lease_expires_at) == (
            "succeeded" if retained else "failed", error_code, None, None)
        assert step.calls == 1 and step.infrastructure_claims == 1
        if not retained:
            assert step.result_json is None
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == step_id)).one()
        ledger = session.get(BudgetOperation, attempt.id)
        assert attempt.completed_at and attempt.usage_certainty == usage
        assert attempt.status == ("succeeded" if usage == "reported" else "unknown")
        if retained:
            assert attempt.response_json == step.result_json
            assert attempt.response_json["output"]["summary"]
            assert attempt.response_json["simulated"] is False
        elif durability:
            assert attempt.response_json == {
                "error_code": "independent_timeout", "requested_model": "simulated-openai-v1",
                "reported_model": None, "reasoning_tokens": None,
                "provider_request_id": None, "provider_response_id": None,
                "provider_request_id_source": None,
            }
        else:
            assert attempt.response_json["content_discarded"] is True
        assert ledger.status == ("settled" if usage == "reported" else "unknown")
        assert ledger.reserved_usd == "0.67"
        assert ledger.settled_usd == ("0.31" if usage == "reported" else None)
        assert session.get(Run, run_id).status == "running"
        failures = list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "step.failed")))
        content = list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "content.committed")))
        assert len(failures) == int(not retained)
        assert len(content) == int(retained)
        if failures:
            assert failures[0].payload["step_id"] == step_id
            assert failures[0].payload["error_code"] == error_code
        if content:
            assert content[0].payload["step_id"] == step_id
        assert not list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type.in_(["step.retry_scheduled", "role.reassigned"]))))
        assert not list(session.scalars(select(Outbox).where(Outbox.step_id == step_id, Outbox.kind == "execute", Outbox.status.in_(["pending", "published"]))))
        before = deepcopy((step.status, step.error_code, step.calls, step.infrastructure_claims, step.result_json,
            attempt.status, attempt.completed_at, attempt.response_json, attempt.usage_certainty,
            ledger.status, ledger.reserved_usd, ledger.settled_usd,
            [row.id for row in failures], [row.id for row in content]))
    assert tasks.execute_step(step_id, session_factory=factory, adapter_registry={"openai": provider})["status"] == "settled"
    assert provider.calls == 1
    with factory() as session:
        step = session.get(Step, step_id)
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == step_id)).one()
        ledger = session.get(BudgetOperation, attempt.id)
        failures = list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "step.failed")))
        content = list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "content.committed")))
        assert (step.status, step.error_code, step.calls, step.infrastructure_claims, step.result_json,
            attempt.status, attempt.completed_at, attempt.response_json, attempt.usage_certainty,
            ledger.status, ledger.reserved_usd, ledger.settled_usd,
            [row.id for row in failures], [row.id for row in content]) == before
        assert len(list(session.scalars(select(Attempt).where(Attempt.step_id == step_id)))) == 1
        assert len(list(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id, BudgetOperation.kind == "model")))) == 1
