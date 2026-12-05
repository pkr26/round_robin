"""Provider requests preserve the finishing reserve and bounded deadlines."""

import socket
from types import SimpleNamespace

import pytest
from round_robin.database.models import Attempt, BudgetOperation, Run, Step
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.orchestration.budget import BudgetDenied
from round_robin.orchestration.protocol import request_window_seconds
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker import tasks
from sqlalchemy import select

from backend.tests.test_orchestration import seed

pytest_plugins = ("backend.tests.test_orchestration",)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("network calls forbidden")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)


@pytest.mark.parametrize(
    ("stage", "remaining", "expected"),
    [
        ("proposal", 300, 35),
        ("synthesis", 200, 55),
        ("audit", 75, 50),
        ("proposal", 600, 90),
        ("proposal", 265.5, 0.5),
    ],
)
def test_request_deadline_preserves_stage_finish_reserve(
    factory, monkeypatch, stage, remaining, expected
):
    run_id = seed(factory, suffix="deadline")
    with factory.begin() as session:
        run = session.get(Run, run_id)
        run.configuration = {
            **run.configuration,
            "finish_policy": {
                **run.configuration.get("finish_policy", {}),
                "reserved_active_seconds": 240,
            },
        }
    step = SimpleNamespace(
        id="deadline_step",
        provider="openai",
        stage=stage,
        stage_iteration=0,
        role_slot_id=stage,
        calls=0,
        error_code=None,
    )
    monkeypatch.setattr(tasks, "remaining_active", lambda run: remaining)
    # Preserve the original reserve arithmetic without treating a positive
    # but unusable window as permission to authorize a provider call.
    assert min(90, request_window_seconds(stage=stage, remaining_seconds=remaining,
                                        reserved_finish_seconds=240)) == expected
    with factory() as session:
        run = session.get(Run, run_id)
        if expected < 60:
            with pytest.raises(BudgetDenied, match="^finish_time_reserve$"):
                tasks.build_request(session, run, step)
            assert step.calls == 0
            assert session.scalar(select(Attempt).where(Attempt.run_id == run_id)) is None
            assert session.scalar(select(BudgetOperation).where(
                BudgetOperation.run_id == run_id, BudgetOperation.kind == "model")) is None
        else:
            request = tasks.build_request(session, run, step)
            assert request.timeout_seconds == expected


def test_no_provider_authorization_at_exhausted_finish_reserve(factory, monkeypatch):
    run_id = seed(factory, suffix="no_deadline")
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        advance_run(session, run)
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id))
    monkeypatch.setattr(tasks, "remaining_active", lambda run: 215)
    adapter = SimulatedProvider("openai")

    def forbid_bound(*args, **kwargs):
        pytest.fail("must not authorize a provider request without time")

    monkeypatch.setattr(adapter, "conservative_bound", forbid_bound)
    tasks.execute_step(
        step_id, session_factory=factory, adapter_registry={"openai": adapter}
    )
    assert adapter.calls == 0
    with factory() as session:
        assert session.scalar(select(Attempt).where(Attempt.run_id == run_id)) is None


def test_deadline_uses_saved_run_active_time(factory):
    run_id = seed(factory, suffix="active_clock")
    with factory.begin() as session:
        run = session.get(Run, run_id)
        run.configuration = {
            **run.configuration,
            "finish_policy": {
                **run.configuration.get("finish_policy", {}),
                "reserved_active_seconds": 240,
            },
            "limits": {**run.configuration.get("limits", {}), "active_seconds": 600},
        }
        run.active_seconds = 300
        run.active_started_at = None
    step = SimpleNamespace(
        id="deadline_step",
        provider="openai",
        stage="proposal",
        stage_iteration=0,
        role_slot_id="proposal",
        calls=0,
        error_code=None,
    )
    with factory() as session:
        run = session.get(Run, run_id)
        assert request_window_seconds(stage="proposal", remaining_seconds=600 - run.active_seconds,
                                      reserved_finish_seconds=240) == 35
        with pytest.raises(BudgetDenied, match="^finish_time_reserve$"):
            tasks.build_request(session, run, step)
        assert step.calls == 0
        assert session.scalar(select(Attempt).where(Attempt.run_id == run_id)) is None
        assert session.scalar(select(BudgetOperation).where(
            BudgetOperation.run_id == run_id, BudgetOperation.kind == "model")) is None
        # A saved clock that leaves the entire useful minimum is admissible.
        run.active_seconds = 275
        request = tasks.build_request(session, run, step)
        assert request.timeout_seconds == 60
