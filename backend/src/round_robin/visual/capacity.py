"""Bound image executor occupancy separately from unresolved paid exposure."""

from datetime import datetime, timedelta

from round_robin.database.models import BudgetOperation, Meeting
from round_robin.orchestration.admission import EXTERNAL_EXECUTOR_LEASE_SECONDS
from round_robin.orchestration.budget import aware
from .iterations import VisualLimit


IMAGE_LEASE_SECONDS = EXTERNAL_EXECUTOR_LEASE_SECONDS
_PROVIDERS = {"openai", "anthropic", "google"}
_PAID_KINDS = {"generation", "edit", "vision"}
_LEDGER_KINDS = {f"visual_{kind}" for kind in _PAID_KINDS}
_INACTIVE_STATUSES = {"queued", "blocked", "completed", "failed", "fenced", "reserved", "released", "settled",
                      "refused", "cancelled", "expired", "skipped"}


def _timestamp(value):
    try:
        if not isinstance(value, str):
            raise ValueError
        return aware(datetime.fromisoformat(value))
    except (AttributeError, TypeError, ValueError, OverflowError):
        raise VisualLimit("Saved visual capacity timing is unavailable") from None


def _check_scope(session, operation, design):
    meeting = session.get(Meeting, design.meeting_id) if design is not None else None
    if (design is None or operation.session_id != design.id or not design.owner_id
            or meeting is None or meeting.owner_id != design.owner_id or operation.provider not in _PROVIDERS):
        raise VisualLimit("Saved visual capacity scope is unavailable")


def _authorization_expiry(session, operation, design):
    """Use the original paid authorization, never a queue timestamp or now."""
    _check_scope(session, operation, design)
    ledger = session.get(BudgetOperation, operation.id)
    payload = operation.payload
    metadata = ledger.metadata_json if ledger is not None else None
    if ledger is None or not isinstance(metadata, dict):
        raise VisualLimit("Saved visual capacity authorization is unavailable")
    actual = (ledger.run_id, ledger.owner_id, metadata.get("provider"), metadata.get("session_id"),
              metadata.get("fence"), metadata.get("epoch"))
    expected = (design.id, design.owner_id, operation.provider, design.id, payload.get("fence"), payload.get("epoch"))
    if actual != expected or ledger.kind not in _LEDGER_KINDS:
        raise VisualLimit("Saved visual capacity authorization is unavailable")
    if (type(metadata.get("fence")) is not int or metadata["fence"] < 0
            or type(metadata.get("epoch")) is not int or metadata["epoch"] < 1
            or type(payload.get("fence")) is not int or type(payload.get("epoch")) is not int):
        raise VisualLimit("Saved visual capacity authorization is unavailable")
    kind = payload.get("kind")
    if kind is not None and ledger.kind != f"visual_{kind}":
        raise VisualLimit("Saved visual capacity authorization differs from its operation")
    try:
        return aware(ledger.authorized_at) + timedelta(seconds=IMAGE_LEASE_SECONDS)
    except (AttributeError, TypeError, ValueError, OverflowError):
        raise VisualLimit("Saved visual capacity authorization timing is unavailable") from None


def tombstone_capacity_expiry(session, operation, design):
    """Recover old purges from their immutable, independently scoped ledger row.

    A hard-limited image task cannot occupy an executor beyond this allowance.
    Expiry says nothing about whether the upstream request was billed.
    """
    expiry = _authorization_expiry(session, operation, design)
    saved = operation.payload.get("capacity_expires_at")
    if saved is not None and _timestamp(saved) != expiry:
        raise VisualLimit("Saved visual capacity bound differs from its authorization")
    return expiry


def image_capacity_expiry(session, operation, design):
    """Return only image executor occupancy; malformed image state stays closed."""
    data = operation.payload
    if design is None or not isinstance(data, dict):
        raise VisualLimit("Saved visual operation metadata is unavailable")
    status, kind = data.get("status"), data.get("kind")
    if not isinstance(kind, str):
        if design.status != "deleted" or kind is not None:
            raise VisualLimit("Saved visual operation kind is unavailable")
        if isinstance(status, str) and status in {"authorized", "unknown"}:
            return tombstone_capacity_expiry(session, operation, design)
        if isinstance(status, str) and status in _INACTIVE_STATUSES:
            return None
        raise VisualLimit("Saved visual operation status is unavailable")
    dispatch = data.get("dispatch_status")
    if dispatch is not None and not isinstance(dispatch, str):
        raise VisualLimit("Saved visual operation dispatch status is unavailable")
    if status is None and kind == "review_supplement":
        return None
    if not isinstance(status, str):
        raise VisualLimit("Saved visual operation status is unavailable")
    if status in _INACTIVE_STATUSES:
        return None
    if status not in {"authorized", "unknown"}:
        raise VisualLimit("Saved visual operation status is unavailable")
    if kind not in _PAID_KINDS:
        raise VisualLimit("Saved visual operation kind is unavailable")
    if status == "unknown":
        return None
    _check_scope(session, operation, design)
    if (data.get("owner_id", design.owner_id), data.get("session_id", design.id)) != (design.owner_id, design.id):
        raise VisualLimit("Saved visual operation belongs to another owner/session")
    lease = data.get("lease_expires_at")
    ledger = session.get(BudgetOperation, operation.id)
    if ledger is None and lease is not None:
        # Readable older records already carried a finite executor lease.
        return _timestamp(lease)
    maximum = _authorization_expiry(session, operation, design)
    return min(_timestamp(lease), maximum) if lease is not None else maximum
