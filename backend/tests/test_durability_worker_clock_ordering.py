"""Worker time denials wait for a sampled outage cutoff to become durable."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

import pytest
from sqlalchemy import select

from backend.tests.test_durability_failure_observation import _admit, _read, _record, _scenario
from backend.tests.test_orchestration import seed
from round_robin.database.models import Attempt, Outbox, Run, Step
from round_robin.operations import durability
from round_robin.orchestration.budget import aware
from round_robin.orchestration.deadline_policy import useful_deadline_seconds
from round_robin.orchestration.protocol import mandatory_tail_seconds
from round_robin.providers.base import ProviderFailure
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker import tasks


def test_heartbeat_keeps_original_lease_during_first_pending_cutoff(tmp_path, monkeypatch):
    with _scenario(tmp_path, monkeypatch) as (factory, artifacts, control, clock, patch):
        run_id = seed(factory)
        _admit(factory, run_id, clock)
        original_expiry = clock() + timedelta(seconds=25)
        with factory.begin() as session:
            step = session.scalar(select(Step).where(Step.run_id == run_id))
            step.status, step.lease_owner, step.lease_expires_at = "authorized", "heartbeat", original_expiry
            step_id = step.id
        ready, resume = Event(), Event()
        sync_directory = durability._sync_directory

        def stop_before_marker(path):
            sync_directory(path)
            if path == control.parent:
                ready.set()
                assert resume.wait(10)

        patch.setattr(durability, "_sync_directory", stop_before_marker)
        ticks = iter((False, True))

        class Stop:
            def wait(self, _seconds):
                return next(ticks)

        with ThreadPoolExecutor(max_workers=1) as writer:
            marking = writer.submit(_record, factory, artifacts, control)
            try:
                assert ready.wait(10)
                assert not durability.marker_pending(artifacts, control_directory=control)
                tasks._heartbeat(step_id, "heartbeat", factory, Stop())
                with factory() as session:
                    assert aware(session.get(Step, step_id).lease_expires_at) == original_expiry
            finally:
                resume.set()
            assert marking.result(timeout=10)


@pytest.mark.parametrize("boundary", ["eligibility", "request", "authorization", "recovery"])
@pytest.mark.parametrize("pending_outage", [False, True], ids=["healthy", "pending_outage"])
def test_worker_orders_timeout_denial_with_first_cutoff(tmp_path, monkeypatch, boundary, pending_outage):
    with _scenario(tmp_path, monkeypatch) as (factory, artifacts, control, clock, patch):
        run_id = seed(factory)
        _admit(factory, run_id, clock)
        if boundary != "recovery":
            with factory() as session:
                intake = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "intake"))
                intake_id, intake_provider = intake.id, intake.provider
            assert tasks.execute_step(
                intake_id, session_factory=factory, adapter_registry={intake_provider: SimulatedProvider(intake_provider)},
            )["status"] == "persisted"

        stage = "intake" if boundary == "recovery" else "proposals"
        step_stage = "intake" if boundary == "recovery" else "proposal"
        with factory() as session:
            run = session.get(Run, run_id)
            assert (run.status, run.stage) == ("running", stage)
            step = session.scalars(
                select(Step).where(Step.run_id == run_id, Step.stage == step_stage).order_by(Step.id)
            ).first()
            step_id, provider = step.id, step.provider
            horizon = run.configuration["limits"]["active_seconds"]
            reserved = run.configuration.get("finish_policy", {}).get("reserved_active_seconds", 190)
            reserve = mandatory_tail_seconds(step.stage, reserved)

        recovery_call = 90 if boundary == "recovery" else 0
        anchor = horizon - reserve - recovery_call - 35
        if boundary != "recovery":
            # Start with a useful 70-second window before injecting the outage.
            anchor -= useful_deadline_seconds(run.configuration, step_stage)
        delivery_time = horizon - (25 if boundary == "eligibility" else reserve + 25)
        clock.seconds = anchor
        original = _read(factory, run_id)
        adapter = SimulatedProvider(provider)
        registry = {provider: adapter}
        preparing_marker, release_marker = Event(), Event()
        sync_directory = durability._sync_directory
        failures = []

        def stop_before_marker(path):
            sync_directory(path)
            if path == control.parent:
                preparing_marker.set()
                assert release_marker.wait(10)

        with ThreadPoolExecutor(max_workers=1) as writer, patch.context() as faults:
            faults.setattr(durability, "_sync_directory", stop_before_marker)

            def cross_time_boundary():
                if pending_outage:
                    failures.append(writer.submit(_record, factory, artifacts, control))
                    assert preparing_marker.wait(10)
                    assert not durability.marker_pending(artifacts, control_directory=control)
                clock.seconds = delivery_time

            try:
                if boundary == "eligibility":
                    cross_time_boundary()
                else:
                    if boundary == "recovery":
                        def circuit_open(*args, **kwargs):
                            raise ProviderFailure("circuit_open", may_have_sent=False)

                        faults.setattr(tasks, "before_attempt", circuit_open)
                    name = {
                        "request": "build_request",
                        "authorization": "authorize_operation",
                        "recovery": "_settle_failure",
                    }[boundary]
                    prepare = getattr(tasks, name)

                    def prepare_at_boundary(*args, **kwargs):
                        cross_time_boundary()
                        return prepare(*args, **kwargs)

                    faults.setattr(tasks, name, prepare_at_boundary)
                outcome = tasks.execute_step(step_id, session_factory=factory, adapter_registry=registry)
                assert adapter.calls == 0
                if pending_outage:
                    assert outcome == {"status": "dispatch_paused"}
                    unchanged = _read(factory, run_id)
                    assert unchanged["started"] == original["started"]
                    assert unchanged["authority"] == original["authority"]
                    assert unchanged["attempts"] == original["attempts"]
                    with factory() as session:
                        step = session.get(Step, step_id)
                        assert step.infrastructure_claims == 0 and step.error_code is None
                        assert session.scalar(select(Outbox.id).where(Outbox.run_id == run_id, Outbox.kind == "finalize")) is None
                else:
                    status = "policy_blocked" if boundary == "eligibility" else "policy_skipped"
                    code = "active_deadline_exceeded" if boundary == "eligibility" else "finish_time_reserve"
                    if boundary == "recovery":
                        status, code = "provider_blocked", "circuit_open"
                    assert outcome == {"status": status, "code": code}
            finally:
                release_marker.set()
            for failure in failures:
                assert failure.result(timeout=10)

        if pending_outage:
            assert len(failures) == 1
            paused = _read(factory, run_id)
            assert (paused["status"], paused["started"], paused["seconds"]) == ("running", None, anchor)
            assert durability.storage_check(factory, artifacts, clear=True, control_directory=control)["durability_gate_cleared"]
            assert tasks.execute_step(step_id, session_factory=factory, adapter_registry=registry)["status"] == "persisted"
            assert tasks.execute_step(step_id, session_factory=factory, adapter_registry=registry) == {"status": "settled"}
            assert adapter.calls == 1
            with factory() as session:
                step = session.get(Step, step_id)
                assert (step.status, step.calls, step.infrastructure_claims) == ("succeeded", 1, 1)
                assert session.scalars(select(Attempt).where(Attempt.step_id == step_id)).one().completed_at
