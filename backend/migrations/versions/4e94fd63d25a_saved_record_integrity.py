"""Record the saved report and contribution integrity cutover.

Revision ID: 4e94fd63d25a
Revises: e7209a4f361c
"""
import json

from alembic import op
import sqlalchemy as sa

revision = "4e94fd63d25a"
down_revision = "e7209a4f361c"
branch_labels = None
depends_on = None


def _migration_signer():
    from round_robin.configuration import Settings
    from round_robin.database.record_integrity import integrity_session_info

    settings = Settings()
    key = settings.command_hash_key
    if not settings.development and (key == "localhost-development-command-hash-key" or len(key) < 32):
        raise RuntimeError("Saved record migration requires the existing private command hash key")
    return integrity_session_info(key)["record_integrity_signer"]


def _sign_existing_history(connection, sign):
    from round_robin.database.record_integrity import integrity_start_mac, legacy_record_cutover_mac

    runs = sa.table("runs", sa.column("id"), sa.column("owner_id"), sa.column("meeting_id"),
        sa.column("event_sequence"), sa.column("report_version"), sa.column("integrity_start_sequence"),
        sa.column("integrity_legacy_report_version"), sa.column("integrity_start_mac"))
    update = sa.update(runs).where(runs.c.id == sa.bindparam("run_id")).values(
        integrity_start_sequence=sa.bindparam("start"), integrity_legacy_report_version=sa.bindparam("report_ceiling"),
        integrity_start_mac=sa.bindparam("mac"))
    statement = sa.select(runs.c.id, runs.c.owner_id, runs.c.meeting_id, runs.c.event_sequence, runs.c.report_version)
    for batch in connection.execute(statement).mappings().partitions(500):
        signed = []
        for row in batch:
            start = row["event_sequence"] + 1
            ceiling = row["report_version"]
            signed.append({"run_id": row["id"], "start": start, "report_ceiling": ceiling,
                "mac": integrity_start_mac(sign, row["owner_id"], row["meeting_id"], row["id"], start, ceiling)})
        connection.execute(update, signed)

    report_identity = ("id", "version", "event_cutoff")
    step_identity = ("id", "status", "stage", "role_slot_id", "provider", "round", "stage_iteration")
    reports = sa.table("report_versions", sa.column("run_id"), sa.column("content_mac"), sa.column("content"),
        *(sa.column(name) for name in report_identity))
    steps = sa.table("steps", sa.column("run_id"), sa.column("result_mac"), sa.column("result_json"),
        *(sa.column(name) for name in step_identity))
    payload_type = sa.LargeBinary if connection.dialect.name == "sqlite" else sa.Text
    for kind, table, identity, payload_column, mac_column in (
        ("report", reports, report_identity, "content", "content_mac"),
        ("step", steps, step_identity, "result_json", "result_mac"),
    ):
        # Decode each row ourselves so malformed SQLite text or JSON cannot
        # abort a batch while the database driver fetches it.
        saved_payload = sa.cast(table.c[payload_column], payload_type).label("saved_payload")
        identities = sa.select(table.c.run_id, runs.c.owner_id, runs.c.meeting_id,
            *(table.c[name] for name in identity), saved_payload).select_from(table.join(runs, table.c.run_id == runs.c.id))
        if kind == "step":
            identities = identities.where(steps.c.status == "succeeded")
        persist_mac = sa.update(table).where(table.c.id == sa.bindparam("record_id")).values(
            {mac_column: sa.bindparam("identity_mac")})
        page = identities.order_by(table.c.id).limit(64)
        cursor = None
        while True:
            statement = page if cursor is None else page.where(table.c.id > cursor)
            batch = connection.execute(statement).mappings().all()
            if not batch:
                break
            signed = []
            for row in batch:
                try:
                    payload = json.loads(row["saved_payload"])
                    mac = legacy_record_cutover_mac(sign, row["owner_id"], row["meeting_id"], row["run_id"],
                        kind, tuple(row[name] for name in identity), payload)
                except (TypeError, ValueError, RecursionError):
                    continue
                signed.append({"record_id": row["id"], "identity_mac": mac})
            if signed:
                connection.execute(persist_mac, signed)
            cursor = batch[-1]["id"]


def upgrade():
    offline = op.get_context().as_sql
    if not offline:
        sign = _migration_signer()
        connection = op.get_bind()
        if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
            # sqlite3 otherwise takes the first DDL outside the physical transaction.
            connection.exec_driver_sql("BEGIN")
    if offline:
        # A fresh offline installation needs no signatures. Refuse to run the
        # generated upgrade against a populated database without the app key.
        op.create_table("saved_record_require_empty_runs",
            sa.Column("empty_runs", sa.Integer(), nullable=False),
            sa.CheckConstraint("empty_runs = 1", name="ck_saved_record_require_empty_runs"),
            prefixes=["TEMPORARY"])
        op.execute("INSERT INTO saved_record_require_empty_runs (empty_runs) SELECT 0 FROM runs LIMIT 1")
        op.drop_table("saved_record_require_empty_runs")
    op.add_column("runs", sa.Column("integrity_start_sequence", sa.Integer()))
    op.add_column("runs", sa.Column("integrity_legacy_report_version", sa.Integer()))
    op.add_column("runs", sa.Column("integrity_start_mac", sa.String(64)))
    op.add_column("steps", sa.Column("result_sha256", sa.String(64)))
    op.add_column("steps", sa.Column("result_mac", sa.String(64)))
    op.add_column("report_versions", sa.Column("content_sha256", sa.String(64)))
    op.add_column("report_versions", sa.Column("content_mac", sa.String(64)))
    if not offline:
        _sign_existing_history(connection, sign)


def downgrade():
    op.drop_column("report_versions", "content_mac")
    op.drop_column("report_versions", "content_sha256")
    op.drop_column("steps", "result_mac")
    op.drop_column("steps", "result_sha256")
    op.drop_column("runs", "integrity_start_mac")
    op.drop_column("runs", "integrity_legacy_report_version")
    op.drop_column("runs", "integrity_start_sequence")
