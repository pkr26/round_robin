"""Independent Fix25 adversarial inputs; synthetic rows, no provider or renderer."""
from dataclasses import asdict
from datetime import timedelta

import pytest
from round_robin.database.models import BudgetOperation, utcnow
from round_robin.database.visual_models import DesignOperation, DesignSession
from round_robin.visual import recovery
from round_robin.visual.iterations import VisualState

from backend.tests.test_dispatcher_visual_quarantine import (
    factory as factory,  # noqa: PLC0414
)
from backend.tests.test_dispatcher_visual_quarantine import (
    seed,
)
from backend.tests.test_image_provider import (
    image_configuration as image_configuration,  # noqa: PLC0414
)


@pytest.mark.parametrize("broken_first", [True, False])
def test_one_session_recovers_the_other_authorization_when_one_lease_is_unreadable(
    factory, image_configuration, monkeypatch, broken_first
):
    now = utcnow()
    design_id, first, first_storage = seed(
        factory, image_configuration, now, operation_status="authorized"
    )
    second, second_storage = "second_authorization", "second_storage"
    broken, valid = (first, second) if broken_first else (second, first)
    with factory.begin() as session:
        design = session.get(DesignSession, design_id)
        state = VisualState(**design.state)
        state.authorize(second, "independent_step", "generation", "0.31",
                        now=now.timestamp(), expected_fence=0, epoch=1,
                        review_calls=0, review_seconds=0)
        design.state = asdict(state)
        original = session.get(DesignOperation, first)
        session.add(DesignOperation(
            id=second, session_id=design_id, provider="openai",
            payload={**original.payload, "storage_reservation_id": second_storage,
                     "step_id": "independent_step",
                     "lease_expires_at": (now - timedelta(seconds=7)).isoformat()},
        ))
        session.add(BudgetOperation(
            id=second, run_id=design_id, owner_id=design.owner_id,
            kind="visual_generation", status="reserved", reserved_usd="0.31",
            metadata_json={"model_call": True, "provider": "openai", "session_id": design_id},
        ))
        session.add(DesignOperation(
            id=second_storage, session_id=design_id, provider="local",
            payload={"kind": "asset_reservation", "status": "reserved",
                     "external_operation_id": second},
        ))
    with factory.begin() as session:
        damaged = session.get(DesignOperation, broken)
        damaged.payload = {**damaged.payload, "lease_expires_at": "damaged-lease"}
    monkeypatch.setattr(recovery, "utcnow", lambda: now)
    assert recovery.reconcile_visual_liabilities(session_factory=factory) == 1
    assert recovery.reconcile_visual_liabilities(session_factory=factory) == 0
    with factory() as session:
        assert session.get(DesignOperation, broken).payload["status"] == "authorized"
        assert session.get(DesignOperation, valid).payload["status"] == "unknown"
        assert session.get(BudgetOperation, broken).status == "reserved"
        assert session.get(BudgetOperation, valid).status == "unknown"
        assert session.get(BudgetOperation, first).reserved_usd == "0.40"
        assert session.get(BudgetOperation, second).reserved_usd == "0.31"
        expected = {first: first_storage, second: second_storage}
        assert session.get(DesignOperation, expected[broken]).payload["status"] == "reserved"
        assert session.get(DesignOperation, expected[valid]).payload["status"] == "released"


def test_statusless_review_supplement_without_version_blocks_only_its_own_expiry(
    factory, image_configuration, monkeypatch
):
    now = utcnow()
    blocked, queued, _ = seed(factory, image_configuration, now,
                               suffix="supplement", consent_offset=-10)
    healthy, healthy_queue, _ = seed(factory, image_configuration, now,
                                      suffix="healthy", consent_offset=-10)
    with factory.begin() as session:
        session.add(DesignOperation(
            id="legacy_supplement", session_id=blocked, provider="local",
            payload={"kind": "review_supplement"},
        ))
    monkeypatch.setattr(recovery, "utcnow", lambda: now)
    assert recovery.reconcile_visual_liabilities(session_factory=factory) == 1
    assert recovery.reconcile_visual_liabilities(session_factory=factory) == 0
    with factory() as session:
        assert session.get(DesignSession, blocked).status == "active"
        assert session.get(DesignOperation, queued).payload["status"] == "queued"
        assert session.get(BudgetOperation, "visualfinish_" + blocked).status == "held"
        assert session.get(DesignOperation, "legacy_supplement").payload == {"kind": "review_supplement"}
        assert session.get(DesignSession, healthy).status == "expired"
        assert session.get(DesignOperation, healthy_queue).payload["status"] == "blocked"
        assert session.get(BudgetOperation, "visualfinish_" + healthy).status == "released"


@pytest.mark.parametrize("field,value", [("owner_id", "owner_elsewhere"),
                                         ("run_id", "some_other_run"),
                                         ("kind", "text_generation")])
def test_ambiguous_authorization_must_not_reconcile_a_foreign_ledger(
    factory, image_configuration, monkeypatch, field, value
):
    now = utcnow()
    design, operation, storage = seed(factory, image_configuration, now,
                                       operation_status="authorized")
    with factory.begin() as session:
        ledger = session.get(BudgetOperation, operation)
        setattr(ledger, field, value)
    monkeypatch.setattr(recovery, "utcnow", lambda: now)
    changed = recovery.reconcile_visual_liabilities(session_factory=factory)
    with factory() as session:
        observed = {"changed": changed, "ledger_status": session.get(BudgetOperation, operation).status,
                    "operation_status": session.get(DesignOperation, operation).payload["status"],
                    "storage_status": session.get(DesignOperation, storage).payload["status"],
                    "state_status": session.get(DesignSession, design).state["operations"][operation]["status"]}
        assert observed == {"changed": 0, "ledger_status": "reserved", "operation_status": "authorized",
                            "storage_status": "reserved", "state_status": "authorized"}
        assert session.get(BudgetOperation, operation).status == "reserved"
        assert session.get(DesignOperation, operation).payload["status"] == "authorized"
        assert session.get(DesignOperation, storage).payload["status"] == "reserved"
        assert session.get(DesignSession, design).state["operations"][operation]["status"] == "authorized"
