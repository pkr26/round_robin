"""Synthetic recovery properties shared by the legacy and core maintenance paths.

The parent has the public worker reconciler. The repaired tree has the public
broker-free reconciler. Select that real implementation only after fixtures set
up the synthetic environment; preserve every behavioral assertion below.
"""
import importlib
from copy import deepcopy
from dataclasses import asdict
from datetime import timedelta

import pytest
from round_robin.database.models import Base, BudgetOperation, Meeting, Owner, utcnow
from round_robin.database.visual_models import DesignOperation, DesignSession
from round_robin.visual.iterations import VisualState
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.tests.test_image_provider import (
    image_configuration as image_configuration,  # noqa: PLC0414
)

recovery = None


@pytest.fixture(autouse=True)
def recovery_implementation(image_configuration, monkeypatch):
    try:
        target = importlib.import_module("round_robin.visual.recovery")
    except ModuleNotFoundError as error:
        if error.name != "round_robin.visual.recovery":
            raise
        # This legacy adapter names the real existing public reconciler. It
        # neither copies recovery code nor publishes work to these namespaces.
        monkeypatch.setenv("ROUND_ROBIN_BROKER_URL", "redis://127.0.0.1:56379/0")
        monkeypatch.setenv("ROUND_ROBIN_IMAGE_BROKER_URL", "redis://127.0.0.1:56379/1")
        target = importlib.import_module("round_robin.worker.image_tasks")
        monkeypatch.setattr(target, "reconcile_visual_liabilities",
                            target.reconcile_image_operations, raising=False)
    monkeypatch.setitem(globals(), "recovery", target)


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


def snapshot(factory, design_id, operation_id, storage_id):
    with factory() as session:
        design = session.get(DesignSession, design_id)
        op = session.get(DesignOperation, operation_id)
        ledger = session.get(BudgetOperation, operation_id)
        storage = session.get(DesignOperation, storage_id)
        return deepcopy((design.status, design.state, design.revision, op.payload,
                         ledger.owner_id, ledger.run_id, ledger.kind, ledger.status,
                         ledger.reserved_usd, ledger.settled_usd, storage.payload))


@pytest.mark.parametrize('broken_first', [True, False])
def test_exception_after_ledger_mutation_rolls_back_and_later_retry_succeeds(factory, image_configuration, monkeypatch, broken_first):
    now = utcnow()
    suffixes = ['victim', 'neighbor'] if broken_first else ['neighbor', 'victim']
    entries = {suffix: seed(factory, image_configuration, now, suffix=suffix, operation_status='authorized') for suffix in suffixes}
    before = snapshot(factory, *entries['victim'])
    original = recovery.reconcile_operation
    seen = []
    def injected(session, identity, *args):
        result = original(session, identity, *args)
        seen.append(identity)
        if identity == entries['victim'][1]:
            raise ValueError('injected after ledger mutation')
        return result
    monkeypatch.setattr(recovery, 'utcnow', lambda: now)
    monkeypatch.setattr(recovery, 'reconcile_operation', injected)
    assert recovery.reconcile_visual_liabilities(session_factory=factory) == 1
    assert set(seen) == {entries['victim'][1], entries['neighbor'][1]}
    assert snapshot(factory, *entries['victim']) == before
    neighbor = snapshot(factory, *entries['neighbor'])
    assert neighbor[3]['status'] == 'unknown' and neighbor[7] == 'unknown' and neighbor[-1]['status'] == 'released'
    monkeypatch.setattr(recovery, 'reconcile_operation', original)
    assert recovery.reconcile_visual_liabilities(session_factory=factory) == 1
    victim = snapshot(factory, *entries['victim'])
    assert victim[3]['status'] == 'unknown' and victim[7] == 'unknown' and victim[-1]['status'] == 'released'
    assert recovery.reconcile_visual_liabilities(session_factory=factory) == 0
    assert snapshot(factory, *entries['victim']) == victim
    assert snapshot(factory, *entries['neighbor']) == neighbor


