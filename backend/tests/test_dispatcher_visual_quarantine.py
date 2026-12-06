"""Core quarantine retains old liabilities without importing or dispatching images.

The funded-queue test exercises existing dispatcher behavior on the parent.
Recovery-specific cases additionally require the proposed broker-free module.
"""
from dataclasses import asdict
from datetime import timedelta
from decimal import Decimal

import pytest
from round_robin.database.models import Base, BudgetOperation, Meeting, Owner, utcnow
from round_robin.database.visual_models import DesignOperation, DesignSession
from round_robin.dispatcher import service
from round_robin.visual.iterations import VisualState
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.tests.test_image_provider import (
    image_configuration as image_configuration,  # noqa: PLC0414
)


def two_ticks(monkeypatch):
    class Stop:
        n = 0
        def is_set(self): return self.n >= 2
        def set(self): self.n = 2
        def wait(self, _seconds): self.n += 1
    stopped = Stop()
    calls = []
    monkeypatch.setattr(service.threading, "Event", lambda: stopped)
    monkeypatch.setattr(service.signal, "signal", lambda *_: None)
    monkeypatch.setattr(service.time, "monotonic", lambda: 0.0)
    monkeypatch.setattr(service, "reconcile_once", lambda: calls.append("text_reconcile"))
    monkeypatch.setattr(service, "dispatch_once", lambda: calls.append("text_dispatch"))
    return calls






@pytest.fixture
def factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'visual_recovery.sqlite'}")
    Base.metadata.create_all(engine)
    made = sessionmaker(engine, expire_on_commit=False)
    try:
        yield made
    finally:
        engine.dispose()


def seed(factory, configuration, now, *, suffix="one", status="active", operation_status="queued",
         admission_age=0, consent_offset=60, lease_offset=-1):
    design_id, operation_id, storage_id = (f"design_{suffix}", f"operation_{suffix}", f"storage_{suffix}")
    state = VisualState(mode="improve", maximum_usd="2", admitted_at=(now - timedelta(seconds=admission_age)).timestamp(),
                        paid_admitted=operation_status != "queued")
    if operation_status != "queued":
        # Authorize at the original saved admission instant, never send.
        state.authorize(operation_id, "step_one", "generation", "0.40", now=state.admitted_at,
                        expected_fence=0, epoch=1, review_calls=0, review_seconds=0)
        if operation_status == "unknown": state.settle(operation_id, None)
    state.status = status
    payload = {"kind": "generation", "status": operation_status, "dispatch_status": "pending",
               "owner_id": "owner_test", "session_id": design_id, "fence": 0, "epoch": 1,
               "step_id": "step_one", "initial_admission_expires_at": (now + timedelta(seconds=consent_offset)).isoformat()}
    if operation_status != "queued":
        payload.update(lease_owner="original_lease", lease_expires_at=(now + timedelta(seconds=lease_offset)).isoformat(),
                       storage_reservation_id=storage_id, request_hash="saved_noncontent_request_identity")
    with factory.begin() as session:
        if session.get(Owner, "owner_test") is None: session.add(Owner(id="owner_test"))
        session.add(Meeting(id=f"meeting_{suffix}", owner_id="owner_test", title="Synthetic recovery"))
        session.flush()
        session.add(DesignSession(id=design_id, meeting_id=f"meeting_{suffix}", owner_id="owner_test", mode="improve",
                                  status=status, frozen_brief={}, recipients=["openai", "anthropic", "google"],
                                  maximum_usd="2", configuration=configuration, state=asdict(state)))
        session.flush()
        session.add(DesignOperation(id=operation_id, session_id=design_id, provider="openai", payload=payload))
        session.add(BudgetOperation(id=f"visualfinish_{design_id}", run_id=design_id, owner_id="owner_test",
                                    kind="visual_finish_hold", status="held", reserved_usd="0.20",
                                    metadata_json={"target_tag": None, "roles_remaining": []}))
        if operation_status != "queued":
            session.add(BudgetOperation(id=operation_id, run_id=design_id, owner_id="owner_test", kind="visual_generation",
                                        status="unknown" if operation_status == "unknown" else "reserved", reserved_usd="0.40",
                                        metadata_json={"model_call": True, "provider": "openai", "session_id": design_id}))
            session.add(DesignOperation(id=storage_id, session_id=design_id, provider="local",
                                       payload={"kind": "asset_reservation", "status": "reserved", "external_operation_id": operation_id}))
    return design_id, operation_id, storage_id


