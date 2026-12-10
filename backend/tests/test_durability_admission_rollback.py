"""A durability marker between slot assignment and first finish reservation."""

import json

# Register native application models before the orchestration factory creates tables.
import round_robin.app

from sqlalchemy import select

from backend.tests.test_orchestration import factory, seed, drain
from round_robin.database.models import (
    Run,
    Step,
    Attempt,
    BudgetOperation,
    Event,
    utcnow,
)
from round_robin.operations import durability
from round_robin.orchestration import budget
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run


def test_first_admission_mid_reservation_gate_rolls_back_slot_and_ticket(
    factory, tmp_path, monkeypatch
):
    artifacts, control = tmp_path / "private-bytes", tmp_path / "independent-control"
    factory.configure(
        info={
            "artifact_directory": artifacts,
            "durability_control_directory": control,
        }
    )
    identity = seed(factory, suffix="new_independent_first_admission")
    with factory() as session:
        run = session.get(Run, identity)
        before = (
            run.status,
            run.version,
            run.first_admitted_at,
            run.initial_admission_expires_at,
            run.created_at,
            run.execution_fence,
            run.deployment_epoch,
        )
        original_event_ids = list(
            session.scalars(select(Event.id).where(Event.run_id == identity))
        )
    real = budget._policy_checks
    progress = []

    def gate_at_first_reservation(session, run, extra, **kwargs):
        progress.append(
            (
                run.status,
                run.first_admitted_at is not None,
                run.active_started_at is not None,
                run.version == before[1] + 1,
            )
        )
        control.mkdir(mode=0o700, parents=True, exist_ok=True)
        (control / "failure_independent-admission.json").write_text(
            json.dumps(
                {
                    "code": "artifact_storage_failed",
                    "timestamp": utcnow().isoformat(),
                }
            )
        )
        return real(session, run, extra, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(budget, "_policy_checks", gate_at_first_reservation)
        with factory.begin() as session:
            advance_run(session, lock_work_run(session, identity))
    # The real policy injection must execute once; final state assertions protect
    # atomic rollback independently of the internal field mutation order.
    assert len(progress) == 1, progress
    assert durability.marker_pending(artifacts, control_directory=control)
    with factory() as session:
        run = session.get(Run, identity)
        assert (
            run.status,
            run.version,
            run.first_admitted_at,
            run.initial_admission_expires_at,
            run.created_at,
            run.execution_fence,
            run.deployment_epoch,
        ) == before
        assert (
            run.active_started_at is None
            and run.active_seconds == 0
            and run.stop_reason is None
        )
        assert not list(
            session.scalars(
                select(BudgetOperation).where(BudgetOperation.run_id == identity)
            )
        )
        assert not list(
            session.scalars(select(Step).where(Step.run_id == identity))
        )
        assert not list(
            session.scalars(select(Attempt).where(Attempt.run_id == identity))
        )
        assert (
            list(session.scalars(select(Event.id).where(Event.run_id == identity)))
            == original_event_ids
        )
    result = durability.storage_check(
        factory, artifacts, clear=True, control_directory=control
    )
    assert result["durability_gate_cleared"] and not result["spending_unlocked"]
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, identity))
    with factory() as session:
        run = session.get(Run, identity)
        assert run.status == "running" and run.first_admitted_at is not None
        assert (
            run.initial_admission_expires_at == before[3]
            and run.created_at == before[4]
        )
        assert (
            len(
                list(
                    session.scalars(
                        select(BudgetOperation).where(
                            BudgetOperation.run_id == identity,
                            BudgetOperation.kind == "finish_hold",
                        )
                    )
                )
            )
            == 1
        )
        assert (
            len(
                list(
                    session.scalars(
                        select(Event).where(
                            Event.run_id == identity,
                            Event.event_type == "run.admitted",
                        )
                    )
                )
            )
            == 1
        )
    drain(factory)
    with factory() as session:
        run = session.get(Run, identity)
        assert run.status == "completed"
        assert all(
            step.calls == 1
            for step in session.scalars(select(Step).where(Step.run_id == identity))
        )
        assert (
            len(
                list(
                    session.scalars(
                        select(Event).where(
                            Event.run_id == identity,
                            Event.event_type == "run.admitted",
                        )
                    )
                )
            )
            == 1
        )
