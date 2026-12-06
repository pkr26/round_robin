"""Persist the first terminal transition for bounded finishing reserves.

Revision ID: 9d30cbf7291e
Revises: 4e94fd63d25a
"""

from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision = "9d30cbf7291e"
down_revision = "4e94fd63d25a"
branch_labels = None
depends_on = None

_BATCH_SIZE = 500
_TERMINAL = ("completed", "completed_with_limitations", "failed", "cancelled")
_TERMINAL_EVENTS = (
    "report.published", "run.accounting_unavailable", "run.saved_state_unavailable",
    "run.report_publication_blocked",
)


def _instant(value):
    try:
        if not isinstance(value, str) or len(value) > 128:
            return None
        value = datetime.fromisoformat(value)
        return (value.replace(tzinfo=UTC) if value.tzinfo is None else value).astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _backfill_first_terminal(connection, *, now=None):
    # Only scalar identities and timestamps are read. A damaged JSON payload
    # must not prevent independent, conservative historical time attribution.
    now = now or datetime.now(UTC)
    runs = sa.table("runs", sa.column("id", sa.String), sa.column("status", sa.String),
        sa.column("created_at", sa.DateTime(timezone=True)), sa.column("report_version", sa.Integer),
        sa.column("first_terminal_at", sa.DateTime(timezone=True)))
    events = sa.table("events", sa.column("run_id", sa.String), sa.column("sequence", sa.Integer),
        sa.column("event_type", sa.String), sa.column("created_at", sa.DateTime(timezone=True)))
    first_marker = (sa.select(sa.cast(events.c.created_at, sa.String))
        .where(events.c.run_id == runs.c.id, events.c.event_type.in_(_TERMINAL_EVENTS))
        .order_by(events.c.sequence).limit(1).correlate(runs).scalar_subquery())
    statement = sa.select(runs.c.id, runs.c.status, runs.c.report_version,
        sa.cast(runs.c.created_at, sa.String).label("created_at"), first_marker.label("terminal_at"))
    update = sa.update(runs).where(runs.c.id == sa.bindparam("run_id")).values(
        first_terminal_at=sa.bindparam("terminal_at"))
    cursor = None
    while True:
        page = statement.where(runs.c.id > cursor) if cursor is not None else statement
        rows = connection.execute(page.order_by(runs.c.id).limit(_BATCH_SIZE)).mappings().all()
        if not rows:
            break
        values = []
        for row in rows:
            created_at, terminal_at = _instant(row["created_at"]), _instant(row["terminal_at"])
            if terminal_at is not None and (created_at is None or terminal_at < created_at or terminal_at > now):
                terminal_at = None
            if terminal_at is None and (row["terminal_at"] is not None or row["status"] in _TERMINAL
                                       or (row["report_version"] or 0) > 0):
                # No new upgrade-time grace when history was purged or absent.
                terminal_at = created_at
            if terminal_at is not None:
                values.append({"run_id": row["id"], "terminal_at": terminal_at})
        if values:
            connection.execute(update, values)
        cursor = rows[-1]["id"]


def upgrade():
    offline = op.get_context().as_sql
    if not offline:
        connection = op.get_bind()
        if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN")
    op.add_column("runs", sa.Column("first_terminal_at", sa.DateTime(timezone=True), nullable=True))
    if not offline:
        _backfill_first_terminal(connection)
    # The preceding integrity migration already restricts offline installation
    # SQL to empty runs, so that path has no historical rows to backfill.
    op.create_index("ix_runs_status_first_terminal_at", "runs", ["status", "first_terminal_at", "id"])
    op.create_index("ix_budget_operations_kind_status_run_id", "budget_operations", ["kind", "status", "run_id"])


def downgrade():
    op.drop_index("ix_budget_operations_kind_status_run_id", table_name="budget_operations")
    op.drop_index("ix_runs_status_first_terminal_at", table_name="runs")
    op.drop_column("runs", "first_terminal_at")