def test_core_without_image_environment_preserves_funded_live_queue(factory, image_configuration, monkeypatch):
    # This retains the original probe's saved, actually validated synthetic
    # configuration, then removes only this dispatcher's funding environment.
    now = utcnow()
    design_id, operation_id, _ = seed(factory, image_configuration, now)
    monkeypatch.setenv("ROUND_ROBIN_BROKER_URL", "redis://127.0.0.1:56379/0")
    monkeypatch.setenv("ROUND_ROBIN_IMAGE_BROKER_URL", "redis://127.0.0.1:56379/1")
    from round_robin.worker import image_tasks
    original_reconcile = image_tasks.reconcile_image_operations
    monkeypatch.setattr(image_tasks, "reconcile_image_operations", lambda: original_reconcile(session_factory=factory))
    published = []
    original_dispatch = image_tasks.dispatch_pending_image_operations
    monkeypatch.setattr(image_tasks, "dispatch_pending_image_operations", lambda: original_dispatch(session_factory=factory, sender=published.append))
    # Exercise the real core recovery wrapper using the owned database.
    monkeypatch.setattr(service, "SessionLocal", factory)
    monkeypatch.delenv("ROUND_ROBIN_IMAGE_CONFIG_FILE", raising=False)
    monkeypatch.setenv("ROUND_ROBIN_PAID_ACCESS", "0")
    calls = two_ticks(monkeypatch)
    service.main()
    assert calls == ["text_reconcile", "text_dispatch"] * 2
    with factory() as session:
        assert session.get(DesignSession, design_id).status == "active"
        assert session.get(DesignSession, design_id).state["paid_admitted"] is False
        assert session.get(DesignOperation, operation_id).payload["status"] == "queued"
        assert session.get(BudgetOperation, f"visualfinish_{design_id}").status == "held"
    assert published == []


@pytest.mark.parametrize("lease_offset,expected", [(-1, "unknown"), (0, "unknown"), (1, "authorized")])
def test_recovery_only_observes_expired_authorizations_and_keeps_money(factory, image_configuration, monkeypatch, lease_offset, expected):
    from round_robin.visual import recovery
    now = utcnow()
    design_id, operation_id, storage_id = seed(factory, image_configuration, now, operation_status="authorized", lease_offset=lease_offset)
    monkeypatch.setattr(recovery, "utcnow", lambda: now)
    monkeypatch.delenv("ROUND_ROBIN_IMAGE_CONFIG_FILE", raising=False)
    monkeypatch.setenv("ROUND_ROBIN_PAID_ACCESS", "0")
    assert recovery.reconcile_visual_liabilities(session_factory=factory) == (expected == "unknown")
    with factory() as session:
        design, operation, ledger = session.get(DesignSession, design_id), session.get(DesignOperation, operation_id), session.get(BudgetOperation, operation_id)
        assert design.status == "active" and design.state["request_count"] == design.state["submission_count"] == 1
        assert operation.payload["status"] == expected
        assert ledger.status == ("unknown" if expected == "unknown" else "reserved")
        assert Decimal(ledger.reserved_usd) == Decimal("0.40") and ledger.settled_usd is None
        assert session.get(DesignOperation, storage_id).payload["status"] == ("released" if expected == "unknown" else "reserved")
    assert recovery.reconcile_visual_liabilities(session_factory=factory) == 0


@pytest.mark.parametrize("consent_offset", [-1, 0, 1])
def test_recovery_preserves_original_admission_expiry(factory, image_configuration, monkeypatch, consent_offset):
    from round_robin.visual import recovery
    now = utcnow()
    design_id, operation_id, _ = seed(factory, image_configuration, now, consent_offset=consent_offset)
    monkeypatch.setattr(recovery, "utcnow", lambda: now)
    expected = "expired" if consent_offset <= 0 else "active"
    assert recovery.reconcile_visual_liabilities(session_factory=factory) == (expected == "expired")
    with factory() as session:
        design = session.get(DesignSession, design_id)
        assert design.status == design.state["status"] == expected
        assert design.execution_fence == (expected == "expired")
        assert session.get(DesignOperation, operation_id).payload["status"] == ("blocked" if expected == "expired" else "queued")
        assert session.get(BudgetOperation, f"visualfinish_{design_id}").status == ("released" if expected == "expired" else "held")


@pytest.mark.parametrize("age", [1799, 1800, 1801])
def test_saved_paid_deadline_releases_only_unused_pool(factory, image_configuration, monkeypatch, age):
    from round_robin.visual import recovery
    now = utcnow()
    design_id, operation_id, _ = seed(factory, image_configuration, now, operation_status="unknown", admission_age=age)
    monkeypatch.setattr(recovery, "utcnow", lambda: now)
    assert recovery.reconcile_visual_liabilities(session_factory=factory) == (age >= 1800)
    with factory() as session:
        design = session.get(DesignSession, design_id)
        assert design.status == ("expired" if age >= 1800 else "active")
        assert session.get(DesignOperation, operation_id).payload["status"] == "unknown"
        ledger = session.get(BudgetOperation, operation_id)
        assert ledger.status == "unknown" and ledger.reserved_usd == "0.40" and ledger.settled_usd is None
        assert session.get(BudgetOperation, f"visualfinish_{design_id}").status == ("released" if age >= 1800 else "held")


