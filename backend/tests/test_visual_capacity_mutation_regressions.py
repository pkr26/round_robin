"""Separate capacity pools preserve text receipts and protect visual authority.

Historical test names remain stable; optional visual corruption must not veto
authorized text work or its ordinary, already-budgeted recovery.
"""
from copy import deepcopy
from decimal import Decimal

import pytest
from round_robin.database.models import Attempt, BudgetOperation, Event, Step
from round_robin.database.visual_models import DesignOperation
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import ProviderFailure
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker.tasks import execute_step
from round_robin.visual.capacity import image_capacity_expiry
from round_robin.visual.iterations import VisualLimit
from sqlalchemy import select

from backend.tests.test_image_provider import synthetic_image_configuration
from backend.tests.test_image_worker import seed_image
from backend.tests.test_orchestration import factory as factory  # noqa: PLC0414
from backend.tests.test_orchestration import elapse_retry_wait, seed


@pytest.mark.parametrize("damaged", [None, [], {"status": "authorized", "lease_expires_at": "invalid"},
                                      {"status": "authorized", "lease_expires_at": None},
                                      {"status": "authorized", "lease_expires_at": []},
                                      {"kind": "vision", "status": "claimed"},
                                      {"kind": "vision", "status": "running"},
                                      {"kind": "vision", "status": "unrecognized"}])
@pytest.mark.parametrize("reported", [False, True])
def test_corrupt_visual_capacity_after_send_preserves_text_receipt_without_retry(factory, damaged, reported):
    run_id = seed(factory)
    seed_image(factory, synthetic_image_configuration())
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))
    class FailingProvider(SimulatedProvider):
        def generate(self, request):
            self.calls += 1
            with factory.begin() as session:
                session.get(DesignOperation, "image_operation_one").payload = deepcopy(damaged)
            raise ProviderFailure("authentication", may_have_sent=True, cost_usd=Decimal(0) if reported else None,
                                  provider_request_id="synthetic_request")
    first, fallback = FailingProvider("openai"), SimulatedProvider("anthropic")
    result = execute_step(step_id, session_factory=factory, adapter_registry={"openai": first, "anthropic": fallback})
    assert result["status"] == "persisted" and first.calls == 1 and fallback.calls == 0
    with factory() as session:
        step = session.get(Step, step_id)
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
        assert attempt.completed_at is not None and attempt.provider_request_id == "synthetic_request"
        ledger = session.get(BudgetOperation, attempt.id)
        assert (attempt.status, attempt.usage_certainty, ledger.status) == (("failed", "reported", "settled") if reported else ("unknown", "unknown", "unknown"))
        assert step.status == "pending" and step.provider == "anthropic" and step.calls == 1
        assert session.get(DesignOperation, "image_operation_one").payload == damaged
        assert len(list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "role.reassigned")))) == 1
        original_receipt = deepcopy((attempt.status, attempt.usage_certainty, attempt.provider_request_id,
                                     attempt.response_json, ledger.status, ledger.reserved_usd, ledger.settled_usd))
    elapse_retry_wait(factory, step_id)
    assert execute_step(step_id, session_factory=factory, adapter_registry={"anthropic": fallback})["status"] == "persisted"
    assert first.calls == fallback.calls == 1
    assert execute_step(step_id, session_factory=factory, adapter_registry={"anthropic": fallback})["status"] == "settled"
    with factory() as session:
        step = session.get(Step, step_id)
        assert step.status == "succeeded" and step.calls == 2 and step.provider == "anthropic"
        attempts = list(session.scalars(select(Attempt).where(Attempt.step_id == step_id).order_by(Attempt.authorized_at)))
        assert len(attempts) == 2 and {item.provider for item in attempts} == {"openai", "anthropic"}
        original = next(item for item in attempts if item.provider == "openai")
        ledger = session.get(BudgetOperation, original.id)
        assert (original.status, original.usage_certainty, original.provider_request_id,
                original.response_json, ledger.status, ledger.reserved_usd, ledger.settled_usd) == original_receipt
        assert session.get(DesignOperation, "image_operation_one").payload == damaged


