"""The in-process meeting driver: seed a run, then drain it through the real controller and worker.

``seed``, ``drain`` and ``elapse_retry_wait`` are adapted from backend/tests/test_orchestration.py, so that no module
here imports a test module (the gap round's harness imported them from that test file). They drive the production code
the way the repository's own pipeline tests do: ``advance_run`` (orchestration/controller.py) for every queued or
running run, then ``execute_step`` (worker/tasks.py) for every pending step, until nothing is left. ``finalize_run`` and
``build_report`` run inside them, exactly as in a deployment. There is no Celery, Redis or dispatcher: the loop takes
their place, as in the repository's tests. ``seed`` skips the preflight and Start routes, as the gap round did
(decision-quality.md section 7): it saves a queued run with the configuration it is given and enqueues it, as the
repository's pipeline tests do.

Each meeting gets its own throwaway SQLite database, with foreign keys on as production configures SQLite
(database/session.py) and, as in Tier 0's harness, without fsync and with the journal in memory.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

import round_robin.database.claim_models  # noqa: F401 - registers claim_versions on Base before create_all
from round_robin.database.models import Base, Meeting, Owner, PreflightRecord, ReportVersion, Run, Step, utcnow
from round_robin.database.services import enqueue
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.worker.tasks import execute_step

#: The owner that seeded meetings belong to.
OWNER = "owner_bench"
SQLITE_PRAGMAS = (("synchronous", "OFF"), ("journal_mode", "MEMORY"), ("foreign_keys", "ON"))


class DrainDidNotSettle(RuntimeError):
    """A meeting still had work after the drain's bound: a defect to report, never an outcome to score."""


def new_database(directory: Path):
    """A private meeting database in ``directory``: its engine, and a session factory configured as the worker expects."""
    directory.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{directory / 'meeting.sqlite'}", connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def pragmas(connection, _record):
        cursor = connection.cursor()
        for name, value in SQLITE_PRAGMAS:
            cursor.execute(f"PRAGMA {name}={value}")
        cursor.close()

    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False,
                           info={"artifact_directory": directory / "artifacts", "durability_control_directory": directory / "control"})
    return engine, factory


def seed(factory, *, brief, configuration: dict, suffix: str = "one", owner: str = OWNER) -> str:
    """Save a queued run of ``brief`` (a DraftBrief) under ``configuration`` and enqueue it; return the run's ID."""
    with factory() as session, session.begin():
        if session.get(Owner, owner) is None:
            session.add(Owner(id=owner))
            session.flush()
        meeting_id, run_id, preflight_id = f"meeting_{suffix}", f"run_{suffix}", f"preflight_{suffix}"
        session.add(Meeting(id=meeting_id, owner_id=owner, title=brief.title))
        session.flush()
        session.add(PreflightRecord(id=preflight_id, meeting_id=meeting_id, owner_id=owner, draft_revision=brief.revision,
                                    draft_hash="a" * 64, configuration_hash="b" * 64, payload={},
                                    expires_at=utcnow() + timedelta(minutes=10)))
        session.flush()
        run = Run(id=run_id, meeting_id=meeting_id, owner_id=owner, preflight_id=preflight_id,
                  input_snapshot=brief.model_dump(mode="json"), configuration=configuration,
                  initial_admission_expires_at=utcnow() + timedelta(minutes=30))
        session.add(run)
        session.flush()
        enqueue(session, run)
    return run_id


def elapse_retry_wait(factory, step_id: str) -> None:
    """Advance a saved retry timer so the drain can execute the step; execution itself never bypasses it."""
    with factory.begin() as session:
        step = session.get(Step, step_id)
        run = session.get(Run, step.run_id)
        controls = dict(run.configuration.get("step_dispatch", {}))
        if step_id in controls and controls[step_id].get("not_before"):
            controls[step_id] = {**controls[step_id], "not_before": (utcnow() - timedelta(seconds=1)).isoformat()}
            run.configuration = {**run.configuration, "step_dispatch": controls}


def drain(factory, registry=None, ceiling: int = 30) -> None:
    """Advance every queued or running run and execute every pending step until none is left, at most ``ceiling`` rounds.

    ``registry`` maps a provider name to the adapter the worker uses for it; None uses the configured adapters.
    """
    for _ in range(ceiling):
        with factory() as session:
            pending = list(session.scalars(select(Step.id).where(Step.status == "pending")))
            run_ids = list(session.scalars(select(Run.id).where(Run.status.in_(["queued", "running"]))))
        for run_id in run_ids:
            with factory() as session, session.begin():
                advance_run(session, lock_work_run(session, run_id))
        for step_id in pending:
            elapse_retry_wait(factory, step_id)
            execute_step(step_id, session_factory=factory, adapter_registry=registry)
        if not pending and not run_ids:
            return
    raise DrainDidNotSettle(f"the meeting did not settle within {ceiling} drain rounds")


def latest_report(factory, run_id: str) -> dict | None:
    """The run's newest saved report version, as published, or None when it has none."""
    with factory() as session:
        row = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id)
                             .order_by(ReportVersion.version.desc()).limit(1))
        return row.content if row is not None else None
