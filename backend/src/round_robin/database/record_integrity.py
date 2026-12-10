"""Authenticate saved report and contribution JSON in its original run scope."""

import hashlib
import hmac
import json

from sqlalchemy import event as orm_event, or_, select
from sqlalchemy.orm import object_session

from round_robin.configuration import settings
from .models import Attempt, Event, ReportVersion, Run, Step
from .services import append_event


_INVALID = "Saved record integrity could not be verified"
_PUBLICATION_TYPES = {"report.published", "report.reassessed"}


def integrity_session_info(command_hash_key: str) -> dict:
    command_key = command_hash_key.encode()
    key = hmac.digest(command_key, b"round-robin/saved-record-key/v1", "sha256")

    def sign(value: bytes) -> str:
        return hmac.new(key, value, hashlib.sha256).hexdigest()

    def hash_command(value: bytes, *, assessment_reference=False) -> str:
        domain = b"round-robin/assessment-command-reference/v1\0" if assessment_reference else b""
        return hmac.new(command_key, domain + value, hashlib.sha256).hexdigest()

    # Callables keep the keys out of session factory representations.
    return {"record_integrity_signer": sign, "command_body_hasher": hash_command}


_DEFAULT_SESSION_INFO = integrity_session_info(settings.command_hash_key)
_DEFAULT_SIGNER = _DEFAULT_SESSION_INFO["record_integrity_signer"]


def _canonical(value) -> bytes:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise ValueError(_INVALID) from None


def _sha256(value) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _signer(session):
    return session.info.get("record_integrity_signer", _DEFAULT_SIGNER)


def command_receipt_mac(session, value) -> str:
    """Authenticate reference receipts in a domain separate from saved records."""
    return _signer(session)(b"round-robin/command-receipt/v1\0" + _canonical(value))


