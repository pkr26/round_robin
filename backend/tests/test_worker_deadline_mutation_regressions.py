"""Provider requests preserve the finishing reserve and bounded deadlines.

A request's deadline is the least of its stage's timeout and the run's remaining active time less the stage's tail and
the 25 s persistence margin, and it is never under the stage's minimum viable deadline (60 s for these stages;
worker-dispatch-5): with less, no request is built (deadline_infeasible), and with no time at all before the tail the
reason is finish_time_reserve. These cases pinned a proposal sent with 0.5 s ('proposal', 265.5, 0.5) until the fix.
"""

import socket
from types import SimpleNamespace

import pytest
from round_robin.database.models import Attempt, Run, Step
from round_robin.orchestration.budget import BudgetDenied
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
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
        ("proposal", 340, 75),
        ("synthesis", 220, 75),
        ("audit", 100, 75),
        # Exactly the minimum viable deadline is sent.
        ("proposal", 325, 60),
        ("synthesis", 205, 60),
        ("audit", 85, 60),
        # The proposal stage's own timeout (providers/base.py STAGE_REQUESTS) bounds a call with time to spare.
        ("proposal", 600, 240),
        # Less than the minimum is never sent; these were sent with 35, 55, 50, 0.5 and 59.9 s before the fix.
        ("proposal", 300, "deadline_infeasible"),
        ("synthesis", 200, "deadline_infeasible"),
        ("audit", 75, "deadline_infeasible"),
        ("proposal", 265.5, "deadline_infeasible"),
        ("proposal", 324.9, "deadline_infeasible"),
        # No time at all before the tail.
        ("proposal", 265, "finish_time_reserve"),
        ("audit", 25, "finish_time_reserve"),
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
        stage=stage,
        stage_iteration=0,
        role_slot_id=stage,
        calls=0,
        error_code=None,
    )
    monkeypatch.setattr(tasks, "remaining_active", lambda run: remaining)
    with factory() as session:
        if isinstance(expected, str):
            with pytest.raises(BudgetDenied, match=f"^{expected}$"):
                tasks.build_request(session, session.get(Run, run_id), step)
            return
        request = tasks.build_request(session, session.get(Run, run_id), step)
    assert request.timeout_seconds == expected


@pytest.mark.parametrize(("remaining", "code"), [(215, "finish_time_reserve"), (216, "deadline_infeasible"), (244.9, "deadline_infeasible")])
def test_no_provider_authorization_without_a_viable_deadline(factory, monkeypatch, remaining, code):
    # An intake claimed with no time before its tail, or with less than its 30 s minimum viable deadline, is never priced,
    # authorized or sent (a proposal with less than its 60 s minimum likewise; test_minimum_viable_deadline.py).
    run_id = seed(factory, suffix=f"no_viable_{int(remaining * 10)}")
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        advance_run(session, run)
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id))
    monkeypatch.setattr(tasks, "remaining_active", lambda run: remaining)
    adapter = SimulatedProvider("openai")

    def forbid_bound(*args, **kwargs):
        pytest.fail("must not price or authorize a provider request without a viable deadline")

    monkeypatch.setattr(adapter, "conservative_bound", forbid_bound)
    outcome = tasks.execute_step(step_id, session_factory=factory, adapter_registry={"openai": adapter})
    assert outcome == {"status": "policy_blocked", "code": code}
    assert adapter.calls == 0
    with factory() as session:
        assert session.scalar(select(Attempt).where(Attempt.run_id == run_id)) is None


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
        run.active_seconds = 250
        run.active_started_at = None
    step = SimpleNamespace(
        id="deadline_step",
        stage="proposal",
        stage_iteration=0,
        role_slot_id="proposal",
        calls=0,
        error_code=None,
    )
    with factory() as session:
        request = tasks.build_request(session, session.get(Run, run_id), step)
    assert request.timeout_seconds == 85