@pytest.mark.parametrize("damaged", [None, [], {"status": "authorized", "lease_expires_at": "invalid"},
                                      {"status": "authorized", "lease_expires_at": None},
                                      {"kind": "vision", "status": "claimed"},
                                      {"kind": "vision", "status": "running"},
                                      {"kind": "vision", "status": "unrecognized"}])
def test_corrupt_visual_capacity_before_text_authorization_never_sends(factory, damaged):
    run_id = seed(factory)
    seed_image(factory, synthetic_image_configuration())
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))
        session.get(DesignOperation, "image_operation_one").payload = deepcopy(damaged)
    first, fallback = SimulatedProvider("openai"), SimulatedProvider("anthropic")
    result = execute_step(step_id, session_factory=factory, adapter_registry={"openai": first, "anthropic": fallback})
    assert result["status"] == "persisted" and first.calls == 1 and fallback.calls == 0
    with factory() as session:
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == step_id)).one()
        assert attempt.completed_at is not None and attempt.provider == "openai"
        assert session.get(Step, step_id).calls == 1 and session.get(Step, step_id).status == "succeeded"
        assert session.get(DesignOperation, "image_operation_one").payload == damaged
        operations = [row for row in session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id)) if row.metadata_json.get("model_call") is True]
        assert len(operations) == 1 and operations[0].id == attempt.id and operations[0].status == "settled"


def test_statusless_legacy_review_supplement_is_not_an_inflight_image_call(factory, tmp_path):
    from dataclasses import asdict

    from round_robin.database.visual_models import DesignReview, DesignVersion
    from round_robin.orchestration.admission import (
        capacity_delay_seconds,
        provider_capacity_available,
    )
    from round_robin.visual.assets import validate_raster
    from round_robin.visual.service import saved_version_reviews

    from backend.tests.test_visual import png
    from backend.tests.test_visual_review_commit_mutation_regressions import (
        new_critique,
        new_receipt,
    )
    seed(factory)
    seed_image(factory, synthetic_image_configuration())
    raster = validate_raster(png())
    with factory.begin() as session:
        version = DesignVersion(id="version_old", session_id="design_image", version=1, canonical_hash=raster.canonical_hash,
                                original_hash=raster.original_hash, asset_path=str(tmp_path / "synthetic.png"),
                                width=raster.width, height=raster.height, source_kind="upload", provenance={})
        session.add(version)
        session.flush()
        receipt = new_receipt(version, "anthropic")
        critique = new_critique(version, receipt).model_dump(mode="json")
        session.add(DesignReview(id="review_old", session_id="design_image", version_id=version.id, provider="anthropic", receipt=asdict(receipt), critique=critique))
        session.add(DesignOperation(id="supplement_old", session_id="design_image", provider="anthropic",
                                    payload={"kind": "review_supplement", "version_id": version.id, "source_review_id": "review_old", "receipt": asdict(receipt), "critique": critique}))
    with factory() as session:
        reviews, supplements = saved_version_reviews(session, "version_old")
        assert len(reviews) == len(supplements) == 1
        assert capacity_delay_seconds(session) == 0
        assert provider_capacity_available(session, "openai")


@pytest.mark.parametrize("status", ["authorized", "unknown"])
def test_deleted_ambiguous_operation_cannot_be_treated_as_free_capacity(factory, status):
    from round_robin.database.visual_models import DesignSession
    from round_robin.orchestration.admission import (
        capacity_delay_seconds,
        provider_capacity_available,
    )
    seed(factory)
    seed_image(factory, synthetic_image_configuration())
    with factory.begin() as session:
        session.get(DesignSession, "design_image").status = "deleted"
        session.get(DesignOperation, "image_operation_one").payload = {"status": status}
    with factory() as session:
        assert capacity_delay_seconds(session) == 0
        assert provider_capacity_available(session, "openai")
        with pytest.raises(VisualLimit):
            image_capacity_expiry(session, session.get(DesignOperation, "image_operation_one"),
                                  session.get(DesignSession, "design_image"))


