"""Visual review funding stays protected across UTC periods and transfers."""

from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
import importlib
from pathlib import Path
from tempfile import TemporaryDirectory

from hypothesis import given, settings, strategies as st
import pytest
from sqlalchemy import event, select
from backend.tests.test_image_provider import image_configuration as image_configuration
from backend.tests.test_image_worker import FakeImageAdapter, image_factory as image_factory, seed_image
from round_robin.database.models import BudgetOperation, utcnow
from round_robin.database.services import lock_policies
from round_robin.database.visual_models import DesignOperation, DesignSession, DesignVersion
from round_robin.orchestration.budget import aware, operations_exposure
from round_robin.worker import image_tasks
from round_robin.worker.image_tasks import execute_image_operation

@pytest.mark.parametrize("period,days", [("daily", 2), ("monthly", 40)])
@pytest.mark.parametrize("historical", [False, True], ids=["current-pool", "historical-pool"])
def test_refilled_review_pool_is_funded_before_generation(image_factory, image_configuration, tmp_path, period, days, historical):
    design_id, operation_id = seed_image(image_factory, image_configuration)
    now = utcnow()
    with image_factory.begin() as session:
        for policy in lock_policies(session, "owner_image"):
            policy.metadata_json = {**policy.metadata_json, period + "_usd": "0.50"}
        session.add(BudgetOperation(id="visualfinish_" + design_id, run_id=design_id,
            owner_id="owner_image", kind="visual_finish_hold", status="held", reserved_usd="0",
            settled_usd=None, authorized_at=now-timedelta(days=days if historical else 0),
            metadata_json={"target_tag": "finished_previous_candidate", "roles_remaining": [], "pool_version": 1}))
    registry = {provider: FakeImageAdapter(provider, image_configuration, image_factory)
                for provider in ("openai", "anthropic", "google")}
    result = execute_image_operation(operation_id, session_factory=image_factory,
        provider_registry=registry, artifact_directory=tmp_path/"artifacts")
    observations = {"period": period, "historical": historical, "generation": result,
                    "generation_calls": registry["openai"].calls, "reviews": []}
    with image_factory() as session:
        queued = [row.id for row in session.scalars(select(DesignOperation)) if row.payload.get("kind") == "vision"]
    for identity in queued:
        observations["reviews"].append(execute_image_operation(identity, session_factory=image_factory,
            provider_registry=registry, artifact_directory=tmp_path/"artifacts"))
    with image_factory() as session:
        rows = list(session.scalars(select(BudgetOperation)))
        observations["rows"] = [{"id": row.id, "kind": row.kind, "status": row.status,
            "reserved_usd": row.reserved_usd, "settled_usd": row.settled_usd,
            "authorized_at": row.authorized_at.isoformat()} for row in rows]
        observations["current_period_exposure"] = str(operations_exposure(rows, period=period))
        observations["lifetime_exposure"] = str(operations_exposure(rows))
    assert result["status"] == "blocked" and registry["openai"].calls == 0, observations


def _boundary(period):
    today = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    return today if period == "daily" else today.replace(day=1)


def _set_clock(monkeypatch, clock):
    # Keep the established operator-file fixture and the real worker's clocks
    # coherent. No price/policy, authorization or provider method is replaced.
    for module_name in (
        "backend.tests.test_image_provider", "backend.tests.test_image_worker",
        "round_robin.worker.image_tasks", "round_robin.orchestration.budget",
        "round_robin.providers.images", "round_robin.visual.service",
    ):
        monkeypatch.setattr(importlib.import_module(module_name), "utcnow", lambda: clock[0])


def _registry(configuration, factory):
    return {provider: FakeImageAdapter(provider, configuration, factory)
            for provider in ("openai", "anthropic", "google")}


def _execute(identity, factory, registry, directory):
    return execute_image_operation(identity, session_factory=factory,
                                   provider_registry=registry, artifact_directory=directory)


def _queued_reviews(factory):
    with factory() as session:
        return [row.id for row in session.scalars(select(DesignOperation))
                if row.payload.get("kind") == "vision" and row.payload.get("status") == "queued"]


def _period_limit(factory, period, value):
    with factory.begin() as session:
        for policy in lock_policies(session, "owner_image"):
            policy.metadata_json = {**policy.metadata_json, period + "_usd": str(value)}


