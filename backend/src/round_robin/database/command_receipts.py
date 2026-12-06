"""Immutable assessment receipts reference their original saved event prefix."""

from copy import deepcopy
from datetime import timezone
import hashlib
import hmac
import json
from typing import Literal

from pydantic import AwareDatetime, Field
from sqlalchemy import select

from round_robin.reports.read_adapters import UnreadableReport, read_runtime_report
from round_robin.schemas.common import Contract, Hash, Id
from round_robin.schemas.discussion import AssessmentPage, AssessmentTargetView, ScopedAssessment, ScopedAssessmentCommand
from .models import Event, Meeting, ReportVersion, Run
from .record_integrity import command_body_hash, command_receipt_mac


_FORMAT = "assessment_page_reference_v1"


class ReceiptUnavailable(ValueError):
    """The action committed, but its original result cannot safely be disclosed."""


class _AssessmentReceipt(Contract):
    receipt_format: Literal["assessment_page_reference_v1"]
    run_id: Id
    run_version: int = Field(ge=1, strict=True)
    report_version: int = Field(ge=0, strict=True)
    report_id: Id | None
    report_sha256: Hash | None
    report_event_cutoff: int | None = Field(ge=1, strict=True)
    recorded_at: AwareDatetime
    event_cutoff: int = Field(ge=1, strict=True)
    assessment_count: int = Field(ge=1, le=300, strict=True)
    assessment_sha256: Hash
    current_ids: list[Id] = Field(max_length=105)
    targets: list[AssessmentTargetView] = Field(max_length=105)
    scope_notice: str = Field(max_length=1000)
    result_sha256: Hash
    mac: Hash


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False).encode("utf-8")


def receipt_digest(value) -> str:
    """A content digest may survive payload retention without retaining inputs."""
    return hashlib.sha256(_canonical(value)).hexdigest()


def _matches(value, expected):
    return isinstance(value, str) and value.isascii() and hmac.compare_digest(value, expected)


def _mac(session, command, receipt):
    return command_receipt_mac(session, {
        "owner_id": command.owner_id, "command_id": command.command_id,
        "command_type": command.command_type, "body_hash": command.body_hash,
        "resource_id": command.resource_id, "meeting_id": command.meeting_id,
        "status_code": command.status_code,
        "receipt": {key: value for key, value in receipt.items() if key != "mac"},
    })


def _prefix(session, run, cutoff):
    if type(cutoff) is not int or not 1 <= cutoff <= run.event_sequence:
        raise ReceiptUnavailable
    events = list(session.scalars(select(Event).where(Event.run_id == run.id,
        Event.sequence <= cutoff, Event.event_type == "evidence.attestation_recorded")
        .order_by(Event.sequence, Event.id).limit(301)))
    if not 1 <= len(events) <= 300:
        raise ReceiptUnavailable
    items, prefix, identities = [], [], set()
    previous_sequence = 0
    for event in events:
        if type(event.sequence) is not int or not previous_sequence < event.sequence <= cutoff:
            raise ReceiptUnavailable
        item = ScopedAssessment.model_validate(event.payload["assessment"]).model_dump(mode="json")
        if item["run_id"] != run.id or item["actor_id"] != run.owner_id or item["id"] in identities:
            raise ReceiptUnavailable
        identities.add(item["id"])
        previous_sequence = event.sequence
        items.append(item)
        prefix.append({"id": event.id, "sequence": event.sequence, "payload": event.payload})
    return items, receipt_digest(prefix)


