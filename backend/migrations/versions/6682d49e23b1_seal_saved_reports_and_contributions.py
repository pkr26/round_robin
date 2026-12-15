"""Seal saved report versions and committed contributions, and backfill existing rows once.

Revision ID: 6682d49e23b1
Revises: e7209a4f361c

Adds ``report_versions.content_sha256`` and ``content_seal`` and ``steps.result_sha256`` and ``result_seal``
(persistence-schema-5, exports-read-adapters-3; docs/adr/0012). Applied online, the upgrade seals every saved report
version and every committed contribution as it stands, under ROUND_ROBIN_COMMAND_HASH_KEY, so every report saved before
it stays readable and any later edit is detected. The rows are trusted as they are when the upgrade runs: take the backup
first, as docs/OPERATIONS.md says. Offline SQL output (``alembic upgrade head --sql``) cannot read rows, so it adds the
columns only and leaves earlier reports unsealed, which every read then refuses; run this revision online.

The sealing below is a frozen copy of ``rr-seal-v1`` as reports/integrity.py defined it at this revision, so a later
change to the product module cannot change what this migration writes. backend/tests/test_report_integrity.py checks
that the product verifies every seal it writes.
"""
import hashlib
import hmac
import json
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


def _journal(found, digest_key):
    """The single event naming the record, or none; several mean a corrupt history, which is never sealed."""
    if len(found) > 1:
        return None
    if not found:
        return {"sequence": None, "chained": False}
    sequence, payload = found[0]
    return {"sequence": sequence, "chained": digest_key in payload}


def backfill(connection) -> dict:
    """Seal every unsealed saved report version and committed contribution, one run at a time."""
    key = os.environ.get("ROUND_ROBIN_COMMAND_HASH_KEY", DEVELOPMENT_KEY).encode("utf-8")
    run_ids = set(connection.execute(sa.select(steps.c.run_id).where(steps.c.result_json.is_not(None), steps.c.result_seal.is_(None))).scalars())
    run_ids |= set(connection.execute(sa.select(reports.c.run_id).where(reports.c.content_seal.is_(None))).scalars())
    sealed = {"report_versions": 0, "steps": 0}
    for run_id in sorted(run_ids):
        journal = [(row.sequence, row.event_type, row.payload) for row in connection.execute(
            sa.select(events.c.sequence, events.c.event_type, events.c.payload).where(events.c.run_id == run_id))]
        for step in connection.execute(sa.select(steps).where(steps.c.run_id == run_id, steps.c.result_json.is_not(None), steps.c.result_seal.is_(None))).all():
            found = [(sequence, payload) for sequence, kind, payload in journal
                     if kind == "content.committed" and isinstance(payload, dict) and payload.get("step_id") == step.id]
            bound = _journal(found, "result_sha256")
            result_sha256 = _digest(step.result_json)
            if bound is None or bound["chained"] and found[0][1]["result_sha256"] != result_sha256:
                continue
            message = {"kind": "step_result", "identity": {"id": step.id, "run_id": step.run_id, "stage": step.stage, "round": step.round,
                       "stage_iteration": step.stage_iteration, "role_slot_id": step.role_slot_id, "provider": step.provider},
                       "sha256": result_sha256, "journal": bound}
            connection.execute(steps.update().where(steps.c.id == step.id).values(result_sha256=result_sha256, result_seal=_seal(message, key)))
            sealed["steps"] += 1
        for report in connection.execute(sa.select(reports).where(reports.c.run_id == run_id, reports.c.content_seal.is_(None))).all():
            found = [(sequence, payload) for sequence, kind, payload in journal
                     if kind in PUBLICATION_EVENTS and isinstance(payload, dict) and payload.get("report_id") == report.id]
            bound = _journal(found, "content_sha256")
            content_sha256 = _digest(report.content)
            if bound is None or bound["chained"] and found[0][1]["content_sha256"] != content_sha256:
                continue
            cited = report.content.get("evidence_ids") if isinstance(report.content, dict) else None
            sources = []
            if isinstance(cited, list) and cited and all(isinstance(identity, str) for identity in cited):
                sources = sorted([row.id, _digest(row.content), row.sha256] for row in connection.execute(
                    sa.select(evidence.c.id, evidence.c.content, evidence.c.sha256).where(evidence.c.run_id == run_id, evidence.c.id.in_(sorted(set(cited))))))
            message = {"kind": "report_version", "identity": {"id": report.id, "run_id": report.run_id, "version": report.version,
                       "event_cutoff": report.event_cutoff, "created_at": _instant(report.created_at)},
                       "sha256": content_sha256, "journal": bound, "sources": sources}
            connection.execute(reports.update().where(reports.c.id == report.id).values(content_sha256=content_sha256, content_seal=_seal(message, key)))
            sealed["report_versions"] += 1
    return sealed


def upgrade():
    op.add_column("report_versions", sa.Column("content_sha256", sa.String(64), nullable=True))
    op.add_column("report_versions", sa.Column("content_seal", sa.String(128), nullable=True))
    op.add_column("steps", sa.Column("result_sha256", sa.String(64), nullable=True))
    op.add_column("steps", sa.Column("result_seal", sa.String(128), nullable=True))
    if not context.is_offline_mode():
        backfill(op.get_bind())


def downgrade():
    op.drop_column("steps", "result_seal")
    op.drop_column("steps", "result_sha256")
    op.drop_column("report_versions", "content_seal")
    op.drop_column("report_versions", "content_sha256")
