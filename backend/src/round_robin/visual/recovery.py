"""Recover existing visual liabilities without importing its optional worker.

This path never publishes image work or checks this process's image funding
configuration. It retains authorized/unknown exposure while the visual feature
is quarantined and applies only saved lease/deadline/terminal cleanup rules.
"""
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from round_robin.database.models import BudgetOperation, Meeting, utcnow
from round_robin.database.services import lock_policies
from round_robin.database.session import SessionLocal
from round_robin.database.visual_models import (
    DesignOperation,
    DesignSession,
    DesignVersion,
)
from round_robin.orchestration.budget import (
    BudgetDenied,
    _exact_money,
    amount,
    aware,
    reconcile_operation,
)
from round_robin.schemas.common import money
from round_robin.visual.finish import valid_visual_finish_pool
from round_robin.visual.iterations import VisualLimit, VisualState


def _readable_operation_payload(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("kind"), str):
        return False
    status = payload.get("status")
    if not isinstance(status, str) and not (payload["kind"] == "review_supplement" and status is None):
        return False
    dispatch = payload.get("dispatch_status")
    return dispatch is None or isinstance(dispatch, str)

def _locked_design(session, operation_id):
    snapshot = session.get(DesignOperation, operation_id)
    if snapshot is None:
        return None, None, None
    scope = session.get(DesignSession, snapshot.session_id)
    if scope is None:
        return None, None, None
    deployment, _ = lock_policies(session, scope.owner_id)
    meeting = session.scalar(select(Meeting).where(Meeting.id == scope.meeting_id).with_for_update().execution_options(populate_existing=True))
    design = session.scalar(select(DesignSession).where(DesignSession.id == scope.id).with_for_update().execution_options(populate_existing=True))
    operation = session.scalar(select(DesignOperation).where(DesignOperation.id == operation_id).with_for_update().execution_options(populate_existing=True))
    return design, operation, (meeting, deployment)

@_exact_money
def _checked_finish_pool(session, design):
    pool = session.scalar(select(BudgetOperation).where(BudgetOperation.id == f"visualfinish_{design.id}").with_for_update().execution_options(populate_existing=True))
    if pool is not None and (not valid_visual_finish_pool(pool, design) or (design.status == "active" and pool.status != "held")):
        raise VisualLimit("Saved visual finish pool is unavailable")
    if pool is not None and design.status == "active":
        if not isinstance(design.configuration, dict):
            raise VisualLimit("Saved visual finish pool is unavailable")
        roles = pool.metadata_json.get("roles_remaining", [])
        critics = design.configuration.get("critic_providers")
        prices = design.configuration.get("vision_prices")
        if (not isinstance(critics, list) or len(critics) != 2
                or any(not isinstance(critic, str) for critic in critics)
                or len(set(critics)) != len(critics) or not isinstance(prices, dict)
                or any(role not in critics or role not in prices for role in roles)):
            raise VisualLimit("Saved visual finish pool is unavailable")
        try:
            role_prices = [amount(money(prices[role])) for role in roles]
        except (ValueError, BudgetDenied):
            raise VisualLimit("Saved visual finish pool is unavailable") from None
        if any(price <= 0 for price in role_prices):
            raise VisualLimit("Saved visual finish pool is unavailable")
        reserved = amount(pool.reserved_usd)
        expected = sum(role_prices, Decimal(0))
        if reserved < expected:
            raise VisualLimit("Saved visual finish pool is underfunded")
        if reserved > expected:
            raise VisualLimit("Saved visual finish pool is unavailable")
    return pool

def _release_unused_pool(session, design):
    if design.status == "active":
        return
    try:
        pool = _checked_finish_pool(session, design)
    except VisualLimit:
        return
    if pool and pool.status == "held":
        pool.reserved_usd, pool.status = "0", "released"

def _release_linked_storage(session, design, operation):
    storage_id = operation.payload.get("storage_reservation_id")
    if storage_id is None:
        return
    if not isinstance(storage_id, str) or not storage_id:
        operation.payload = {**operation.payload, "storage_release_unconfirmed": True}
        return
    storage = session.scalar(select(DesignOperation).where(DesignOperation.id == storage_id).with_for_update().execution_options(populate_existing=True))
    if (storage and storage.session_id == design.id and isinstance(storage.payload, dict)
            and storage.payload.get("kind") == "asset_reservation"
            and storage.payload.get("external_operation_id") == operation.id
            and storage.payload.get("status") == "reserved"):
        storage.payload = {**storage.payload, "status": "released"}
    else:
        operation.payload = {**operation.payload, "storage_release_unconfirmed": True}