@pytest.mark.parametrize("period", ["daily", "monthly"])
def test_completed_review_pool_refill_at_utc_boundary_refuses_edit_before_send(
    image_factory, image_configuration, tmp_path, monkeypatch, period,
):
    boundary = _boundary(period)
    clock = [boundary - timedelta(seconds=1)]
    _set_clock(monkeypatch, clock)
    design_id, operation_id = seed_image(image_factory, image_configuration)
    registry = _registry(image_configuration, image_factory)
    directory = tmp_path / "artifacts"
    assert _execute(operation_id, image_factory, registry, directory)["status"] == "persisted"
    reviews = _queued_reviews(image_factory)
    assert len(reviews) == 2
    for identity in reviews:
        assert _execute(identity, image_factory, registry, directory)["status"] == "persisted"
    with image_factory.begin() as session:
        paid_before = {row.id: (aware(row.authorized_at), row.reserved_usd, row.settled_usd, row.status)
                       for row in session.scalars(select(BudgetOperation))
                       if row.kind != "visual_finish_hold"}
        assert len(paid_before) == 3
        assert all(values[0] == clock[0] for values in paid_before.values())
        pool = session.get(BudgetOperation, "visualfinish_" + design_id)
        assert Decimal(pool.reserved_usd) == 0 and pool.metadata_json["roles_remaining"] == []
        version = session.scalars(select(DesignVersion)).one()
        session.add(DesignOperation(id="image_edit_after_midnight", session_id=design_id,
            provider="openai", payload={"kind": "edit", "status": "queued",
                "dispatch_status": "pending", "step_id": "edit:version_2",
                "owner_id": "owner_image", "session_id": design_id, "fence": 0, "epoch": 1,
                "bound_usd": image_configuration["edit_price_usd"],
                "parent_version_id": version.id, "input_hash": version.canonical_hash,
                "edit_intent": "Preserve the square; use a lighter green background.",
                "finding_dispositions": {}, "review_pool_tag": "edit:version_2"}))
    clock[0] = boundary + timedelta(seconds=1)
    _period_limit(image_factory, period, Decimal("0.50"))
    result = _execute("image_edit_after_midnight", image_factory, registry, directory)
    assert result["status"] == "blocked", result
    assert _execute("image_edit_after_midnight", image_factory, registry, directory)["status"] == "already_authorized_or_settled"
    assert all(adapter.calls == 1 for adapter in registry.values())
    with image_factory() as session:
        assert session.get(BudgetOperation, "image_edit_after_midnight") is None
        rows = list(session.scalars(select(BudgetOperation)))
        assert {row.id: (aware(row.authorized_at), row.reserved_usd, row.settled_usd, row.status)
                for row in rows if row.kind != "visual_finish_hold"} == paid_before
        assert operations_exposure(rows, now=clock[0], period=period) == 0
        assert operations_exposure(rows) == Decimal("0.60")
        assert session.get(DesignSession, design_id).state["request_count"] == 3
        pool = session.get(BudgetOperation, "visualfinish_" + design_id)
        assert Decimal(pool.reserved_usd) == 0 and aware(pool.authorized_at) < boundary


@pytest.mark.parametrize("period", ["daily", "monthly"])
def test_midnight_after_initial_pool_flush_does_not_split_funding_checks(
    image_factory, image_configuration, tmp_path, monkeypatch, period,
):
    boundary = _boundary(period)
    clock = [boundary - timedelta(seconds=1)]
    _set_clock(monkeypatch, clock)
    _, operation_id = seed_image(image_factory, image_configuration)
    _period_limit(image_factory, period, Decimal("0.50"))
    observed_pool_stamps = []

    def cross_midnight_after_pool_creation(session, flush_context):
        for row in session.new:
            if isinstance(row, BudgetOperation) and row.kind == "visual_finish_hold":
                observed_pool_stamps.append(aware(row.authorized_at))
                clock[0] = boundary + timedelta(seconds=1)

    registry = _registry(image_configuration, image_factory)
    event.listen(image_factory.class_, "after_flush", cross_midnight_after_pool_creation)
    try:
        result = _execute(operation_id, image_factory, registry, tmp_path / "artifacts")
    finally:
        event.remove(image_factory.class_, "after_flush", cross_midnight_after_pool_creation)
    assert observed_pool_stamps == [boundary - timedelta(seconds=1)]
    assert clock[0] > boundary
    assert result["status"] == "blocked", result
    assert all(adapter.calls == 0 for adapter in registry.values())
    with image_factory() as session:
        assert list(session.scalars(select(BudgetOperation))) == []
        assert session.get(DesignSession, "design_image").state["request_count"] == 0