@pytest.mark.parametrize("status,ambiguous", [("queued", False), ("completed", False), ("authorized", True), ("unknown", True)])
def test_real_purge_tombstone_capacity_is_conservative(factory, tmp_path, status, ambiguous):
    from round_robin.database.models import utcnow
    from round_robin.database.visual_models import DesignSession
    from round_robin.orchestration.admission import (
        capacity_delay_seconds,
        provider_capacity_available,
    )
    from round_robin.visual.service import purge_designs
    seed(factory)
    seed_image(factory, synthetic_image_configuration())
    with factory.begin() as session:
        operation = session.get(DesignOperation, "image_operation_one")
        operation.payload = {**operation.payload, "status": status, "lease_expires_at": utcnow().isoformat()}
    with factory.begin() as session:
        purge_designs(session, "meeting_image", tmp_path)
    with factory() as session:
        assert session.get(DesignSession, "design_image").status == "deleted"
        assert "kind" not in session.get(DesignOperation, "image_operation_one").payload
        assert capacity_delay_seconds(session) == 0
        assert provider_capacity_available(session, "openai")
        operation, design = session.get(DesignOperation, "image_operation_one"), session.get(DesignSession, "design_image")
        if ambiguous:
            with pytest.raises(VisualLimit):
                image_capacity_expiry(session, operation, design)
        else:
            assert image_capacity_expiry(session, operation, design) is None


@pytest.mark.parametrize("expired", [False, True])
def test_valid_visual_lease_keeps_original_capacity_behavior(factory, monkeypatch, expired):
    from datetime import timedelta

    from round_robin.database.models import utcnow
    from round_robin.orchestration import admission
    seed(factory)
    seed_image(factory, synthetic_image_configuration())
    now = utcnow()
    with factory.begin() as session:
        operation = session.get(DesignOperation, "image_operation_one")
        operation.payload = {**operation.payload, "status": "authorized",
                             "lease_expires_at": (now + timedelta(seconds=-1 if expired else 30)).isoformat()}
    monkeypatch.setattr(admission, "utcnow", lambda: now)
    with factory() as session:
        assert admission.capacity_delay_seconds(session) == 0
        assert admission.provider_capacity_available(session, "openai")
        operation = session.get(DesignOperation, "image_operation_one")
        from round_robin.database.visual_models import DesignSession
        assert image_capacity_expiry(session, operation, session.get(DesignSession, "design_image")) == now + timedelta(seconds=-1 if expired else 30)