def test_live_then_expired_foreign_identity_is_preserved_until_repaired(factory, image_configuration, monkeypatch):
    now = utcnow()
    ids = seed(factory, image_configuration, now, suffix='temporal', operation_status='authorized', lease_offset=1)
    with factory.begin() as session:
        ledger = session.get(BudgetOperation, ids[1])
        ledger.kind = 'visual_edit'
    initial = snapshot(factory, *ids)
    monkeypatch.setattr(recovery, 'utcnow', lambda: now)
    assert recovery.reconcile_visual_liabilities(session_factory=factory) == 0
    assert snapshot(factory, *ids) == initial
    monkeypatch.setattr(recovery, 'utcnow', lambda: now + timedelta(seconds=1))
    assert recovery.reconcile_visual_liabilities(session_factory=factory) == 0
    assert snapshot(factory, *ids) == initial
    with factory.begin() as session:
        session.get(BudgetOperation, ids[1]).kind = 'visual_generation'
    assert recovery.reconcile_visual_liabilities(session_factory=factory) == 1
    recovered = snapshot(factory, *ids)
    assert recovered[3]['status'] == 'unknown' and recovered[7] == 'unknown' and recovered[-1]['status'] == 'released'
    assert recovery.reconcile_visual_liabilities(session_factory=factory) == 0
    assert snapshot(factory, *ids) == recovered


def take(factory, ids):
    d, o, s = ids
    with factory() as session:
        return deepcopy((session.get(DesignSession,d).state, session.get(DesignOperation,o).payload,
                         session.get(BudgetOperation,o).status, session.get(BudgetOperation,o).reserved_usd,
                         session.get(DesignOperation,s).payload))


def test_failure_after_storage_mutation_reverts_all_and_retry(factory, image_configuration, monkeypatch):
    now=utcnow()
    bad=seed(factory,image_configuration,now,suffix='post_storage',operation_status='authorized')
    good=seed(factory,image_configuration,now,suffix='post_storage_neighbor',operation_status='authorized')
    before=take(factory,bad)
    original=recovery._release_linked_storage
    visited=[]
    def interrupt(session,design,operation):
        original(session,design,operation)
        visited.append(operation.id)
        if operation.id==bad[1]:
            assert session.get(DesignOperation,bad[2]).payload['status']=='released'
            raise ValueError('after storage release before commit')
    monkeypatch.setattr(recovery,'utcnow',lambda:now)
    monkeypatch.setattr(recovery,'_release_linked_storage',interrupt)
    assert recovery.reconcile_visual_liabilities(session_factory=factory)==1
    assert set(visited)=={bad[1],good[1]}
    assert take(factory,bad)==before
    assert take(factory,good)[1]['status']=='unknown'
    monkeypatch.setattr(recovery,'_release_linked_storage',original)
    assert recovery.reconcile_visual_liabilities(session_factory=factory)==1
    recovered=take(factory,bad)
    assert recovered[1]['status']=='unknown' and recovered[2]=='unknown' and recovered[4]['status']=='released'
    assert recovery.reconcile_visual_liabilities(session_factory=factory)==0
    assert take(factory,bad)==recovered


@pytest.mark.parametrize('bad_link', ['', 17, ['not-an-id']])
def test_invalid_storage_link_preserves_reservation_and_records_uncertainty(factory,image_configuration,monkeypatch,bad_link):
    now=utcnow()
    ids=seed(factory,image_configuration,now,suffix='invalid_link',operation_status='authorized')
    with factory.begin() as session:
        op=session.get(DesignOperation,ids[1]); op.payload={**op.payload,'storage_reservation_id':bad_link}
    monkeypatch.setattr(recovery,'utcnow',lambda:now)
    assert recovery.reconcile_visual_liabilities(session_factory=factory)==1
    state,operation,ledger,reserved,storage=take(factory,ids)
    assert operation['status']=='unknown' and operation['storage_release_unconfirmed'] is True
    assert ledger=='unknown' and reserved=='0.40' and storage['status']=='reserved'
    assert recovery.reconcile_visual_liabilities(session_factory=factory)==0
    assert take(factory,ids)==(state,operation,ledger,reserved,storage)