@contextmanager
def _fresh_native_image_case(clock, generation, first_critic, second_critic):
    # Each Hypothesis case enters both established native fixtures anew, with
    # its own file, engine, schema, adapters and restored environment. No shared
    # function-scoped fixture or Hypothesis health-check suppression is used.
    with TemporaryDirectory(prefix="rr-visual-pool-property-") as raw_directory:
        directory = Path(raw_directory).resolve()
        with pytest.MonkeyPatch.context() as monkeypatch:
            _set_clock(monkeypatch, clock)
            provider_tests = importlib.import_module("backend.tests.test_image_provider")
            original_configuration = provider_tests.synthetic_image_configuration

            def priced_configuration():
                configuration = original_configuration()
                configuration.update(generation_price_usd=str(generation), edit_price_usd=str(generation))
                configuration["vision_prices"].update(anthropic=str(first_critic), google=str(second_critic))
                return configuration

            monkeypatch.setattr(provider_tests, "synthetic_image_configuration", priced_configuration)
            configuration = image_configuration.__wrapped__(directory, monkeypatch)
            fixture = image_factory.__wrapped__(directory)
            factory = next(fixture)
            try:
                yield factory, configuration, directory
            finally:
                try:
                    next(fixture)
                except StopIteration:
                    pass


@pytest.mark.parametrize("period", ["daily", "monthly"])
@settings(max_examples=8, deadline=None, database=None, derandomize=True)
@given(generation_cents=st.integers(5, 60), first_critic_cents=st.integers(1, 10),
       second_critic_cents=st.integers(1, 10), reverse_reviews=st.booleans())
def test_visual_funding_and_review_transfers_conserve_current_period_capacity(
    period, generation_cents, first_critic_cents, second_critic_cents, reverse_reviews,
):
    generation, first_critic, second_critic = (
        Decimal(value) / 100 for value in
        (generation_cents, first_critic_cents, second_critic_cents)
    )
    obligation = generation + first_critic + second_critic
    boundary = _boundary(period)
    historical_instant = boundary - timedelta(seconds=1)
    instant = boundary + timedelta(seconds=1)
    for margin_cents in (-1, 0, 1):
        for historical in (False, True):
            clock = [instant]
            with _fresh_native_image_case(clock, generation, first_critic, second_critic) as (factory, configuration, directory):
                design_id, operation_id = seed_image(factory, configuration)
                ceiling = obligation + Decimal(margin_cents) / 100
                _period_limit(factory, period, ceiling)
                with factory.begin() as session:
                    session.add(BudgetOperation(id="visualfinish_" + design_id, run_id=design_id,
                        owner_id="owner_image", kind="visual_finish_hold", status="held",
                        reserved_usd="0", settled_usd=None,
                        authorized_at=historical_instant if historical else instant,
                        metadata_json={"target_tag": "finished_previous_candidate",
                                       "roles_remaining": [], "pool_version": 1}))
                    session.add(BudgetOperation(id="prior_paid", run_id="retired_design",
                        owner_id="owner_image", kind="public_search", status="settled",
                        reserved_usd="0.03", settled_usd="0.03", authorized_at=historical_instant,
                        metadata_json={"model_call": False}))
                registry = _registry(configuration, factory)
                result = _execute(operation_id, factory, registry, directory / "artifacts")
                if margin_cents < 0:
                    assert result["status"] == "blocked", (period, historical, ceiling, result)
                    assert all(adapter.calls == 0 for adapter in registry.values())
                    with factory() as session:
                        assert session.get(BudgetOperation, operation_id) is None
                        assert session.get(DesignSession, design_id).state["request_count"] == 0
                        pool = session.get(BudgetOperation, "visualfinish_" + design_id)
                        assert Decimal(pool.reserved_usd) == 0
                else:
                    assert result["status"] == "persisted", (period, historical, ceiling, result)
                    with factory() as session:
                        rows = list(session.scalars(select(BudgetOperation)))
                        before_transfers = operations_exposure(rows, now=instant, period=period)
                        assert before_transfers == obligation and before_transfers <= ceiling
                        assert aware(session.get(BudgetOperation, "visualfinish_" + design_id).authorized_at) == instant
                    reviews = _queued_reviews(factory)
                    assert len(reviews) == 2
                    if reverse_reviews:
                        reviews.reverse()
                    for identity in reviews:
                        assert _execute(identity, factory, registry, directory / "artifacts")["status"] == "persisted"
                        with factory() as session:
                            rows = list(session.scalars(select(BudgetOperation)))
                            assert operations_exposure(rows, now=instant, period=period) == before_transfers
                    assert _execute(operation_id, factory, registry, directory / "artifacts")["status"] == "already_authorized_or_settled"
                    assert all(adapter.calls == 1 for adapter in registry.values())
                    with factory() as session:
                        pool = session.get(BudgetOperation, "visualfinish_" + design_id)
                        assert Decimal(pool.reserved_usd) == 0 and pool.metadata_json["roles_remaining"] == []
                        assert session.get(DesignSession, design_id).state["request_count"] == 3
                with factory() as session:
                    paid = session.get(BudgetOperation, "prior_paid")
                    assert (aware(paid.authorized_at), paid.reserved_usd, paid.settled_usd, paid.status) == (
                        historical_instant, "0.03", "0.03", "settled")
