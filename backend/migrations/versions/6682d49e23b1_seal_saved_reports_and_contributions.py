"""Seal saved report versions and committed contributions, and backfill existing rows once.

Revision ID: 6682d49e23b1
Revises: e7209a4f361c

Adds ``report_versions.content_sha256`` and ``content_seal`` and ``steps.result_sha256`` and ``result_seal``
(persistence-schema-5, exports-read-adapters-3; docs/adr/0012). Applied online, the upgrade seals every saved report
version and every committed contribution as it stands, under ROUND_ROBIN_COMMAND_HASH_KEY, except the records described
below: the seal check refuses a report or contribution that has no seal, and detects a later edit, made without the
key, of what a seal binds. The rows are trusted as they are when the upgrade runs: take the backup first, as
docs/OPERATIONS.md says. Offline SQL output (``alembic upgrade head --sql``) cannot read rows, so it adds the columns
only and leaves earlier reports unsealed, which the seal check then refuses; run this revision online.

A failed upgrade can be run again (x-exports-read-adapters-3-followups). On SQLite the columns that a failed attempt
added stay, while ``alembic_version`` stays at e7209a4f361c, so the upgrade, applied online, adds only the columns that
are missing. The backfill reads each JSON value it needs as the database stores it, and decodes it itself. It leaves a
record unsealed when it cannot decode the record's own JSON (for example truncated, not UTF-8, or nested deeper than the
decoder allows), an event of its run that could name the record (a publication event for a report, a commit event for
a contribution) or, for a report, a passage it cites, because it cannot tell what that record's seal would bind. As
before, it also leaves unsealed a record that two such events name, or whose event carries a digest other than the
record's own. It seals the other rows as usual and logs how many records it left unsealed. Such a record stays
unreadable: the seal check refuses it as it refuses an altered one, and refuses a report that rests on such a
contribution. docs/FAILURE_HANDLING.md describes reads that fail before that check, or without one.

The sealing below is a frozen copy of ``rr-seal-v1`` as reports/integrity.py defined it at this revision, so a later
change to the product module cannot change what this migration writes. backend/tests/test_report_integrity.py checks
that the product verifies every seal it writes.
"""
import hashlib
import hmac
import json
import logging
import os
from datetime import timezone

from alembic import context, op
import sqlalchemy as sa

revision = "6682d49e23b1"
down_revision = "e7209a4f361c"
branch_labels = None
depends_on = None

SCHEME = "rr-seal-v1"
DEVELOPMENT_KEY = "localhost-development-command-hash-key"
PUBLICATION_EVENTS = ("report.published", "report.reassessed")
COMMIT_EVENT = "content.committed"
COLUMNS = (("report_versions", "content_sha256", 64), ("report_versions", "content_seal", 128),
           ("steps", "result_sha256", 64), ("steps", "result_seal", 128))
#: The type a stored JSON value is read as. SQLite returns the stored bytes, so that a value that is not valid UTF-8 is
#: refused by ``_loaded`` instead of failing the whole query; PostgreSQL returns text.
STORED = {"sqlite": sa.LargeBinary}
logger = logging.getLogger("alembic.runtime.migration")

reports = sa.table("report_versions", sa.column("id", sa.String), sa.column("run_id", sa.String), sa.column("version", sa.Integer),
                   sa.column("event_cutoff", sa.Integer), sa.column("content", sa.JSON), sa.column("created_at", sa.DateTime(timezone=True)),
                   sa.column("content_sha256", sa.String), sa.column("content_seal", sa.String))
steps = sa.table("steps", sa.column("id", sa.String), sa.column("run_id", sa.String), sa.column("stage", sa.String), sa.column("round", sa.Integer),
                 sa.column("stage_iteration", sa.Integer), sa.column("role_slot_id", sa.String), sa.column("provider", sa.String),
                 sa.column("result_json", sa.JSON), sa.column("result_sha256", sa.String), sa.column("result_seal", sa.String))
events = sa.table("events", sa.column("run_id", sa.String), sa.column("sequence", sa.Integer), sa.column("event_type", sa.String), sa.column("payload", sa.JSON))
evidence = sa.table("evidence", sa.column("id", sa.String), sa.column("run_id", sa.String), sa.column("content", sa.JSON), sa.column("sha256", sa.String))


def _canonical(value) -> bytes:
    stored = json.loads(json.dumps(value))
    return json.dumps(stored, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8", "surrogatepass")


def _digest(value) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _seal(message: dict, key: bytes) -> str:
    key_id = hashlib.sha256(b"round-robin seal key id\x00" + key).hexdigest()[:16]
    return f"{SCHEME}:{key_id}:{hmac.new(key, _canonical({'scheme': SCHEME, **message}), hashlib.sha256).hexdigest()}"


def _instant(value):
    return (value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)).isoformat()


def _stored(connection, column):
    """A JSON column as the value the database stores, for ``_loaded`` to decode."""
    return sa.cast(column, STORED.get(connection.dialect.name, sa.Text)).label(column.name)


def _loaded(raw):
    """A stored JSON value decoded as the product's reader decodes it (``json.loads`` of its UTF-8 text), with its digest;
    None when that fails."""
    try:
        value = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        return value, _digest(value)
    except (TypeError, ValueError, RecursionError):
        return None


def _journal(found, digest_key):
    """The single event naming the record, or none; several mean a corrupt history, which is never sealed."""
    if len(found) > 1:
        return None
    if not found:
        return {"sequence": None, "chained": False}
    sequence, payload = found[0]
    return {"sequence": sequence, "chained": digest_key in payload}


