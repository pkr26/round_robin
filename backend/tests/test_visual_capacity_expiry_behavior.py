"""Image executor leases expire without erasing money or deletion fences."""

from copy import deepcopy
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from backend.tests.test_image_provider import image_configuration as image_configuration
from backend.tests.test_image_worker import FakeImageAdapter, image_factory as image_factory, seed_image
from round_robin.database.models import BudgetOperation, Meeting, utcnow
from round_robin.database.visual_models import DesignOperation, DesignSession, DesignVersion
from round_robin.orchestration.budget import aware, operations_exposure
from round_robin.visual.iterations import VisualLimit
from round_robin.visual.service import purge_designs
from round_robin.worker import image_tasks


def other_candidate(factory, design_id, operation_id):
    with factory.begin() as session:
        original, operation = session.get(DesignSession, design_id), session.get(DesignOperation, operation_id)
        session.add(Meeting(id="meeting_other_capacity", owner_id=original.owner_id, title="Other"))
        session.flush()
        values = {column.name: deepcopy(getattr(original, column.name)) for column in DesignSession.__table__.columns
                  if column.name not in {"id", "meeting_id"}}
        session.add(DesignSession(id="design_other_capacity", meeting_id="meeting_other_capacity", **values))
        session.flush()
        session.add(DesignOperation(id="operation_other_capacity", session_id="design_other_capacity", provider="openai",
                                    payload={**operation.payload, "session_id": "design_other_capacity"}))


def capacity(factory):
    with factory() as session:
        return image_tasks._capacity(session, session.get(DesignSession, "design_other_capacity"),
                                     session.get(DesignOperation, "operation_other_capacity"))


def money_snapshot(factory, operation_id):
    with factory() as session:
        row = session.get(BudgetOperation, operation_id)
        return {column.name: deepcopy(getattr(row, column.name)) for column in BudgetOperation.__table__.columns}


def assert_preserved(factory, design_id, operation_id, original_money):
    assert money_snapshot(factory, operation_id) == original_money
    with factory() as session:
        design = session.get(DesignSession, design_id)
        assert design.status == "deleted" and design.execution_fence > 0
        assert design.frozen_brief == {} and design.preflight is None
        assert session.scalar(select(DesignVersion).where(DesignVersion.session_id == design_id)) is None
        assert operations_exposure([session.get(BudgetOperation, operation_id)]) == Decimal("0.40")
        payload = session.get(DesignOperation, operation_id).payload
        assert "kind" not in payload and "owner_id" not in payload and "session_id" not in payload
        assert "receipt" not in payload and "edit_intent" not in payload and "lease_owner" not in payload


@pytest.mark.parametrize("boundary", ["equal", "after"])
def test_real_delete_during_image_send_has_bounded_capacity_and_keeps_money(
    image_factory, image_configuration, tmp_path, monkeypatch, boundary
):
    design_id, operation_id = seed_image(image_factory, image_configuration)
    other_candidate(image_factory, design_id, operation_id)
    observed = {}

    def delete_during_send(packet, authorization):
        with image_factory() as session:
            observed["expiry"] = aware(session.get(BudgetOperation, operation_id).authorized_at) + timedelta(seconds=720)
        with image_factory.begin() as session:
            purge_designs(session, "meeting_image", tmp_path)
        observed["money"] = money_snapshot(image_factory, operation_id)
        assert not capacity(image_factory)

    adapter = FakeImageAdapter("openai", image_configuration, image_factory, callback=delete_during_send)
    assert image_tasks.execute_image_operation(operation_id, session_factory=image_factory,
        provider_registry={"openai": adapter}, artifact_directory=tmp_path) == {"status": "persistence_unconfirmed"}
    instant = observed["expiry"] + timedelta(seconds=boundary == "after")
    monkeypatch.setattr(image_tasks, "utcnow", lambda: instant)
    assert capacity(image_factory)
    assert_preserved(image_factory, design_id, operation_id, observed["money"])
    image_tasks.execute_image_operation(operation_id, session_factory=image_factory,
        provider_registry={"openai": adapter}, artifact_directory=tmp_path)
    assert adapter.calls == 1
    assert list(tmp_path.rglob("*.png")) == []
    fresh_adapter = FakeImageAdapter("openai", image_configuration, image_factory)
    assert image_tasks.execute_image_operation("operation_other_capacity", session_factory=image_factory,
        provider_registry={"openai": fresh_adapter}, artifact_directory=tmp_path) == {"status": "persisted"}
    assert fresh_adapter.calls == 1
    assert_preserved(image_factory, design_id, operation_id, observed["money"])


class LostImageAdapter(FakeImageAdapter):
    def submit(self, packet, authorization, *, idempotency_key):
        self._received(packet, authorization)
        raise KeyboardInterrupt


