"""A late durability marker preserves committed controller work and active time."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event as ThreadEvent

import pytest
from sqlalchemy import select

from backend.tests.test_durability_pause_clock import clear, clock as clock, controls as controls, mark
from backend.tests.test_orchestration import factory as factory, seed
from round_robin.database.models import Attempt, Event, Run, Step
from round_robin.fixtures import sample_brief
from round_robin.operations import durability
from round_robin.orchestration import controller
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import aware
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker import tasks


@pytest.mark.parametrize("stage", ["intake", "proposals"])
def test_late_marker_precedes_controller_clock_changes(factory, controls, clock, monkeypatch, stage):
    brief = sample_brief()
    if stage == "intake":
        brief = brief.model_copy(update={"horizon_months": None})
    run_id = seed(factory, brief=brief)
    with factory.begin() as session:
        controller.advance_run(session, lock_work_run(session, run_id))
        intake = session.scalar(select(Step).where(Step.run_id == run_id))
        intake_id, provider = intake.id, intake.provider

    # A lost eager advance still leaves the real synthetic receipt and outbox
    # committed. Exercise that saved receipt through a fresh controller pass.
    with monkeypatch.context() as setup:
        if stage == "intake":
            setup.setattr(tasks, "_progress_committed_run", lambda *args, **kwargs: None)
        outcome = tasks.execute_step(
            intake_id, session_factory=factory, adapter_registry={provider: SimulatedProvider(provider)},
        )
        assert outcome["status"] == "persisted"

    lease_until = clock.start + timedelta(seconds=450)
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        assert (run.status, run.stage) == ("running", stage)
        if stage == "proposals":
            proposal = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "proposal"))
            proposal.status, proposal.lease_owner, proposal.lease_expires_at = "authorized", "in-flight", lease_until
            proposal_id = proposal.id
        version = run.version
        terminal_events = {"stage.settled", "brief.confirmation_required", "step.skipped", "report.published"}
        event_filter = select(Event).where(Event.run_id == run_id, Event.event_type.in_(terminal_events))
        existing_events = {event.id for event in session.scalars(event_filter)}

    marker_written = ThreadEvent()
    original_record_failure = durability._record_failure
    original_check_eligible = controller.check_eligible

    def capture_marker(*args, **kwargs):
        assert kwargs["marker_saved"]
        marker_written.set()
        return original_record_failure(*args, **kwargs)

    clock.seconds = 370
    with ThreadPoolExecutor(max_workers=1) as writer, monkeypatch.context() as interrupt:
        failures = []

        def publish_after_eligibility(session, run):
            result = original_check_eligible(session, run)
            failures.append(writer.submit(mark, factory, controls))
            assert marker_written.wait(10)
            clock.seconds = 390
            return result

        interrupt.setattr(durability, "_record_failure", capture_marker)
        interrupt.setattr(controller, "check_eligible", publish_after_eligibility)
        with factory.begin() as session:
            controller.advance_run(session, lock_work_run(session, run_id))
        assert len(failures) == 1
        failures[0].result(timeout=10)

    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stage, run.version) == ("running", stage, version)
        assert (run.active_seconds, run.active_started_at, run.report_version) == (370, None, 0)
        assert {event.id for event in session.scalars(event_filter)} == existing_events
        assert session.scalar(select(Attempt).where(Attempt.step_id == intake_id)).status == "succeeded"
        if stage == "proposals":
            proposal = session.get(Step, proposal_id)
            assert (proposal.status, proposal.lease_owner, aware(proposal.lease_expires_at)) == (
                "authorized", "in-flight", lease_until,
            )

    clear(factory, controls)
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        controller.advance_run(session, run)
        assert run.active_seconds == 370
        if stage == "intake":
            assert run.status == "awaiting_input"
            confirmation = session.scalar(select(Event).where(
                Event.run_id == run_id, Event.event_type == "brief.confirmation_required",
            ))
            assert confirmation.payload["active_seconds"] == 370
        else:
            assert run.status == "running"
            assert session.get(Step, proposal_id).status == "authorized"