def _close_expired_design(session, design):
    """Apply saved deadlines without judging funding from the core environment."""
    if design.status != "active":
        _release_unused_pool(session, design)
        return False
    state = VisualState(**design.state)
    operations = list(session.scalars(select(DesignOperation).where(DesignOperation.session_id == design.id)))
    if any(not _readable_operation_payload(item.payload) for item in operations):
        raise VisualLimit("Saved visual operation metadata is unavailable")
    if any(item.payload.get("kind") == "review_supplement" for item in operations):
        from round_robin.visual.service import saved_version_reviews
        version_id = session.scalar(select(DesignVersion.id).where(DesignVersion.session_id == design.id).limit(1))
        if version_id is None:
            raise VisualLimit("Saved review scope is unavailable")
        saved_version_reviews(session, version_id)
    queued = [item for item in operations if item.payload.get("status") == "queued" and item.payload.get("kind") in {"vision", "generation", "edit"}]
    status = reason = None
    now = utcnow()
    if state.paid_admitted and now.timestamp() - state.admitted_at >= 1800:
        status, reason = "expired", "visual_active_deadline_exceeded"
    elif not state.paid_admitted and queued:
        for item in queued:
            expiry = item.payload.get("initial_admission_expires_at") or (design.preflight or {}).get("initial_admission_expires_at")
            if not expiry or aware(datetime.fromisoformat(expiry)) <= now:
                status, reason = "expired", "visual_admission_expired"
                break
    if status is None:
        return False
    state.status, state.fence = status, state.fence + 1
    design.status, design.execution_fence, design.state = status, state.fence, asdict(state)
    design.revision += 1
    design.preflight = None
    for item in queued:
        item.payload = {**item.payload, "status": "blocked", "dispatch_status": "done", "error_code": reason}
    _release_unused_pool(session, design)
    return True



def reconcile_visual_liabilities(*, session_factory=SessionLocal):
    changed = 0
    with session_factory() as session:
        ids = [operation.id for operation in session.scalars(select(DesignOperation)) if _readable_operation_payload(operation.payload) and operation.payload.get("status") == "authorized"]
    for identity in ids:
        try:
            with session_factory() as session, session.begin():
                design, operation, _scope = _locked_design(session, identity)
                if not design or not _readable_operation_payload(operation.payload) or operation.payload.get("status") != "authorized":
                    continue
                expiry = operation.payload.get("lease_expires_at")
                if expiry and aware(datetime.fromisoformat(expiry)) > utcnow():
                    continue
                ledger = session.scalar(select(BudgetOperation).where(BudgetOperation.id == identity).with_for_update().execution_options(populate_existing=True))
                kind = operation.payload.get("kind")
                if (kind not in {"generation", "edit", "vision"} or ledger is None
                        or ledger.owner_id != design.owner_id or ledger.run_id != design.id
                        or ledger.kind != f"visual_{kind}"):
                    raise VisualLimit("Saved visual operation ledger is unavailable")
                reconcile_operation(session, identity, None, "unknown")
                state = VisualState(**design.state)
                state.settle(identity, None)
                design.state = asdict(state)
                operation.payload = {**operation.payload, "status": "unknown", "dispatch_status": "done", "lease_owner": None, "lease_expires_at": None, "error_code": "image_worker_lost_after_authorization"}
                _release_linked_storage(session, design, operation)
            changed += 1
        except (SQLAlchemyError, BudgetDenied, VisualLimit, ValueError, TypeError, KeyError, AttributeError, OverflowError):
            # Roll back the entire ambiguous operation; never invent a settlement.
            # Reconciliation of unrelated sessions can proceed independently.
            continue
    with session_factory() as session:
        scopes = [(design.id, design.owner_id, design.meeting_id) for design in session.scalars(select(DesignSession))]
    for design_id, owner_id, meeting_id in scopes:
        try:
            with session_factory() as session, session.begin():
                lock_policies(session, owner_id)
                session.scalar(select(Meeting).where(Meeting.id == meeting_id).with_for_update())
                design = session.scalar(select(DesignSession).where(DesignSession.id == design_id).with_for_update().execution_options(populate_existing=True))
                if not design:
                    continue
                closed = _close_expired_design(session, design)
            changed += int(closed)
        except (SQLAlchemyError, BudgetDenied, VisualLimit, ValueError, TypeError, KeyError, AttributeError, OverflowError):
            # Leave damaged state and reservations unchanged on transaction failure.
            continue
    return changed