def _instant(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _scoped_run(session, command, run_id):
    if command.command_type != "attest_inputs" or command.status_code != 201 or command.resource_id != run_id:
        raise ReceiptUnavailable
    run = session.get(Run, run_id)
    meeting = session.get(Meeting, command.meeting_id) if command.meeting_id else None
    if (run is None or meeting is None or meeting.deleted_at is not None
            or (run.owner_id, run.meeting_id) != (command.owner_id, command.meeting_id)
            or meeting.owner_id != command.owner_id):
        raise ReceiptUnavailable
    return run


def _legacy_page(session, command):
    """Prove a full receipt belongs to an acceptance in the original hash domain."""
    page = AssessmentPage.model_validate(command.result)
    if not page.items or page.run_version < 2:
        raise ReceiptUnavailable
    run = _scoped_run(session, command, command.resource_id)
    indexed = {item.id: item for item in page.items}
    if (len(indexed) != len(page.items)
            or any(item.actor_id != command.owner_id or item.run_id != run.id for item in page.items)
            or any(indexed.get(item.id) != item for item in page.current_items)):
        raise ReceiptUnavailable
    last = page.items[-1]
    saved = last.model_dump(mode="json")
    body = ScopedAssessmentCommand.model_validate({
        **{name: saved[name] for name in ScopedAssessmentCommand.model_fields
            if name not in {"command_id", "expected_run_version"}},
        "command_id": command.command_id, "expected_run_version": page.run_version - 1,
    }).model_dump(mode="json")
    digest = command_body_hash(session, "attest_inputs", {"run_id": run.id, **body})
    if not _matches(command.body_hash, digest):
        raise ReceiptUnavailable
    return run, page


def _resolve(session, command, raw):
    if not isinstance(raw, dict) or not _matches(raw.get("mac"), _mac(session, command, raw)):
        raise ReceiptUnavailable
    receipt = _AssessmentReceipt.model_validate(raw)
    run = _scoped_run(session, command, receipt.run_id)
    items, digest = _prefix(session, run, receipt.event_cutoff)
    if len(items) != receipt.assessment_count or not _matches(receipt.assessment_sha256, digest):
        raise ReceiptUnavailable
    if ScopedAssessment.model_validate(items[-1]).recorded_at != receipt.recorded_at:
        raise ReceiptUnavailable
    indexed = {item["id"]: item for item in items}
    if len(set(receipt.current_ids)) != len(receipt.current_ids) or not set(receipt.current_ids) <= indexed.keys():
        raise ReceiptUnavailable
    selected = [indexed[identity] for identity in receipt.current_ids]
    if receipt.report_version:
        report = session.get(ReportVersion, receipt.report_id) if receipt.report_id else None
        if (report is None or report.run_id != run.id or report.version != receipt.report_version
                or report.event_cutoff != receipt.report_event_cutoff or report.event_cutoff != receipt.event_cutoff
                or not _matches(receipt_digest(report.content), receipt.report_sha256)
                or _instant(report.created_at) != receipt.recorded_at):
            raise ReceiptUnavailable
        # Read the exact authenticated publication, never the latest report or
        # a fresh current-assessment calculation using today's expiry rules.
        saved = read_runtime_report(session, report)
        current = saved["evidence_assessments"]
        if current != selected:
            raise ReceiptUnavailable
    else:
        if any(value is not None for value in (receipt.report_id, receipt.report_sha256, receipt.report_event_cutoff)):
            raise ReceiptUnavailable
        current = selected
    page = AssessmentPage.model_validate({
        "items": items, "current_items": current,
        "targets": [target.model_dump(mode="json") for target in receipt.targets],
        "run_version": receipt.run_version, "report_version": receipt.report_version,
        "scope_notice": receipt.scope_notice,
    }).model_dump(mode="json")
    if not _matches(receipt.result_sha256, receipt_digest(page)):
        raise ReceiptUnavailable
    return page


def assessment_receipt(session, command, result, *, run, recorded_at, report=None, event_cutoff=None):
    """Seal a bounded reference only after it reproduces the original HTTP body."""
    try:
        page = AssessmentPage.model_validate(result).model_dump(mode="json")
        cutoff = run.event_sequence if event_cutoff is None else event_cutoff
        items, digest = _prefix(session, run, cutoff)
        if items != page["items"]:
            raise ReceiptUnavailable
        receipt = _AssessmentReceipt.model_validate({
            "receipt_format": _FORMAT, "run_id": run.id, "run_version": page["run_version"],
            "report_version": page["report_version"], "report_id": report.id if report else None,
            "report_sha256": receipt_digest(report.content) if report else None,
            "report_event_cutoff": report.event_cutoff if report else None,
            "recorded_at": recorded_at, "event_cutoff": cutoff,
            "assessment_count": len(items), "assessment_sha256": digest,
            "current_ids": [item["id"] for item in page["current_items"]],
            "targets": page["targets"], "scope_notice": page["scope_notice"],
            "result_sha256": receipt_digest(page), "mac": "0" * 64,
        }).model_dump(mode="json")
        receipt["mac"] = _mac(session, command, receipt)
        if _resolve(session, command, receipt) != page:
            raise ReceiptUnavailable
        return receipt
    except (UnreadableReport, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise ReceiptUnavailable("The original assessment result cannot be safely referenced") from None


def resolve_assessment_receipt(session, command):
    """Resolve new references and preserve existing full receipt dictionaries."""
    try:
        result = command.result
        if isinstance(result, dict) and "receipt_format" not in result:
            _legacy_page(session, command)
            return deepcopy(result)
        return _resolve(session, command, result)
    except (UnreadableReport, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise ReceiptUnavailable("The original assessment result is unavailable") from None


def compact_legacy_assessment_receipt(session, command) -> bool:
    """Losslessly seal the retained legacy snapshot observed at compaction.

    Its request hash and existing report seal must verify. Earlier unsigned
    response history acquires integrity from this observation, not retroactively.
    Unsupported records retain their original full receipt unchanged.
    """
    result = command.result
    if (command.command_type != "attest_inputs" or command.gone
            or not isinstance(result, dict) or "receipt_format" in result
            or result.get("receipt_expired") is True):
        return False
    try:
        run, page = _legacy_page(session, command)
        payload = page.model_dump(mode="json")
        if receipt_digest(payload) != receipt_digest(result) or page.report_version is None:
            return False
        report = None
        if page.report_version:
            report = session.scalar(select(ReportVersion).where(
                ReportVersion.run_id == run.id, ReportVersion.version == page.report_version))
            if report is None:
                return False
            cutoff = report.event_cutoff
        else:
            # At most 300 attestation events exist in a supported run. Locate
            # this receipt's final event without consulting mutable run inputs.
            events = list(session.scalars(select(Event).where(Event.run_id == run.id,
                Event.event_type == "evidence.attestation_recorded")
                .order_by(Event.sequence, Event.id).limit(301)))
            if len(events) > 300:
                return False
            matching = [event for event in events if isinstance(event.payload, dict)
                and isinstance(event.payload.get("assessment"), dict)
                and event.payload["assessment"].get("id") == page.items[-1].id]
            if len(matching) != 1:
                return False
            cutoff = matching[0].sequence
        receipt = assessment_receipt(session, command, result, run=run,
            recorded_at=page.items[-1].recorded_at, report=report, event_cutoff=cutoff)
    except (UnreadableReport, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return False
    command.result = receipt
    return True