@pytest.mark.parametrize("status", ["cancelled", "completed", "quarantined", "deleted", "expired"])
def test_terminal_unused_pool_cleanup_keeps_tombstones_and_unknown_liability(factory, image_configuration, status):
    from round_robin.visual import recovery
    now = utcnow()
    design_id, operation_id, _ = seed(factory, image_configuration, now, operation_status="unknown", status=status)
    tombstone = {"status": "unknown", "request_hash": "saved_noncontent_request_identity", "capacity_expires_at": now.isoformat()}
    with factory.begin() as session:
        session.get(DesignOperation, operation_id).payload = tombstone
    recovery.reconcile_visual_liabilities(session_factory=factory)
    with factory() as session:
        assert session.get(DesignSession, design_id).status == status
        assert session.get(DesignOperation, operation_id).payload == tombstone
        assert session.get(BudgetOperation, operation_id).status == "unknown"
        assert session.get(BudgetOperation, operation_id).reserved_usd == "0.40"
        assert session.get(BudgetOperation, f"visualfinish_{design_id}").status == "released"


@pytest.mark.parametrize("broken", ["lease", "missing_ledger", "missing_state"])
def test_ambiguous_legacy_authority_rolls_back_only_that_session(factory, image_configuration, monkeypatch, broken):
    from round_robin.visual import recovery
    now = utcnow()
    a, op_a, storage_a = seed(factory, image_configuration, now, suffix="broken", operation_status="authorized")
    b, op_b, _ = seed(factory, image_configuration, now, suffix="valid", operation_status="authorized")
    with factory.begin() as session:
        if broken == "lease":
            operation = session.get(DesignOperation, op_a)
            operation.payload = {**operation.payload, "lease_expires_at": "not-a-time"}
        elif broken == "missing_ledger": session.delete(session.get(BudgetOperation, op_a))
        else:
            design = session.get(DesignSession, a)
            design.state = {**design.state, "operations": {}}
    monkeypatch.setattr(recovery, "utcnow", lambda: now)
    recovery.reconcile_visual_liabilities(session_factory=factory)
    with factory() as session:
        assert session.get(DesignOperation, op_a).payload["status"] == "authorized"
        assert session.get(DesignOperation, storage_a).payload["status"] == "reserved"
        assert session.get(DesignOperation, op_b).payload["status"] == "unknown"
        assert session.get(BudgetOperation, op_b).status == "unknown"
        assert session.get(DesignSession, b).state["operations"][op_b]["status"] == "unknown"


def test_recovery_never_releases_foreign_storage_or_reopens_unknown_work(factory, image_configuration, monkeypatch):
    from round_robin.visual import recovery
    now = utcnow()
    _a, operation_a, own_storage = seed(factory, image_configuration, now, suffix="a", operation_status="authorized")
    _b, operation_b, foreign_storage = seed(factory, image_configuration, now, suffix="b", operation_status="unknown")
    with factory.begin() as session:
        operation = session.get(DesignOperation, operation_a)
        operation.payload = {**operation.payload, "storage_reservation_id": foreign_storage}
    monkeypatch.setattr(recovery, "utcnow", lambda: now)
    assert recovery.reconcile_visual_liabilities(session_factory=factory) == 1
    with factory() as session:
        operation = session.get(DesignOperation, operation_a)
        assert operation.payload["status"] == "unknown" and operation.payload["storage_release_unconfirmed"] is True
        assert session.get(DesignOperation, own_storage).payload["status"] == "reserved"
        assert session.get(DesignOperation, foreign_storage).payload["status"] == "reserved"
        assert session.get(DesignOperation, operation_b).payload["status"] == "unknown"
        assert session.get(BudgetOperation, operation_a).reserved_usd == "0.40"
        assert session.get(BudgetOperation, operation_b).reserved_usd == "0.40"
    assert recovery.reconcile_visual_liabilities(session_factory=factory) == 0


def test_recovery_keeps_recorded_highwater_when_billing_is_unknown(factory, image_configuration):
    from round_robin.visual.recovery import reconcile_visual_liabilities
    now = utcnow()
    _, operation_id, _ = seed(factory, image_configuration, now, operation_status="authorized")
    with factory.begin() as session:
        ledger = session.get(BudgetOperation, operation_id)
        ledger.status, ledger.settled_usd = "unknown", "0.75"
    assert reconcile_visual_liabilities(session_factory=factory) == 1
    with factory() as session:
        ledger = session.get(BudgetOperation, operation_id)
        assert ledger.status == "unknown" and ledger.reserved_usd == "0.40" and ledger.settled_usd == "0.75"
