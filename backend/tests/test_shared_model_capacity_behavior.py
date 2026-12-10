"""Shared local admission survives image/text ordering and optional-state damage."""

from contextlib import contextmanager
from datetime import timedelta
from uuid import uuid4

from hypothesis import HealthCheck, given, settings, strategies as st
import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from backend.tests.test_image_provider import image_configuration
from backend.tests.test_image_worker import FakeImageAdapter, seed_image
from backend.tests.test_orchestration import drain, factory, seed
from round_robin.database.models import Attempt, Base, BudgetOperation, Run, Step, utcnow
from round_robin.orchestration import admission
from round_robin.orchestration.admission import lock_work_run, provider_capacity_available
from round_robin.orchestration.budget import aware, operations_exposure
from round_robin.orchestration.controller import advance_run, finalize_run
from round_robin.providers.simulated import SimulatedProvider
from round_robin.visual.service import purge_designs
from round_robin.worker.image_tasks import execute_image_operation
from round_robin.worker.tasks import execute_step


def ready(factory, run_id, stage):
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
    with factory() as session:
        return list(session.scalars(select(Step.id).where(Step.run_id == run_id, Step.stage == stage)))


def assert_complete(factory, run_id):
    drain(factory)
    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stop_reason) == ("completed", "protocol_complete")
        proposals = list(session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal")))
        assert len(proposals) == 3 and all(step.status == "succeeded" and step.calls == 1 for step in proposals)


@settings(max_examples=24, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(providers=st.permutations(("openai", "anthropic", "google")),
       image_first=st.booleans(), damage=st.sampled_from(("none", "opaque", "delete")))
def test_shared_caps_for_both_orderings_and_optional_damage(tmp_path, image_configuration, providers, image_first, damage):
    """Every actual adapter entry obeys both caps; denied proposals later succeed."""
    engine = create_engine(f"sqlite:///{tmp_path / (uuid4().hex + '.sqlite')}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    active, observations, outcomes = [], [], []

    @contextmanager
    def call(provider):
        active.append(provider)
        observations.append(tuple(active))
        try:
            yield
        finally:
            active.remove(provider)

    try:
        _, image_id = seed_image(sessions, image_configuration)
        run_id = seed(sessions)
        by_provider = {}

        def prepare_text():
            intake, = ready(sessions, run_id, "intake")
            assert execute_step(intake, session_factory=sessions)["status"] == "persisted"
            proposals = ready(sessions, run_id, "proposal")
            with sessions() as session:
                by_provider.update({session.get(Step, step_id).provider: step_id for step_id in proposals})

        def inside_image(packet, authorization):
            with call("openai"):
                if damage == "opaque":
                    with sessions.begin() as session:
                        session.execute(text("UPDATE design_operations SET payload=:payload WHERE id=:id"),
                                        {"payload": "{not-json", "id": image_id})
                elif damage == "delete":
                    with sessions.begin() as session:
                        purge_designs(session, "meeting_image", tmp_path)
                if image_first:
                    prepare_text()
                    proposal(0)

        adapter = FakeImageAdapter("openai", image_configuration, sessions, callback=inside_image)

        class NestedText(SimulatedProvider):
            def generate(self, request):
                with call(self.provider):
                    index = providers.index(self.provider)
                    if index + 1 < len(providers):
                        proposal(index + 1)
                    elif not image_first:
                        outcomes.append(execute_image_operation(image_id, session_factory=sessions,
                                        provider_registry={"openai": adapter}, artifact_directory=tmp_path)["status"])
                    return super().generate(request)

        registry = {provider: NestedText(provider) for provider in providers}

        def proposal(index):
            outcomes.append(execute_step(by_provider[providers[index]], session_factory=sessions,
                                        adapter_registry=registry)["status"])

        if image_first:
            image_result = execute_image_operation(image_id, session_factory=sessions,
                                    provider_registry={"openai": adapter}, artifact_directory=tmp_path)
            assert adapter.calls == 1
            if damage == "none":
                assert image_result["status"] == "persisted"
                with sessions() as session:
                    assert session.get(Run, run_id).status == "running"
            assert_complete(sessions, run_id)
        else:
            prepare_text()
            proposal(0)
            assert adapter.calls == 0
            with sessions() as session:
                assert session.get(BudgetOperation, image_id) is None
            assert_complete(sessions, run_id)
            execute_image_operation(image_id, session_factory=sessions,
                                    provider_registry={"openai": adapter}, artifact_directory=tmp_path)
            assert adapter.calls == 1

        assert observations and all(len(calls) <= 3 for calls in observations)
        assert all(calls.count(provider) <= 2 for calls in observations for provider in providers)
        assert "capacity_wait" in outcomes
        with sessions() as session:
            assert admission.capacity_delay_seconds(session) == 0
    finally:
        engine.dispose()


def test_image_then_cancelled_text_retains_provider_capacity(factory, image_configuration, tmp_path):
    _, image_id = seed_image(factory, image_configuration)
    first_id = seed(factory, suffix="first")
    observations, second_runs, calls = [], [], []

    class SecondText(SimulatedProvider):
        def generate(self, request):
            calls.append(request.run_id)
            return super().generate(request)

    class FirstText(SimulatedProvider):
        def generate(self, request):
            with factory.begin() as session:
                run = lock_work_run(session, first_id)
                run.status = "cancel_requested"
                run.execution_fence += 1
                finalize_run(session, run)
            second_id = seed(factory, suffix="second")
            second_runs.append(second_id)
            assert ready(factory, second_id, "intake") == []
            with factory() as session:
                attempts = list(session.scalars(select(Attempt).where(Attempt.status == "authorized", Attempt.completed_at.is_(None))))
                second = session.get(Run, second_id)
                assert second.first_admitted_at is None and second.active_started_at is None
                assert admission.active_elapsed(second) == 0
                observations.append((second.status, sum(item.provider == "openai" for item in attempts) + 1))
            return super().generate(request)

    def inside_image(packet, authorization):
        first_step, = ready(factory, first_id, "intake")
        assert execute_step(first_step, session_factory=factory,
                            adapter_registry={"openai": FirstText("openai")})["status"] == "late_result_fenced"

    image = FakeImageAdapter("openai", image_configuration, factory, callback=inside_image)
    assert execute_image_operation(image_id, session_factory=factory,
            provider_registry={"openai": image}, artifact_directory=tmp_path)["status"] == "persisted"
    assert observations == [("queued", 2)] and calls == []
    assert_complete(factory, second_runs[0])


def test_image_waits_between_text_admission_and_first_worker(factory, image_configuration, tmp_path):
    _, image_id = seed_image(factory, image_configuration)
    run_id = seed(factory)
    intake, = ready(factory, run_id, "intake")
    image = FakeImageAdapter("openai", image_configuration, factory)
    result = execute_image_operation(image_id, session_factory=factory,
            provider_registry={"openai": image}, artifact_directory=tmp_path)
    assert result["status"] == "capacity_wait" and image.calls == 0
    with factory() as session:
        assert session.get(Run, run_id).status == "running"
        assert session.get(BudgetOperation, image_id) is None
        assert session.get(Step, intake).calls == 0
    assert_complete(factory, run_id)
    assert execute_image_operation(image_id, session_factory=factory,
            provider_registry={"openai": image}, artifact_directory=tmp_path)["status"] == "persisted"
    assert image.calls == 1


def test_capacity_loss_after_admission_does_not_reset_the_active_window(factory, monkeypatch):
    from round_robin.orchestration import budget, controller
    from round_robin.worker import tasks

    run_id = seed(factory)
    intake, = ready(factory, run_id, "intake")
    with factory() as session:
        started = aware(session.get(Run, run_id).active_started_at)
    monkeypatch.setattr(tasks, "provider_capacity_available", lambda *args, **kwargs: False)
    assert execute_step(intake, session_factory=factory)["status"] == "capacity_wait"
    for module in (admission, budget, controller, tasks):
        monkeypatch.setattr(module, "utcnow", lambda: started + timedelta(seconds=60))
    ready(factory, run_id, "intake")
    with factory() as session:
        run = session.get(Run, run_id)
        assert run.status == "running" and aware(run.active_started_at) == started
        assert budget.active_elapsed(run) == 60
    for module in (admission, budget, controller, tasks):
        monkeypatch.setattr(module, "utcnow", lambda: started + timedelta(seconds=601))
    ready(factory, run_id, "intake")
    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stop_reason) == ("failed", "active_deadline_exceeded")
        assert session.get(Step, intake).calls == 0


@pytest.mark.parametrize("offset,available", [(-1, True), (0, True), (1, False)])
@pytest.mark.parametrize("metadata_mode", ["legacy", "opaque", "foreign_session", "wrong_provider", "new"])
def test_external_original_expiry_is_exclusive_and_money_independent(factory, monkeypatch, offset, available, metadata_mode):
    now = utcnow()
    seed(factory)
    with factory.begin() as session:
        for number in range(2):
            metadata = {"model_call": True, "provider": "openai", "session_id": "legacy_design", "fence": 0, "epoch": 1}
            if metadata_mode == "new": metadata["executor_capacity"] = {"completed": False}
            if metadata_mode == "foreign_session": metadata["session_id"] = "another_design"
            if metadata_mode == "wrong_provider": metadata["provider"] = "invalid"
            operation = BudgetOperation(id=f"legacy_{number}", run_id="legacy_design", owner_id="owner_test",
                    kind="visual_generation", status="unknown", reserved_usd="0.40", settled_usd="0.15",
                    authorized_at=now - timedelta(seconds=720) + timedelta(seconds=offset), metadata_json=metadata)
            session.add(operation)
        session.flush()
        if metadata_mode == "opaque":
            session.execute(text("UPDATE budget_operations SET metadata_json=:metadata WHERE kind='visual_generation'"),
                            {"metadata": "{opaque"})
    monkeypatch.setattr(admission, "utcnow", lambda: now)
    with factory() as session:
        assert provider_capacity_available(session, "openai", mandatory=True) is available
        assert admission.capacity_delay_seconds(session) == 0
        # Raw financial fields remain unchanged even for unreadable metadata.
        rows = session.execute(text("SELECT status,reserved_usd,settled_usd FROM budget_operations WHERE kind='visual_generation'")).all()
        assert rows == [("unknown", "0.40", "0.15")] * 2


def test_known_image_completion_releases_only_executor_capacity(factory, image_configuration, tmp_path):
    _, image_id = seed_image(factory, image_configuration)
    adapter = FakeImageAdapter("openai", image_configuration, factory)
    assert execute_image_operation(image_id, session_factory=factory,
            provider_registry={"openai": adapter}, artifact_directory=tmp_path)["status"] == "persisted"
    with factory() as session:
        ledger = session.get(BudgetOperation, image_id)
        assert ledger.status == "unknown" and ledger.reserved_usd == "0.40" and ledger.settled_usd is None
        assert operations_exposure([ledger]) > 0
        # An unreadable optional table cannot undo the independently saved receipt.
    with factory.begin() as session:
        session.execute(text("UPDATE design_operations SET payload=:payload"), {"payload": "{opaque"})
    run_id = seed(factory)
    observed = []

    class TextAfterCompletedImage(SimulatedProvider):
        def generate(self, request):
            with factory() as session:
                # This paid text call occupies one OpenAI slot. A completed
                # image with unknown billing must leave the second one usable.
                observed.append(provider_capacity_available(session, "openai", mandatory=True))
            return super().generate(request)

    intake, = ready(factory, run_id, "intake")
    assert execute_step(intake, session_factory=factory,
            adapter_registry={"openai": TextAfterCompletedImage("openai")})["status"] == "persisted"
    assert observed == [True]
    assert_complete(factory, run_id)


def test_authorized_core_lease_survives_removal_of_optional_tables(factory, image_configuration, tmp_path):
    _, image_id = seed_image(factory, image_configuration)
    run_id = seed(factory)
    outcomes = []

    def inside_image(packet, authorization):
        with factory.begin() as session:
            for table in ("design_reviews", "design_versions", "design_operations", "design_sessions"):
                session.execute(text("DROP TABLE " + table))
        assert_complete(factory, run_id)
        with factory() as session:
            outcomes.append(provider_capacity_available(session, "openai", mandatory=True))

    adapter = FakeImageAdapter("openai", image_configuration, factory, callback=inside_image)
    assert execute_image_operation(image_id, session_factory=factory,
            provider_registry={"openai": adapter}, artifact_directory=tmp_path)["status"] == "persistence_unconfirmed"
    assert outcomes == [True]