def command_body_hash(session, kind, body, *, assessment_reference=False) -> str:
    """Retain the original request hash and version new assessment acceptance."""
    encoded = json.dumps({"kind": kind, "body": body}, sort_keys=True,
        separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    hash_command = session.info.get("command_body_hasher", _DEFAULT_SESSION_INFO["command_body_hasher"])
    return hash_command(encoded, assessment_reference=assessment_reference)


def _mac(session, run, identity, event, digest) -> str:
    return _signer(session)(_canonical({"version": 1, "owner_id": run.owner_id, "meeting_id": run.meeting_id,
        "run_id": run.id, "record": identity, "sha256": digest, "event_id": event.id,
        "event_sequence": event.sequence, "event_type": event.event_type, "event_payload": event.payload}))


def _matches(value, expected) -> bool:
    return isinstance(value, str) and value.isascii() and hmac.compare_digest(value, expected)


def integrity_start_mac(sign, owner_id, meeting_id, run_id, start, legacy_report_version) -> str:
    return sign(_canonical({"version": 1, "kind": "run-cutover", "owner_id": owner_id,
        "meeting_id": meeting_id, "run_id": run_id, "sequence": start,
        "legacy_report_version": legacy_report_version}))


def set_integrity_start(session, run, start: int | None, *, legacy_report_version: int | None = None):
    """Establish the run's cutoff using the trusted writer's key."""
    if start is not None and legacy_report_version is None:
        legacy_report_version = run.report_version or 0
    run.integrity_start_sequence = start
    run.integrity_legacy_report_version = legacy_report_version
    run.integrity_start_mac = integrity_start_mac(
        _signer(session), run.owner_id, run.meeting_id, run.id, start, legacy_report_version,
    )


@orm_event.listens_for(Run, "before_insert")
def _initialize_direct_run(_mapper, _connection, run):
    # A deliberately constructed historical run starts without a required seal
    # sequence and adopts one when first written by a real publication path.
    if run.integrity_start_sequence is None and run.integrity_start_mac is None:
        set_integrity_start(object_session(run), run, None)


def _start(session, run) -> int | None:
    start = run.integrity_start_sequence
    sequence = run.event_sequence
    legacy_report_version = run.integrity_legacy_report_version
    if (type(sequence) is not int or sequence < 0
            or start is not None and (type(start) is not int or not 1 <= start <= sequence + 1)
            or (start is None) != (legacy_report_version is None)
            or legacy_report_version is not None and (type(legacy_report_version) is not int or legacy_report_version < 0)):
        raise ValueError(_INVALID)
    expected = integrity_start_mac(_signer(session), run.owner_id, run.meeting_id, run.id, start, legacy_report_version)
    if not _matches(run.integrity_start_mac, expected):
        raise ValueError(_INVALID)
    return start


def _report_identity(row) -> tuple:
    return (row.id, row.version, row.event_cutoff)


def _step_identity(step) -> tuple:
    return (step.id, step.status, step.stage, step.role_slot_id, step.provider, step.round, step.stage_iteration)


def legacy_record_cutover_mac(sign, owner_id, meeting_id, run_id, kind, identity, payload) -> str:
    """Bind the payload observed at upgrade to its historical identity and run."""
    if not isinstance(payload, dict):
        raise ValueError(_INVALID)
    return sign(_canonical({"version": 1, "kind": f"legacy-{kind}-identity", "owner_id": owner_id,
        "meeting_id": meeting_id, "run_id": run_id, "record": identity, "sha256": _sha256(payload)}))


def legacy_record_mac(session, run, record: ReportVersion | Step) -> str:
    if record.run_id != run.id:
        raise ValueError(_INVALID)
    if isinstance(record, ReportVersion):
        kind, identity, payload = "report", _report_identity(record), record.content
    else:
        kind, identity, payload = "step", _step_identity(record), record.result_json
    return legacy_record_cutover_mac(_signer(session), run.owner_id, run.meeting_id, run.id, kind, identity, payload)


def validate_event_sequence(sequence, cutoff):
    if type(sequence) is not int or type(cutoff) is not int or not 1 <= sequence <= cutoff:
        raise ValueError(_INVALID)


def _append_sealed_event(session, run, event_type, payload, *, legacy_report_version=None):
    start = _start(session, run)
    event = append_event(session, run, event_type, payload)
    if start is None:
        set_integrity_start(session, run, event.sequence, legacy_report_version=legacy_report_version)
    return event


def seal_report(session, run, content, *, published_at, event_type, payload):
    """Persist the report and its matching publication inside the caller's transaction."""
    report_id, version, cutoff = content["id"], content["version"], content["event_cutoff"]
    if (event_type not in _PUBLICATION_TYPES or content["run_id"] != run.id
            or version != run.report_version + 1 or cutoff != run.event_sequence + 1):
        raise ValueError(_INVALID)
    digest = _sha256(content)
    row = ReportVersion(id=report_id, run_id=run.id, version=version, event_cutoff=cutoff,
        content=content, content_sha256=digest, created_at=published_at)
    session.add(row)
    run.report_version = version
    event = _append_sealed_event(session, run, event_type, {
        **payload, "report_id": report_id, "version": version, "content_sha256": digest,
    }, legacy_report_version=version - 1)
    row.content_mac = _mac(session, run, _report_identity(row), event, digest)
    return row


def verify_report_integrity(session, row, run) -> bool:
    """Return whether a scoped report has a valid seal, allowing pre-cutover rows."""
    if (row.run_id != run.id or type(row.version) is not int or row.version < 1
            or type(row.event_cutoff) is not int or row.event_cutoff < 0):
        raise ValueError(_INVALID)
    start = _start(session, run)
    event = session.scalar(select(Event).where(Event.run_id == run.id,
        Event.sequence == row.event_cutoff, Event.event_type.in_(_PUBLICATION_TYPES)))
    if event is not None:
        validate_event_sequence(event.sequence, row.event_cutoff)
    payload = event.payload if event and isinstance(event.payload, dict) else {}
    if row.content_sha256 is None and "content_sha256" not in payload:
        before_cutover = start is None or row.event_cutoff < start and row.version <= run.integrity_legacy_report_version
        if (before_cutover and row.event_cutoff <= run.event_sequence
                and _matches(row.content_mac, legacy_record_mac(session, run, row))):
            return False
        raise ValueError(_INVALID)
    if (not event or payload.get("report_id") != row.id
            or type(payload.get("version")) is not int or payload["version"] != row.version):
        raise ValueError(_INVALID)
    digest = _sha256(row.content)
    if (not _matches(row.content_sha256, digest) or not _matches(payload.get("content_sha256"), digest)
            or not _matches(row.content_mac, _mac(session, run, _report_identity(row), event, digest))):
        raise ValueError(_INVALID)
    return True


def seal_step(session, run, step, payload):
    """Append the contribution receipt for the Step already being settled."""
    if step.run_id != run.id or step.status != "succeeded":
        raise ValueError(_INVALID)
    digest = _sha256(step.result_json)
    event = _append_sealed_event(session, run, "content.committed", {
        **payload, "step_id": step.id, "result_sha256": digest,
    })
    step.result_sha256 = digest
    step.result_mac = _mac(session, run, _step_identity(step), event, digest)


def _commit_events(session, run) -> dict[str, Event]:
    events = {}
    for event in session.scalars(select(Event).where(Event.run_id == run.id,
            Event.event_type == "content.committed")):
        validate_event_sequence(event.sequence, run.event_sequence)
        if not isinstance(event.payload, dict):
            raise ValueError(_INVALID)
        step_id = event.payload.get("step_id")
        if isinstance(step_id, str) and step_id.strip():
            if step_id in events:
                raise ValueError(_INVALID)
            events[step_id] = event
        elif step_id is not None or "result_sha256" in event.payload:
            raise ValueError(_INVALID)
    return events


def _attempt_id(step):
    if isinstance(step.result_json, dict):
        return step.result_json.get("attempt_id")
    return None


def _step_attempts(session, run, steps) -> dict[str, Attempt]:
    ids = {attempt_id for step in steps if step.result_sha256 is not None
        and isinstance(attempt_id := _attempt_id(step), str)}
    if ids:
        return {attempt.id: attempt for attempt in session.scalars(select(Attempt).where(
            Attempt.run_id == run.id, Attempt.id.in_(ids)))}
    return {}


def _verify_step(session, step, run, event, attempts, start, cutoff, *, permit_direct_setup=False) -> bool:
    if step.run_id != run.id or event is not None and event.sequence > cutoff:
        raise ValueError(_INVALID)
    if step.result_sha256 is None and (event is None or "result_sha256" not in event.payload):
        if permit_direct_setup and start is None and step.result_mac is None:
            return False
        if (step.status == "succeeded" and isinstance(step.result_json, dict)
                and (start is None or event is None or event.sequence < start)
                and _matches(step.result_mac, legacy_record_mac(session, run, step))):
            return False
        raise ValueError(_INVALID)
    if event is None or step.status != "succeeded" or not isinstance(step.result_json, dict):
        raise ValueError(_INVALID)
    digest = _sha256(step.result_json)
    if (not isinstance(step.result_json.get("output"), dict)
            or event.payload.get("stage") != step.stage or event.payload.get("provider") != step.result_json.get("actual_provider")
            or not _matches(step.result_sha256, digest) or not _matches(event.payload.get("result_sha256"), digest)
            or not _matches(step.result_mac, _mac(session, run, _step_identity(step), event, digest))):
        raise ValueError(_INVALID)
    attempt_id = _attempt_id(step)
    attempt = attempts.get(attempt_id) if isinstance(attempt_id, str) else None
    if (attempt is None or attempt.step_id != step.id or attempt.status != "succeeded"
            or attempt.provider != step.provider or not isinstance(attempt.request_json, dict)
            or attempt.request_json.get("stage") != step.stage or attempt.request_json.get("role") != step.role_slot_id
            or not _matches(digest, _sha256(attempt.response_json))):
        raise ValueError(_INVALID)
    return True


def verify_step_integrity(session, step, run, *, event_cutoff=None) -> bool:
    """Return whether a contribution has a valid seal within the requested cutoff."""
    return step.id in verify_steps_integrity(session, [step], run, event_cutoff=event_cutoff)


def verify_steps_integrity(session, steps, run, *, event_cutoff=None) -> set[str]:
    """Verify a batch of scoped contributions and return the sealed step identities."""
    start = _start(session, run)
    cutoff = run.event_sequence if event_cutoff is None else event_cutoff
    if type(cutoff) is not int or not 0 <= cutoff <= run.event_sequence:
        raise ValueError(_INVALID)
    steps = list(steps)
    events = _commit_events(session, run)
    attempts = _step_attempts(session, run, steps)
    return {step.id for step in steps if _verify_step(session, step, run, events.get(step.id), attempts, start, cutoff)}


def verify_committed_steps(session, run):
    """Check all current contributions before they can influence new work or a report."""
    start = _start(session, run)
    events = _commit_events(session, run)
    steps = {step.id: step for step in session.scalars(select(Step).where(Step.run_id == run.id,
        or_(Step.status == "succeeded", Step.result_sha256.is_not(None), Step.result_mac.is_not(None))))}
    required = {step_id for step_id, event in events.items() if "result_sha256" in event.payload
        or start is not None and event.sequence >= start}
    if not required <= steps.keys():
        raise ValueError(_INVALID)
    attempts = _step_attempts(session, run, steps.values())
    for step in steps.values():
        _verify_step(session, step, run, events.get(step.id), attempts, start, run.event_sequence, permit_direct_setup=True)