@pytest.mark.parametrize("status", ["authorized", "unknown"])
@pytest.mark.parametrize("boundary", ["equal", "after", "thirty_days"])
def test_legacy_purged_operation_recovers_from_scoped_original_authorization(
    image_factory, image_configuration, tmp_path, monkeypatch, status, boundary
):
    design_id, operation_id = seed_image(image_factory, image_configuration)
    other_candidate(image_factory, design_id, operation_id)
    adapter = LostImageAdapter("openai", image_configuration, image_factory)
    with pytest.raises(KeyboardInterrupt):
        image_tasks.execute_image_operation(operation_id, session_factory=image_factory,
            provider_registry={"openai": adapter}, artifact_directory=tmp_path)
    with image_factory() as session:
        expiry = aware(session.get(BudgetOperation, operation_id).authorized_at) + timedelta(seconds=720)
    if status == "unknown":
        monkeypatch.setattr(image_tasks, "utcnow", lambda: expiry + timedelta(seconds=1))
        assert image_tasks.reconcile_image_operations(session_factory=image_factory) == 1
    with image_factory.begin() as session:
        purge_designs(session, "meeting_image", tmp_path)
        operation = session.get(DesignOperation, operation_id)
        # Byte shape written by the old production purge: no timing survives.
        operation.payload = {key: value for key, value in operation.payload.items()
                             if key in {"operation_id", "provider_job_id", "request_hash", "status", "bound_usd",
                                        "actual_usd", "fence", "epoch", "unknown_outcome"}}
    original_money = money_snapshot(image_factory, operation_id)
    instant = expiry + (timedelta(days=30) if boundary == "thirty_days" else timedelta(seconds=boundary == "after"))
    monkeypatch.setattr(image_tasks, "utcnow", lambda: instant)
    assert capacity(image_factory)
    assert_preserved(image_factory, design_id, operation_id, original_money)
    with image_factory() as session:
        original_payload = deepcopy(session.get(DesignOperation, operation_id).payload)
    image_tasks.reconcile_image_operations(session_factory=image_factory)
    with image_factory() as session:
        assert session.get(DesignOperation, operation_id).payload == original_payload
    assert_preserved(image_factory, design_id, operation_id, original_money)
    image_tasks.execute_image_operation(operation_id, session_factory=image_factory,
        provider_registry={"openai": adapter}, artifact_directory=tmp_path)
    assert adapter.calls == 1


def test_purge_replay_preserves_finite_noncontent_capacity_bound(image_factory, image_configuration, tmp_path):
    design_id, operation_id = seed_image(image_factory, image_configuration)
    adapter = LostImageAdapter("openai", image_configuration, image_factory)
    with pytest.raises(KeyboardInterrupt):
        image_tasks.execute_image_operation(operation_id, session_factory=image_factory,
            provider_registry={"openai": adapter}, artifact_directory=tmp_path)
    original_money = money_snapshot(image_factory, operation_id)
    with image_factory.begin() as session:
        purge_designs(session, "meeting_image", tmp_path)
    with image_factory() as session:
        first_payload = deepcopy(session.get(DesignOperation, operation_id).payload)
    assert first_payload["capacity_expires_at"]
    for _ in range(2):
        with image_factory.begin() as session:
            purge_designs(session, "meeting_image", tmp_path)
        with image_factory() as session:
            assert session.get(DesignOperation, operation_id).payload == first_payload
    assert_preserved(image_factory, design_id, operation_id, original_money)


@pytest.mark.parametrize("damage", ["missing", "owner", "session", "provider", "kind", "metadata_session"])
def test_unbound_legacy_tombstone_never_becomes_image_dispatch_authority(
    image_factory, image_configuration, tmp_path, monkeypatch, damage
):
    design_id, operation_id = seed_image(image_factory, image_configuration)
    other_candidate(image_factory, design_id, operation_id)
    adapter = LostImageAdapter("openai", image_configuration, image_factory)
    with pytest.raises(KeyboardInterrupt):
        image_tasks.execute_image_operation(operation_id, session_factory=image_factory,
            provider_registry={"openai": adapter}, artifact_directory=tmp_path)
    with image_factory.begin() as session:
        purge_designs(session, "meeting_image", tmp_path)
        operation = session.get(DesignOperation, operation_id)
        operation.payload = {**operation.payload, "capacity_expires_at": (utcnow() - timedelta(days=1)).isoformat()}
        ledger = session.get(BudgetOperation, operation_id)
        if damage == "missing":
            session.delete(ledger)
        elif damage == "owner":
            ledger.owner_id = "owner_foreign"
        elif damage == "session":
            ledger.run_id = "design_foreign"
        elif damage == "provider":
            ledger.metadata_json = {**ledger.metadata_json, "provider": "google"}
        elif damage == "kind":
            ledger.kind = "finish_hold"
        else:
            ledger.metadata_json = {**ledger.metadata_json, "session_id": "design_foreign"}
    try:
        available = capacity(image_factory)
    except (VisualLimit, ValueError, TypeError):
        available = False
    assert not available
    fresh_adapter = FakeImageAdapter("openai", image_configuration, image_factory)
    result = image_tasks.execute_image_operation("operation_other_capacity", session_factory=image_factory,
        provider_registry={"openai": fresh_adapter}, artifact_directory=tmp_path)
    assert result["status"] in {"blocked", "capacity_wait"} and fresh_adapter.calls == 0
    with image_factory() as session:
        assert session.get(BudgetOperation, "operation_other_capacity") is None
    assert adapter.calls == 1
