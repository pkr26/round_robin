"""Publication seals for saved report versions and committed contributions (persistence-schema-5; docs/adr/0012).

A seal makes a stored record tamper-evident. Each saved report version and each committed contribution (a succeeded
step's result) carries two values:

* its digest (``content_sha256`` or ``result_sha256``): the SHA-256 of the record's canonical JSON, computed from exactly
  the JSON the database stores, so the digest its writer records is the digest a reader recomputes;
* its seal (``content_seal`` or ``result_seal``): ``rr-seal-v1:<key id>:<HMAC-SHA256>`` under the deployment's private
  ``ROUND_ROBIN_COMMAND_HASH_KEY``, over the record's identity, its digest, the journal event that published or
  committed it, and, for a report, the exact stored evidence rows it cites.

The writer also chains the digest into that journal event (``report.published`` or ``report.reassessed`` carries
``content_sha256``; ``content.committed`` carries ``result_sha256``). Every read checks the digest, the journal event and
the seal before anything else (reports/read_adapters.py), and any mismatch is ``report_integrity_failed``. A writer who
can edit the database but does not hold the key cannot make altered bytes verify; one who holds the key can, which is why
the key must stay private (IMPROVEMENT_PLAN 7.6 T8).
"""

import hashlib
import hmac
import json
from datetime import timezone

from sqlalchemy import select

from round_robin.database.models import Event, EvidenceRecord, Step

SCHEME = "rr-seal-v1"
INTEGRITY_FAILED = "report_integrity_failed"
PUBLICATION_EVENTS = ("report.published", "report.reassessed")
COMMIT_EVENT = "content.committed"


class IntegrityFailure(ValueError):
    """A saved record does not match its digest, its seal, its journal event or the sources it cites.

    The message is a short reason for the operator's log (``digest_mismatch``, ``seal_key_changed`` and so on); it never
    carries saved content.
    """


def canonical_json(value) -> bytes:
    """The canonical bytes of a JSON value: sorted keys, compact separators, UTF-8.

    The value is first normalized to the JSON the database stores (lists for tuples, string keys), so a writer's in-memory
    value and the value a reader loads back give the same bytes.
    """
    stored = json.loads(json.dumps(value))
    return json.dumps(stored, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8", "surrogatepass")


def digest(value) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def _key() -> bytes:
    from round_robin.configuration import configured_command_hash_key
    return configured_command_hash_key().encode("utf-8")


def key_id(key: bytes) -> str:
    """A non-secret fingerprint of the key, so a seal made under another key is told apart from altered content."""
    return hashlib.sha256(b"round-robin seal key id\x00" + key).hexdigest()[:16]


def _seal(message: dict, key: bytes) -> str:
    mac = hmac.new(key, canonical_json({"scheme": SCHEME, **message}), hashlib.sha256).hexdigest()
    return f"{SCHEME}:{key_id(key)}:{mac}"


def _check_seal(message: dict, stored) -> None:
    key = _key()
    if not isinstance(stored, str) or not stored:
        raise IntegrityFailure("seal_missing")
    scheme, _, rest = stored.partition(":")
    if scheme != SCHEME:
        raise IntegrityFailure("seal_scheme_unknown")
    if rest.partition(":")[0] != key_id(key):
        raise IntegrityFailure("seal_key_changed")
    if not hmac.compare_digest(stored.encode("utf-8", "surrogatepass"), _seal(message, key).encode()):
        raise IntegrityFailure("seal_mismatch")


def _instant(value) -> str:
    """A stored timestamp as UTC ISO text, whether the database returned it naive (SQLite) or aware (PostgreSQL)."""
    return (value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)).isoformat()


def _journal(event, digest_key: str) -> dict:
    """The journal event a seal binds: its sequence, and whether it carries the record's digest (events saved before
    seals existed do not)."""
    if event is None:
        return {"sequence": None, "chained": False}
    return {"sequence": event.sequence, "chained": isinstance(event.payload, dict) and digest_key in event.payload}


# --- report versions ---------------------------------------------------------------------------------------------

def _report_message(row, *, event, sources) -> dict:
    return {"kind": "report_version",
            "identity": {"id": row.id, "run_id": row.run_id, "version": row.version, "event_cutoff": row.event_cutoff,
                         "created_at": _instant(row.created_at)},
            "sha256": row.content_sha256, "journal": _journal(event, "content_sha256"), "sources": sources}


def report_sources(session, run_id: str, content) -> list:
    """The stored evidence rows a report cites, each bound by the digest of its whole row, not only its passage text."""
    identities = content.get("evidence_ids") if isinstance(content, dict) else None
    if not isinstance(identities, list) or not identities or not all(isinstance(identity, str) for identity in identities):
        return []
    rows = session.scalars(select(EvidenceRecord).where(EvidenceRecord.run_id == run_id, EvidenceRecord.id.in_(sorted(set(identities)))))
    return sorted([row.id, digest(row.content), row.sha256] for row in rows)


