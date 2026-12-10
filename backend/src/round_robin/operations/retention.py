"""Bounded payload retention without removing execution or accounting identities."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, or_, select

from round_robin.database.command_receipts import compact_legacy_assessment_receipt, receipt_digest
from round_robin.database.models import Attempt, BudgetOperation, Command, ExportRecord, Outbox, PolicyBucket, Run, Step, Upload
from round_robin.database.visual_models import DesignOperation, DesignSession
from round_robin.orchestration.budget import BudgetDenied, ledger_amount
from round_robin.security.hosted import ABSOLUTE_SECONDS, IDLE_SECONDS, digest


RETENTION_BATCH = 100
_TERMINAL_RUNS = {"completed", "completed_with_limitations", "failed", "cancelled"}


def _instant(value):
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(parsed, datetime):
        raise ValueError("Invalid retention timestamp")
    return (parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed).astimezone(timezone.utc)


def receipt_expired(result):
    return isinstance(result, dict) and result.get("receipt_expired") is True


def update_command_result(session, owner_id, command_id, result):
    """A late finalizer must observe a committed retention/deletion tombstone."""
    command = session.scalar(select(Command).where(Command.owner_id == owner_id,
        Command.command_id == str(command_id)).with_for_update().execution_options(populate_existing=True))
    if command is not None and not command.gone and not receipt_expired(command.result):
        command.result = result


def _unfinished_resource(session, command):
    if not command.resource_id:
        return False
    upload = session.get(Upload, command.resource_id)
    if upload is not None and upload.status == "temporary":
        return True
    export = session.get(ExportRecord, command.resource_id)
    if export is not None and export.status == "pending":
        return True
    design = session.get(DesignSession, command.resource_id)
    return design is not None and (design.status == "active" or session.scalar(
        select(DesignOperation.id).where(DesignOperation.session_id == design.id,
            DesignOperation.provider == "local", DesignOperation.payload["status"].as_string() == "reserved")
        .limit(1)) is not None)


def _command_page(session, cutoff, cursor):
    query = select(Command).where(or_(Command.created_at < cutoff, Command.command_type == "attest_inputs"),
        Command.gone.is_(False))
    ordered = query.order_by(Command.owner_id, Command.command_id)
    if isinstance(cursor, list) and len(cursor) == 2 and all(isinstance(value, str) for value in cursor):
        query = query.where(or_(Command.owner_id > cursor[0], and_(
            Command.owner_id == cursor[0], Command.command_id > cursor[1])))
    found = False
    rows = session.scalars(query.order_by(Command.owner_id, Command.command_id)
        .limit(RETENTION_BATCH).with_for_update(skip_locked=True).execution_options(yield_per=1))
    try:
        for row in rows:
            found = True
            yield row
    finally:
        rows.close()
    if not found and cursor:
        rows = session.scalars(ordered.limit(RETENTION_BATCH).with_for_update(skip_locked=True)
            .execution_options(yield_per=1))
        try:
            yield from rows
        finally:
            rows.close()


def _compact_commands(session, now, cursors):
    cutoff = now - timedelta(days=30)
    compacted, converted, last = 0, 0, None
    for command in _command_page(session, cutoff, cursors.get("commands")):
        last = [command.owner_id, command.command_id]
        if command.result == {} or receipt_expired(command.result) or _unfinished_resource(session, command):
            continue
        if _instant(command.created_at) >= cutoff:
            if compact_legacy_assessment_receipt(session, command):
                session.flush()
                converted += 1
            continue
        try:
            digest = receipt_digest(command.result)
        except (ValueError, TypeError, RecursionError):
            continue
        # Preserve the owner/UUID/body binding and every committed outcome field.
        command.result = {"receipt_expired": True, "result_sha256": digest}
        # Release the original potentially large JSON value before fetching the
        # next legacy receipt. The containing transaction still owns rollback.
        session.flush()
        compacted += 1
    cursors["commands"] = last
    return compacted, converted


def _single_page(session, query, key, cursor):
    selected = query.where(key > cursor) if isinstance(cursor, str) else query
    rows = list(session.execute(selected.order_by(key).limit(RETENTION_BATCH)
        .with_for_update(skip_locked=True)))
    if not rows and cursor:
        rows = list(session.execute(query.order_by(key).limit(RETENTION_BATCH)
            .with_for_update(skip_locked=True)))
    return rows


def _compact_attempt_requests(session, now, cursors):
    query = (select(Attempt, Run, Step, BudgetOperation)
        .join(Run, Run.id == Attempt.run_id)
        .join(Step, and_(Step.id == Attempt.step_id, Step.run_id == Run.id))
        .join(BudgetOperation, and_(BudgetOperation.id == Attempt.id,
            BudgetOperation.run_id == Run.id, BudgetOperation.owner_id == Run.owner_id))
        .where(Run.status.in_(_TERMINAL_RUNS), Attempt.completed_at < now - timedelta(days=30),
            Attempt.status.in_({"succeeded", "failed"}), Attempt.usage_certainty.in_({"reported", "proven_not_sent"}),
            Step.status.in_({"succeeded", "failed", "skipped"}),
            BudgetOperation.kind == "model", BudgetOperation.status == "settled"))
    rows = _single_page(session, query, Attempt.id, cursors.get("attempts"))
    compacted = 0
    for attempt, run, step, operation in rows:
        request, metadata = attempt.request_json, operation.metadata_json
        if (not isinstance(request, dict) or request.get("request_payload_expired") is True
                or request.get("stage") != step.stage or request.get("role") != step.role_slot_id
                or not isinstance(request.get("allowed_reference_ids"), list)
                or any(not isinstance(value, str) for value in request["allowed_reference_ids"])
                or not isinstance(metadata, dict) or metadata.get("model_call") is not True
                or metadata.get("step_id") != attempt.step_id
                or type(metadata.get("epoch")) is not int or metadata["epoch"] != attempt.authorization_epoch
                or attempt.settled_usd is None or operation.settled_usd is None):
            continue
        try:
            settled = ledger_amount(attempt.settled_usd)
            if (ledger_amount(operation.reserved_usd) != ledger_amount(attempt.reserved_usd)
                    or ledger_amount(operation.settled_usd) != settled
                    or attempt.usage_certainty == "proven_not_sent" and settled != 0):
                continue
            digest = receipt_digest(request)
        except (BudgetDenied, ValueError, TypeError, RecursionError):
            continue
        # These three fields remain required by saved contribution/discussion
        # validators. Successful responses and all money/provenance stay intact.
        attempt.request_json = {"request_payload_expired": True, "request_sha256": digest,
            "stage": request["stage"], "role": request["role"],
            "allowed_reference_ids": request["allowed_reference_ids"]}
        compacted += 1
    cursors["attempts"] = rows[-1][0].id if rows else None
    return compacted


def _purge_outbox(session, now):
    age = func.coalesce(Outbox.published_at, Outbox.due_at)
    rows = list(session.scalars(select(Outbox).where(Outbox.status.in_({"done", "cancelled"}),
        age < now - timedelta(days=7)).order_by(age, Outbox.id)
        .limit(RETENTION_BATCH).with_for_update(skip_locked=True)))
    for row in rows:
        session.delete(row)
    return len(rows)


def _valid_security_row(row, now):
    data = row.metadata_json
    try:
        if not isinstance(data, dict):
            return False
        expiry = _instant(data["expires_at"])
        if row.key.startswith("login:"):
            return (data.get("kind") == "login" and not data.get("revoked")
                and isinstance(data.get("state"), dict) and now < expiry)
        if (data.get("kind") != "session" or data.get("revoked") is not False
                or not isinstance(data.get("csrf_token"), str) or not data["csrf_token"]
                or not isinstance(data.get("issuer"), str) or not isinstance(data.get("subject"), str)
                or data.get("owner_id") != "owner_" + digest(data["issuer"] + "\0" + data["subject"])[:48]):
            return False
        created, seen = _instant(data["created_at"]), _instant(data["last_seen_at"])
        return (created <= seen and now < min(expiry, created + timedelta(seconds=ABSOLUTE_SECONDS))
            and (now - seen).total_seconds() < IDLE_SECONDS)
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return False


def _purge_security_rows(session, now, cursors):
    query = select(PolicyBucket).where(or_(PolicyBucket.key.startswith("session:"),
        PolicyBucket.key.startswith("login:")))
    rows = _single_page(session, query, PolicyBucket.id, cursors.get("security"))
    sessions, logins = 0, 0
    for (row,) in rows:
        if not _valid_security_row(row, now):
            session.delete(row)
            if row.key.startswith("session:"):
                sessions += 1
            else:
                logins += 1
    cursors["security"] = rows[-1][0].id if rows else None
    return sessions, logins, len(rows)


def retain_payloads(session, deployment, *, now):
    """Run under the deployment policy lock, in the caller's transaction."""
    now = _instant(now)
    metadata = deployment.metadata_json
    saved = metadata.get("retention_cursors")
    cursors = dict(saved) if isinstance(saved, dict) else {}
    commands, assessments = _compact_commands(session, now, cursors)
    requests = _compact_attempt_requests(session, now, cursors)
    outbox = _purge_outbox(session, now)
    sessions, logins, scanned = _purge_security_rows(session, now, cursors)
    deployment.metadata_json = {**metadata, "retention_cursors": cursors}
    return {"compacted_commands": commands, "compacted_assessment_receipts": assessments,
        "compacted_attempt_requests": requests,
        "purged_outbox": outbox, "expired_sessions": sessions,
        "expired_login_states": logins, "scanned_security_rows": scanned}
