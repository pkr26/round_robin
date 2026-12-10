"""Expired visual recovery must conserve only its own paid-operation ledger.

Exercise the public recovery transaction with persisted identity combinations;
no provider, broker, funding configuration or private recovery stub is used.
"""
from copy import deepcopy
from dataclasses import asdict
from datetime import timedelta

import pytest
from round_robin.database.models import BudgetOperation, Meeting, Owner, utcnow
from round_robin.database.visual_models import DesignOperation, DesignSession
from round_robin.visual import recovery
from round_robin.visual.iterations import VisualState

from backend.tests.test_dispatcher_visual_quarantine import (
    factory as factory,  # noqa: PLC0414
)

PAID_KINDS = ("generation", "edit", "vision")


def seed_authorization(factory, now, *, suffix, kind):
    owner_id, design_id = f"owner_{suffix}", f"design_{suffix}"
    operation_id, storage_id = f"operation_{suffix}", f"storage_{suffix}"
    state = VisualState(mode="improve", maximum_usd="2", admitted_at=now.timestamp(),
                        version_count=int(kind == "edit"))
    state.authorize(operation_id, "saved_step", kind, "0.40", now=now.timestamp(),
                    expected_fence=0, epoch=1, review_calls=0, review_seconds=0)
    with factory.begin() as session:
        session.add(Owner(id=owner_id))
        session.add(Meeting(id=f"meeting_{suffix}", owner_id=owner_id, title="Recovery identity fixture"))
        session.flush()
        session.add(DesignSession(id=design_id, meeting_id=f"meeting_{suffix}", owner_id=owner_id,
                                  mode="improve", status="active", frozen_brief={}, recipients=[],
                                  maximum_usd="2", configuration={}, state=asdict(state)))
        session.flush()
        session.add(DesignOperation(id=operation_id, session_id=design_id, provider="synthetic",
                                    payload={"kind": kind, "status": "authorized", "dispatch_status": "sent",
                                             "lease_owner": "original_executor",
                                             "lease_expires_at": (now - timedelta(seconds=1)).isoformat(),
                                             "storage_reservation_id": storage_id,
                                             "request_hash": "saved_request_identity"}))
        session.add(BudgetOperation(id=operation_id, run_id=design_id, owner_id=owner_id,
                                    kind=f"visual_{kind}", status="reserved", reserved_usd="0.40",
                                    settled_usd=None, metadata_json={"model_call": True}))
        session.add(DesignOperation(id=storage_id, session_id=design_id, provider="local",
                                    payload={"kind": "asset_reservation", "status": "reserved",
                                             "external_operation_id": operation_id}))
    return owner_id, design_id, operation_id, storage_id


def snapshot(session, identity):
    _owner_id, design_id, operation_id, storage_id = identity
    design = session.get(DesignSession, design_id)
    operation = session.get(DesignOperation, operation_id)
    ledger = session.get(BudgetOperation, operation_id)
    storage = session.get(DesignOperation, storage_id)
    return deepcopy({
        "design": (design.status, design.revision, design.execution_fence, design.deployment_epoch,
                   design.state, design.configuration, design.preflight),
        "operation": (operation.session_id, operation.provider, operation.payload),
        "ledger": (ledger.owner_id, ledger.run_id, ledger.kind, ledger.status,
                   ledger.reserved_usd, ledger.settled_usd, ledger.metadata_json),
        "storage": (storage.session_id, storage.provider, storage.payload),
    })


def assert_recovered(session, identity, *, highwater=None):
    _owner_id, design_id, operation_id, storage_id = identity
    design = session.get(DesignSession, design_id)
    operation = session.get(DesignOperation, operation_id)
    ledger = session.get(BudgetOperation, operation_id)
    assert design.status == "active"
    assert design.state["operations"][operation_id]["status"] == "unknown"
    assert design.state["operations"][operation_id]["bound"] == "0.40"
    assert design.state["request_count"] == 1
    assert operation.payload["status"] == "unknown"
    assert operation.payload["dispatch_status"] == "done"
    assert operation.payload["lease_owner"] is None and operation.payload["lease_expires_at"] is None
    assert operation.payload["request_hash"] == "saved_request_identity"
    assert ledger.status == "unknown" and ledger.reserved_usd == "0.40" and ledger.settled_usd == highwater
    assert session.get(DesignOperation, storage_id).payload["status"] == "released"


@pytest.mark.parametrize("kind", PAID_KINDS)
@pytest.mark.parametrize("same_owner", [True, False], ids=["owner_matches", "owner_differs"])
@pytest.mark.parametrize("same_run", [True, False], ids=["design_matches", "design_differs"])
@pytest.mark.parametrize("ledger_kind_relation", ["matching", "other_visual", "text"])
def test_expired_recovery_binds_paid_ledger_identity_and_preserves_independent_neighbor(
        factory, monkeypatch, kind, same_owner, same_run, ledger_kind_relation):
    now = utcnow()
    target = seed_authorization(factory, now, suffix="target", kind=kind)
    neighbor_kind = PAID_KINDS[(PAID_KINDS.index(kind) + 1) % len(PAID_KINDS)]
    neighbor = seed_authorization(factory, now, suffix="neighbor", kind=neighbor_kind)
    expected_valid = same_owner and same_run and ledger_kind_relation == "matching"
    with factory.begin() as session:
        ledger = session.get(BudgetOperation, target[2])
        ledger.owner_id = target[0] if same_owner else neighbor[0]
        ledger.run_id = target[1] if same_run else neighbor[1]
        ledger.kind = (f"visual_{kind}" if ledger_kind_relation == "matching" else
                       f"visual_{neighbor_kind}" if ledger_kind_relation == "other_visual" else "model")
        observed = session.get(BudgetOperation, neighbor[2])
        observed.status, observed.settled_usd = "unknown", "0.75"
    with factory() as session:
        original_target = snapshot(session, target)
    monkeypatch.setattr(recovery, "utcnow", lambda: now)
    monkeypatch.delenv("ROUND_ROBIN_IMAGE_CONFIG_FILE", raising=False)
    monkeypatch.setenv("ROUND_ROBIN_PAID_ACCESS", "0")

    assert recovery.reconcile_visual_liabilities(session_factory=factory) == 1 + int(expected_valid)
    with factory() as session:
        assert_recovered(session, neighbor, highwater="0.75")
        if expected_valid:
            assert_recovered(session, target)
        else:
            assert snapshot(session, target) == original_target
        after_first = (snapshot(session, target), snapshot(session, neighbor))

    assert recovery.reconcile_visual_liabilities(session_factory=factory) == 0
    with factory() as session:
        assert (snapshot(session, target), snapshot(session, neighbor)) == after_first