def publication_event(session, row):
    """The one journal event that published this report version, or None for a version saved before events named it."""
    found = [event for event in session.scalars(select(Event).where(Event.run_id == row.run_id, Event.event_type.in_(PUBLICATION_EVENTS)))
             if isinstance(event.payload, dict) and event.payload.get("report_id") == row.id]
    if len(found) > 1:
        raise IntegrityFailure("publication_event_ambiguous")
    return found[0] if found else None


def seal_report_version(session, row, *, event) -> None:
    """Seal a report version as it is published or backfilled.

    The writer sets ``row.content_sha256 = digest(row.content)`` and, when publishing, appends ``event`` with that digest.
    """
    computed = digest(row.content)
    if row.content_sha256 != computed or event is not None and isinstance(event.payload, dict) and event.payload.get("content_sha256", computed) != computed:
        raise IntegrityFailure("publication_digest")
    row.content_seal = _seal(_report_message(row, event=event, sources=report_sources(session, row.run_id, row.content)), _key())


def verify_report_version(session, row) -> None:
    """Check a saved report version's digest, its publication event and its seal; raise IntegrityFailure otherwise."""
    if not isinstance(row.content_sha256, str) or row.content_sha256 != digest(row.content):
        raise IntegrityFailure("digest_mismatch")
    event = publication_event(session, row)
    if event is not None:
        payload = event.payload
        if payload.get("version", row.version) != row.version or event.sequence > row.event_cutoff:
            raise IntegrityFailure("publication_event_mismatch")
        if payload.get("content_sha256", row.content_sha256) != row.content_sha256:
            raise IntegrityFailure("publication_event_digest")
    _check_seal(_report_message(row, event=event, sources=report_sources(session, row.run_id, row.content)), row.content_seal)


# --- committed contributions -------------------------------------------------------------------------------------

def _step_message(step, *, event) -> dict:
    return {"kind": "step_result",
            "identity": {"id": step.id, "run_id": step.run_id, "stage": step.stage, "round": step.round,
                         "stage_iteration": step.stage_iteration, "role_slot_id": step.role_slot_id, "provider": step.provider},
            "sha256": step.result_sha256, "journal": _journal(event, "result_sha256")}


def seal_step_result(step, *, event) -> None:
    """Seal a contribution as it is committed or backfilled.

    The writer sets ``step.result_sha256 = digest(step.result_json)`` and, when committing, appends ``event`` (its
    content.committed event) with that digest.
    """
    computed = digest(step.result_json)
    if step.result_sha256 != computed or event is not None and isinstance(event.payload, dict) and event.payload.get("result_sha256", computed) != computed:
        raise IntegrityFailure("commit_digest")
    step.result_seal = _seal(_step_message(step, event=event), _key())


def verify_step_result(step, *, event) -> None:
    """Check a committed contribution's digest, its content.committed event and its seal."""
    if not isinstance(step.result_json, dict) or not isinstance(step.result_sha256, str) or step.result_sha256 != digest(step.result_json):
        raise IntegrityFailure("digest_mismatch")
    if event is not None:
        payload = event.payload if isinstance(event.payload, dict) else {}
        if payload.get("step_id") != step.id or payload.get("result_sha256", step.result_sha256) != step.result_sha256:
            raise IntegrityFailure("commit_event_mismatch")
    _check_seal(_step_message(step, event=event), step.result_seal)


def commit_events(session, run_id: str, *, cutoff: int | None = None) -> dict:
    """The content.committed event of each committed step of a run, up to an event cutoff."""
    query = select(Event).where(Event.run_id == run_id, Event.event_type == COMMIT_EVENT)
    if cutoff is not None:
        query = query.where(Event.sequence <= cutoff)
    events = {}
    for event in session.scalars(query.order_by(Event.sequence)):
        step_id = event.payload.get("step_id") if isinstance(event.payload, dict) else None
        if step_id is None:
            continue
        if not isinstance(step_id, str) or not step_id.strip():
            raise IntegrityFailure("commit_event_invalid")
        if step_id in events:
            raise IntegrityFailure("commit_event_ambiguous")
        events[step_id] = event
    return events


def verify_contributions(session, run_id: str, steps) -> None:
    """Check each committed contribution among ``steps`` (steps that hold a result) against the run's journal."""
    events = commit_events(session, run_id)
    for step in steps:
        verify_step_result(step, event=events.get(step.id))


def verify_committed(session, run_id: str, cutoff: int) -> None:
    """Check every contribution that a report's journal says was committed by its cutoff."""
    events = commit_events(session, run_id, cutoff=cutoff)
    steps = {step.id: step for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.id.in_(sorted(events))))}
    for step_id, event in events.items():
        step = steps.get(step_id)
        if step is None:
            raise IntegrityFailure("committed_step_missing")
        verify_step_result(step, event=event)