def _step_seal(step, journal, key):
    """A committed contribution's digest and seal, or None when it must stay unsealed."""
    loaded = _loaded(step.result_json)
    if loaded is None:
        return None
    found = [(sequence, payload) for sequence, kind, payload in journal
             if kind == COMMIT_EVENT and isinstance(payload, dict) and payload.get("step_id") == step.id]
    bound = _journal(found, "result_sha256")
    result_sha256 = loaded[1]
    if bound is None or bound["chained"] and found[0][1]["result_sha256"] != result_sha256:
        return None
    message = {"kind": "step_result", "identity": {"id": step.id, "run_id": step.run_id, "stage": step.stage, "round": step.round,
               "stage_iteration": step.stage_iteration, "role_slot_id": step.role_slot_id, "provider": step.provider},
               "sha256": result_sha256, "journal": bound}
    return result_sha256, _seal(message, key)


def _report_seal(connection, report, journal, key):
    """A saved report version's digest and seal, or None when it must stay unsealed."""
    loaded = _loaded(report.content)
    if loaded is None:
        return None
    content, content_sha256 = loaded
    found = [(sequence, payload) for sequence, kind, payload in journal
             if kind in PUBLICATION_EVENTS and isinstance(payload, dict) and payload.get("report_id") == report.id]
    bound = _journal(found, "content_sha256")
    if bound is None or bound["chained"] and found[0][1]["content_sha256"] != content_sha256:
        return None
    cited = content.get("evidence_ids") if isinstance(content, dict) else None
    sources = []
    if isinstance(cited, list) and cited and all(isinstance(identity, str) for identity in cited):
        for row in connection.execute(sa.select(evidence.c.id, _stored(connection, evidence.c.content), evidence.c.sha256).where(
                evidence.c.run_id == report.run_id, evidence.c.id.in_(sorted(set(cited))))):
            passage = _loaded(row.content)
            if passage is None:
                return None
            sources.append([row.id, passage[1], row.sha256])
    message = {"kind": "report_version", "identity": {"id": report.id, "run_id": report.run_id, "version": report.version,
               "event_cutoff": report.event_cutoff, "created_at": _instant(report.created_at)},
               "sha256": content_sha256, "journal": bound, "sources": sorted(sources)}
    return content_sha256, _seal(message, key)


def backfill(connection) -> dict:
    """Seal every unsealed saved report version and committed contribution, one run at a time.

    Returns how many of each it sealed; the module docstring says which it leaves unsealed, and the log counts them.
    """
    key = os.environ.get("ROUND_ROBIN_COMMAND_HASH_KEY", DEVELOPMENT_KEY).encode("utf-8")
    run_ids = set(connection.execute(sa.select(steps.c.run_id).where(steps.c.result_json.is_not(None), steps.c.result_seal.is_(None))).scalars())
    run_ids |= set(connection.execute(sa.select(reports.c.run_id).where(reports.c.content_seal.is_(None))).scalars())
    sealed = {"report_versions": 0, "steps": 0}
    unsealed = {"report_versions": 0, "steps": 0}
    for run_id in sorted(run_ids):
        journal, undecodable = [], set()
        for row in connection.execute(sa.select(events.c.sequence, events.c.event_type, _stored(connection, events.c.payload)).where(events.c.run_id == run_id)):
            loaded = _loaded(row.payload)
            if loaded is None:
                undecodable.add(row.event_type)
            else:
                journal.append((row.sequence, row.event_type, loaded[0]))
        for step in connection.execute(sa.select(steps.c.id, steps.c.run_id, steps.c.stage, steps.c.round, steps.c.stage_iteration, steps.c.role_slot_id,
                                                 steps.c.provider, _stored(connection, steps.c.result_json)).where(
                steps.c.run_id == run_id, steps.c.result_json.is_not(None), steps.c.result_seal.is_(None))).all():
            values = None if COMMIT_EVENT in undecodable else _step_seal(step, journal, key)
            if values is None:
                unsealed["steps"] += 1
                continue
            connection.execute(steps.update().where(steps.c.id == step.id).values(result_sha256=values[0], result_seal=values[1]))
            sealed["steps"] += 1
        for report in connection.execute(sa.select(reports.c.id, reports.c.run_id, reports.c.version, reports.c.event_cutoff, reports.c.created_at,
                                                   _stored(connection, reports.c.content)).where(
                reports.c.run_id == run_id, reports.c.content_seal.is_(None))).all():
            values = None if undecodable & set(PUBLICATION_EVENTS) else _report_seal(connection, report, journal, key)
            if values is None:
                unsealed["report_versions"] += 1
                continue
            connection.execute(reports.update().where(reports.c.id == report.id).values(content_sha256=values[0], content_seal=values[1]))
            sealed["report_versions"] += 1
    if any(unsealed.values()):
        logger.warning("Left %d saved report versions and %d committed contributions unsealed, so they stay unreadable: the backfill "
                       "could not decode their saved JSON, an event of their run that could name them or a passage they cite, or "
                       "their journal names them twice or carries a different digest", unsealed["report_versions"], unsealed["steps"])
    return sealed


def upgrade():
    online = not context.is_offline_mode()
    present = set()
    if online:
        inspector = sa.inspect(op.get_bind())
        present = {(table, column["name"]) for table in ("report_versions", "steps") for column in inspector.get_columns(table)}
    for table, column, length in COLUMNS:
        if (table, column) not in present:
            op.add_column(table, sa.Column(column, sa.String(length), nullable=True))
    if online:
        backfill(op.get_bind())


def downgrade():
    op.drop_column("steps", "result_seal")
    op.drop_column("steps", "result_sha256")
    op.drop_column("report_versions", "content_seal")
    op.drop_column("report_versions", "content_sha256")
