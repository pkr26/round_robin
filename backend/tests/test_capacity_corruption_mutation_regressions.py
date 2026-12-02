from datetime import timedelta

import pytest
from round_robin.database.models import Attempt, BudgetOperation, Run, Step, utcnow
from round_robin.database.visual_models import DesignOperation, DesignSession
from round_robin.orchestration import admission
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker.tasks import execute_step
from round_robin.visual.capacity import image_capacity_expiry
from round_robin.visual.iterations import VisualLimit
from sqlalchemy import select

from backend.tests.test_orchestration import factory as factory  # noqa: PLC0414
from backend.tests.test_orchestration import seed


def setup_intake_with_visual_record(factory, payload):
    run_id = seed(factory)
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
        run = session.get(Run, run_id)
        session.add(DesignSession(id="design_synthetic", meeting_id=run.meeting_id, owner_id=run.owner_id, mode="diagram", frozen_brief={}))
        session.flush()
        session.add(DesignOperation(id="synthetic_visual_operation", session_id="design_synthetic", provider="google", payload=payload))
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))
    return run_id, step_id


@pytest.mark.parametrize("payload", [None, [], {"status": "authorized"}, {"status": "authorized", "lease_expires_at": "invalid"}, {}])
def test_uninspectable_capacity_before_authorization_fails_without_provider_call(factory, payload):
    run_id, step_id = setup_intake_with_visual_record(factory, payload)
    provider = SimulatedProvider("openai")
    result = execute_step(step_id, session_factory=factory, adapter_registry={"openai": provider})
    assert result["status"] == "persisted"
    assert provider.calls == 1
    with factory() as session:
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == step_id)).one()
        assert attempt.completed_at is not None and attempt.status == "succeeded"
        operations = list(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id, BudgetOperation.kind == "model")))
        assert len(operations) == 1 and operations[0].id == attempt.id and operations[0].status == "settled"
        assert session.get(Step, step_id).status == "succeeded" and session.get(Step, step_id).calls == 1
        assert session.get(Run, run_id).stop_reason is None
        assert session.get(DesignOperation, "synthetic_visual_operation").payload == payload
        with pytest.raises(VisualLimit):
            image_capacity_expiry(session, session.get(DesignOperation, "synthetic_visual_operation"),
                                  session.get(DesignSession, "design_synthetic"))


@pytest.mark.parametrize("status", ["queued", "reserved", "completed", "failed", "fenced", "released"])
def test_inspectable_inactive_visual_records_do_not_consume_capacity(factory, status):
    _, step_id = setup_intake_with_visual_record(factory, {"kind": "vision", "status": status})
    provider = SimulatedProvider("openai")
    result = execute_step(step_id, session_factory=factory, adapter_registry={"openai": provider})
    assert result["status"] == "persisted" and provider.calls == 1
    with factory() as session:
        operation = session.get(DesignOperation, "synthetic_visual_operation")
        assert image_capacity_expiry(session, operation, session.get(DesignSession, "design_synthetic")) is None
        assert operation.payload == {"kind": "vision", "status": status}


@pytest.mark.parametrize("seconds,expected", [(-1, 0), (30, 30)])
def test_well_formed_authorized_visual_lease_uses_its_remaining_time(factory, monkeypatch, seconds, expected):
    now = utcnow()
    setup_intake_with_visual_record(factory, {"kind": "vision", "status": "authorized", "lease_expires_at": (now + timedelta(seconds=seconds)).isoformat()})
    monkeypatch.setattr(admission, "utcnow", lambda: now)
    with factory() as session:
        assert admission.capacity_delay_seconds(session) == 0
        assert admission.provider_capacity_available(session, "openai") is True
        expiry = image_capacity_expiry(session, session.get(DesignOperation, "synthetic_visual_operation"),
                                       session.get(DesignSession, "design_synthetic"))
        assert expiry == now + timedelta(seconds=seconds)
        assert max(0, (expiry - now).total_seconds()) == expected
