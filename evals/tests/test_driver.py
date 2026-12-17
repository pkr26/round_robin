"""The in-process meeting driver: seed and drain a meeting through the real controller and worker."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select, text

from evals import driver
from evals.golden.cases import cases
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Run, Step, utcnow
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.schemas.briefs import DraftBrief


@pytest.fixture
def database(tmp_path):
    engine, factory = driver.new_database(tmp_path / "meeting")
    yield engine, factory
    engine.dispose()


def brief(case_id="A1"):
    return DraftBrief.model_validate(next(case.brief for case in cases() if case.id == case_id))


def test_a_private_database_runs_with_foreign_keys_and_without_fsync(database):
    _, factory = database
    with factory() as session:
        assert session.execute(text("PRAGMA foreign_keys")).scalar() == 1
        assert session.execute(text("PRAGMA synchronous")).scalar() == 0
        assert session.execute(text("PRAGMA journal_mode")).scalar() == "memory"
    assert {"artifact_directory", "durability_control_directory"} <= set(factory.kw["info"])


def test_two_meetings_share_one_owner_and_each_settles(database):
    _, factory = database
    configuration = run_configuration(Settings(), "simulated")
    first = driver.seed(factory, brief=brief(), configuration=configuration, suffix="first")
    second = driver.seed(factory, brief=brief("H1"), configuration=configuration, suffix="second")
    driver.drain(factory)
    with factory() as session:
        runs = [session.get(Run, run_id) for run_id in (first, second)]
        assert [run.owner_id for run in runs] == [driver.OWNER, driver.OWNER]
        assert all(run.status in {"completed", "completed_with_limitations"} for run in runs)
    assert driver.latest_report(factory, first)["comparison"] and driver.latest_report(factory, "run_missing") is None


def test_a_saved_retry_timer_is_advanced_before_its_step_runs(database):
    _, factory = database
    run_id = driver.seed(factory, brief=brief(), configuration=run_configuration(Settings(), "simulated"))
    with factory() as session, session.begin():
        advance_run(session, lock_work_run(session, run_id))
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id))
        run = session.get(Run, run_id)
        later = (utcnow() + timedelta(minutes=5)).isoformat()
        run.configuration = {**run.configuration, "step_dispatch": {step_id: {"not_before": later}}}
    driver.elapse_retry_wait(factory, step_id)
    with factory() as session:
        moved = session.get(Run, run_id).configuration["step_dispatch"][step_id]["not_before"]
    assert datetime.fromisoformat(moved) < utcnow()


def test_a_meeting_that_does_not_settle_is_a_defect_not_an_outcome(database):
    _, factory = database
    driver.seed(factory, brief=brief(), configuration=run_configuration(Settings(), "simulated"))
    with pytest.raises(driver.DrainDidNotSettle, match="did not settle within 1 drain rounds"):
        driver.drain(factory, ceiling=1)