@pytest.mark.parametrize("providers,target,expected", [
    (["openai"], "openai", True),
    (["anthropic"], "openai", True),
    (["openai", "openai"], "openai", False),
    (["anthropic", "google"], "openai", True),
    (["openai", "anthropic", "google"], "openai", False),
])
def test_real_purged_tombstones_count_global_and_provider_slots(factory, tmp_path, providers, target, expected):
    from types import SimpleNamespace

    from round_robin.database.models import utcnow
    from round_robin.database.visual_models import DesignSession
    from round_robin.orchestration.admission import (
        capacity_delay_seconds,
        provider_capacity_available,
    )
    from round_robin.visual.service import purge_designs
    from round_robin.worker.image_tasks import _capacity
    seed(factory)
    seed_image(factory, synthetic_image_configuration())
    with factory.begin() as session:
        design = session.get(DesignSession, "design_image")
        operation = session.get(DesignOperation, "image_operation_one")
        operation.provider = providers[0]
        operation.payload = {**operation.payload, "kind": "vision", "status": "authorized"}
        for index, provider in enumerate(providers[1:], 1):
            session.add(DesignOperation(id=f"extra_visual_{index}", session_id="design_image", provider=provider,
                                        payload={"kind": "vision", "status": "unknown", "fence": 0, "epoch": 1}))
        for index, provider in enumerate(providers):
            identity = operation.id if index == 0 else f"extra_visual_{index}"
            session.add(BudgetOperation(id=identity, run_id=design.id, owner_id=design.owner_id,
                                       kind="visual_vision", status="unknown", reserved_usd="0.10", authorized_at=utcnow(),
                                       metadata_json={"model_call": True, "provider": provider, "session_id": design.id,
                                                      "fence": 0, "epoch": 1}))
    with factory.begin() as session:
        purge_designs(session, "meeting_image", tmp_path)
    with factory() as session:
        assert capacity_delay_seconds(session) == 0
        assert provider_capacity_available(session, target) is expected
        design = session.get(DesignSession, "design_image")
        money_before = {item.id: deepcopy({column.name: getattr(item, column.name) for column in item.__table__.columns})
                        for item in session.scalars(select(BudgetOperation))}
        candidate = SimpleNamespace(id="new_visual_candidate", provider=target, payload={"kind": "vision"})
        assert _capacity(session, design, candidate) is expected
        for item in session.scalars(select(DesignOperation)):
            assert image_capacity_expiry(session, item, design) > utcnow()
        assert {item.id: {column.name: getattr(item, column.name) for column in item.__table__.columns}
                for item in session.scalars(select(BudgetOperation))} == money_before


@pytest.mark.parametrize("damage", ["invalid_provider", "mismatched_owner"])
def test_ambiguous_tombstone_with_invalid_provider_or_scope_fails_closed(factory, tmp_path, damage):
    from round_robin.database.visual_models import DesignSession
    from round_robin.orchestration.admission import (
        capacity_delay_seconds,
        provider_capacity_available,
    )
    from round_robin.visual.service import purge_designs
    seed(factory)
    seed_image(factory, synthetic_image_configuration())
    with factory.begin() as session:
        operation = session.get(DesignOperation, "image_operation_one")
        operation.payload = {**operation.payload, "status": "authorized"}
        if damage == "invalid_provider": operation.provider = "not_a_provider"
    with factory.begin() as session:
        purge_designs(session, "meeting_image", tmp_path)
    if damage == "mismatched_owner":
        with factory.begin() as session:
            session.get(DesignSession, "design_image").owner_id = "owner_inconsistent"
    with factory() as session:
        assert capacity_delay_seconds(session) == 0
        assert provider_capacity_available(session, "google")
        with pytest.raises(VisualLimit):
            image_capacity_expiry(session, session.get(DesignOperation, "image_operation_one"),
                                  session.get(DesignSession, "design_image"))


@pytest.mark.parametrize("damage", ["invalid_provider", "mismatched_owner"])
def test_active_authorized_visual_with_invalid_provider_or_scope_fails_closed(factory, damage):
    from datetime import timedelta

    from round_robin.database.models import utcnow
    from round_robin.database.visual_models import DesignSession
    from round_robin.orchestration.admission import (
        capacity_delay_seconds,
        provider_capacity_available,
    )
    seed(factory)
    seed_image(factory, synthetic_image_configuration())
    with factory.begin() as session:
        operation = session.get(DesignOperation, "image_operation_one")
        operation.payload = {**operation.payload, "status": "authorized", "lease_expires_at": (utcnow() + timedelta(seconds=30)).isoformat()}
        if damage == "invalid_provider": operation.provider = "not_a_provider"
        if damage == "mismatched_owner": session.get(DesignSession, "design_image").owner_id = "owner_inconsistent"
    with factory() as session:
        assert capacity_delay_seconds(session) == 0
        assert provider_capacity_available(session, "google")
        with pytest.raises(VisualLimit):
            image_capacity_expiry(session, session.get(DesignOperation, "image_operation_one"),
                                  session.get(DesignSession, "design_image"))
