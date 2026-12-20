"""Add the Council's tables and the three council columns of steps.

Revision ID: b2bdcb365cfd
Revises: 6682d49e23b1

Creates protocol_specs, frames, frame_options, frame_criteria, seats, cells, positions, quotes and decisions
(IMPROVEMENT_PLAN 3.3; database/council_models.py), adds the nullable columns contract_version, packet_sha256 and
peer_order_seed to steps, each with its CHECK constraint, and the unique index uq_step_contribution on steps (id, run_id,
role_slot_id, round) that the council tables' composite foreign keys to their steps name. It changes no existing row.
The downgrade drops them all.

The word lists below are this revision's own copies, so a later change to the product modules cannot change what it
creates; backend/tests/council/test_council_schema.py checks that they equal database/council_models.py's.
"""
from alembic import op
import sqlalchemy as sa

revision = "b2bdcb365cfd"
down_revision = "6682d49e23b1"
branch_labels = None
depends_on = None

OPTION_VALUES = tuple(f"O{index}" for index in range(1, 9))
ALTERNATIVE_VALUES = (*OPTION_VALUES, "DEFER")
CRITERION_VALUES = tuple(f"K{index}" for index in range(1, 13))
SEAT_VALUES = ("A", "B", "C", "D", "E")
EVIDENCE_HANDLE_VALUES = tuple(f"E{index}" for index in range(1, 151))
KIND_VALUES = ("choose_one", "yes_no")
ROLE_VALUES = ("candidate", "baseline")
LIMIT_VALUES = ("budget", "deadline", "lead_time")
VENDOR_VALUES = ("openai", "anthropic", "google")
DUTY_VALUES = ("seat", "advocate")
VERDICT_VALUES = ("pass", "fail", "not_applicable", "unknown")
EVIDENCE_VALUES = ("verified", "calculation", "owner", "unverified")
PARTY_VALUES = (*OPTION_VALUES, "owner", "neutral", "unbound")
OUTCOME_VALUES = ("verified", "mismatch", "too_short", "numbers_missing")
STATUS_VALUES = ("consensus", "majority", "split", "needs_evidence", "no_feasible_option", "insufficient_openings")
READINESS_VALUES = ("ready_to_choose", "conditional", "no_feasible_option", "insufficient_evidence")
RULE_VALUES = ("board-decision-v2",)
PROTOCOL_VALUES = ("council-v1",)
CONTRACT_VALUES = ("rr_opening_v1", "rr_minutes_v1")
#: The tables this revision creates, in the order the downgrade drops them.
TABLES = ("quotes", "positions", "cells", "decisions", "seats", "frame_criteria", "frame_options", "frames", "protocol_specs")


def one_of(column, values):
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


def check(table, name, condition):
    return sa.CheckConstraint(condition, name=f"ck_{table}_{name}")


def to_step(table):
    return sa.ForeignKeyConstraint(["step_id", "run_id", "seat_id", "round"], ["steps.id", "steps.run_id", "steps.role_slot_id", "steps.round"],
                                   name=f"fk_{table}_step")


def to_seat(table):
    return sa.ForeignKeyConstraint(["run_id", "seat_id"], ["seats.run_id", "seats.seat_id"], name=f"fk_{table}_seat")


def text(length=None):
    return sa.String(length) if length else sa.Text()


def required(name, kind):
    return sa.Column(name, kind, nullable=False)


def optional(name, kind):
    return sa.Column(name, kind, nullable=True)


def upgrade():
    op.add_column("steps", sa.Column("contract_version", sa.String(40), check("steps", "contract_version", one_of("contract_version", CONTRACT_VALUES)),
                                     nullable=True))
    op.add_column("steps", sa.Column("packet_sha256", sa.String(64), check("steps", "packet_sha256", "length(packet_sha256) = 64"), nullable=True))
    op.add_column("steps", sa.Column("peer_order_seed", sa.BigInteger(), check("steps", "peer_order_seed", "peer_order_seed >= 0"), nullable=True))
    op.create_index("uq_step_contribution", "steps", ["id", "run_id", "role_slot_id", "round"], unique=True)
    op.create_table(
        "protocol_specs", required("spec_id", text(64)), required("spec_hash", text(64)), required("protocol_version", text(32)), required("body", text()),
        required("created_at", sa.DateTime(timezone=True)),
        sa.PrimaryKeyConstraint("spec_id", name="pk_protocol_specs"), sa.UniqueConstraint("spec_id", "spec_hash", name="uq_protocol_specs_pin"),
        sa.UniqueConstraint("spec_hash", name="uq_protocol_specs_hash"),
        check("protocol_specs", "protocol_version", one_of("protocol_version", PROTOCOL_VALUES)),
        check("protocol_specs", "spec_hash", "length(spec_hash) = 64"))
    op.create_table(
        "frames", required("run_id", text(96)), required("kind", text(16)), required("question", text()), required("timezone", text(64)),
        optional("currency", text(3)), optional("horizon_months", sa.Integer()), required("facts", sa.JSON()), required("unknowns", sa.JSON()),
        sa.PrimaryKeyConstraint("run_id", name="pk_frames"), sa.ForeignKeyConstraint(["run_id"], ["runs.id"], name="fk_frames_run"),
        check("frames", "kind", one_of("kind", KIND_VALUES)), check("frames", "currency", "currency IS NULL OR length(currency) = 3"),
        check("frames", "horizon_months", "horizon_months IS NULL OR horizon_months BETWEEN 1 AND 120"))
    op.create_table(
        "frame_options", required("run_id", text(96)), required("option_id", text(8)), required("ordinal", sa.Integer()), required("label", text(500)),
        required("role", text(16)), required("quote_lines", sa.JSON()),
        sa.PrimaryKeyConstraint("run_id", "option_id", name="pk_frame_options"),
        sa.ForeignKeyConstraint(["run_id"], ["frames.run_id"], name="fk_frame_options_frame"),
        sa.UniqueConstraint("run_id", "ordinal", name="uq_frame_options_ordinal"),
        check("frame_options", "option_id", one_of("option_id", OPTION_VALUES)), check("frame_options", "ordinal", "ordinal BETWEEN 1 AND 8"),
        check("frame_options", "role", one_of("role", ROLE_VALUES)))
    op.create_table(
        "frame_criteria", required("run_id", text(96)), required("criterion_id", text(8)), required("rank", sa.Integer()), required("label", text(500)),
        required("must_have", sa.Boolean()), optional("limit_kind", text(16)), optional("limit_value", text(64)),
        sa.PrimaryKeyConstraint("run_id", "criterion_id", name="pk_frame_criteria"),
        sa.ForeignKeyConstraint(["run_id"], ["frames.run_id"], name="fk_frame_criteria_frame"),
        sa.UniqueConstraint("run_id", "rank", name="uq_frame_criteria_rank"),
        check("frame_criteria", "criterion_id", one_of("criterion_id", CRITERION_VALUES)), check("frame_criteria", "rank", "rank BETWEEN 1 AND 12"),
        check("frame_criteria", "limit_kind", "limit_kind IS NULL OR " + one_of("limit_kind", LIMIT_VALUES)),
        check("frame_criteria", "limit_value", "(limit_kind IS NULL) = (limit_value IS NULL)"))
    op.create_table(
        "seats", required("run_id", text(96)), required("seat_id", text(1)), required("lens_id", text(40)), required("lens_version", text(40)),
        required("vendor", text(32)), required("model", text(120)), required("assignment_seed", sa.BigInteger()), required("duty", text(16)),
        sa.PrimaryKeyConstraint("run_id", "seat_id", name="pk_seats"), sa.ForeignKeyConstraint(["run_id"], ["frames.run_id"], name="fk_seats_frame"),
        check("seats", "seat_id", one_of("seat_id", SEAT_VALUES)), check("seats", "vendor", one_of("vendor", VENDOR_VALUES)),
        check("seats", "duty", one_of("duty", DUTY_VALUES)), check("seats", "assignment_seed", "assignment_seed >= 0"))
    op.create_table(
        "cells", required("run_id", text(96)), required("seat_id", text(1)), required("round", sa.Integer()), required("option_id", text(8)),
        required("criterion_id", text(8)), required("step_id", text(96)), required("verdict", text(16)), required("evidence", text(16)),
        required("party", text(16)), required("reason", text()), required("handles", sa.JSON()), required("decisive", sa.Boolean()),
        sa.PrimaryKeyConstraint("run_id", "seat_id", "round", "option_id", "criterion_id", name="pk_cells"), to_seat("cells"),
        sa.ForeignKeyConstraint(["run_id", "option_id"], ["frame_options.run_id", "frame_options.option_id"], name="fk_cells_option"),
        sa.ForeignKeyConstraint(["run_id", "criterion_id"], ["frame_criteria.run_id", "frame_criteria.criterion_id"], name="fk_cells_criterion"),
        to_step("cells"), check("cells", "round", "round >= 1"), check("cells", "verdict", one_of("verdict", VERDICT_VALUES)),
        check("cells", "evidence", one_of("evidence", EVIDENCE_VALUES)), check("cells", "party", one_of("party", PARTY_VALUES)),
        check("cells", "evidence_party", "(evidence <> 'owner' OR party = 'owner') AND (evidence <> 'calculation' OR party = 'neutral')"))
    op.create_table(
        "positions", required("run_id", text(96)), required("seat_id", text(1)), required("round", sa.Integer()), required("alternative", text(8)),
        optional("option_id", text(8)), required("step_id", text(96)), required("rank", sa.Integer()), optional("p", sa.Numeric(5, 4)),
        sa.PrimaryKeyConstraint("run_id", "seat_id", "round", "alternative", name="pk_positions"),
        sa.UniqueConstraint("run_id", "seat_id", "round", "rank", name="uq_positions_rank"), to_seat("positions"),
        sa.ForeignKeyConstraint(["run_id", "option_id"], ["frame_options.run_id", "frame_options.option_id"], name="fk_positions_option"),
        to_step("positions"), check("positions", "round", "round >= 1"), check("positions", "alternative", one_of("alternative", ALTERNATIVE_VALUES)),
        check("positions", "option_id", "(alternative = 'DEFER' AND option_id IS NULL) OR "
                                        "(alternative <> 'DEFER' AND option_id IS NOT NULL AND option_id = alternative)"),
        check("positions", "rank", "rank BETWEEN 1 AND 9"), check("positions", "p", "p IS NULL OR (p >= 0 AND p <= 1)"))
    op.create_table(
        "quotes", required("id", text(96)), required("run_id", text(96)), required("seat_id", text(1)), required("round", sa.Integer()),
        required("step_id", text(96)), optional("option_id", text(8)), optional("criterion_id", text(8)), required("handle", text(8)),
        required("text", text()), required("outcome", text(16)),
        sa.PrimaryKeyConstraint("id", name="pk_quotes"), to_step("quotes"), to_seat("quotes"),
        sa.ForeignKeyConstraint(["run_id", "seat_id", "round", "option_id", "criterion_id"],
                                ["cells.run_id", "cells.seat_id", "cells.round", "cells.option_id", "cells.criterion_id"], name="fk_quotes_cell"),
        check("quotes", "round", "round >= 1"), check("quotes", "cell", "(option_id IS NULL) = (criterion_id IS NULL)"),
        check("quotes", "handle", one_of("handle", EVIDENCE_HANDLE_VALUES)), check("quotes", "outcome", one_of("outcome", OUTCOME_VALUES)))
    op.create_index("ix_quotes_run_id", "quotes", ["run_id"])
    op.create_table(
        "decisions", required("run_id", text(96)), required("version", sa.Integer()), required("spec_id", text(64)), required("spec_hash", text(64)),
        required("rule_version", text(32)), required("status", text(32)), optional("recommended_option_id", text(8)), optional("agreement", text(8)),
        required("readiness", text(32)), required("board_sha256", text(64)), required("record_sha256", text(64)), required("record", text()),
        required("computed_from_step_ids", sa.JSON()), required("created_at", sa.DateTime(timezone=True)),
        sa.PrimaryKeyConstraint("run_id", "version", name="pk_decisions"), sa.ForeignKeyConstraint(["run_id"], ["frames.run_id"], name="fk_decisions_frame"),
        sa.ForeignKeyConstraint(["run_id", "recommended_option_id"], ["frame_options.run_id", "frame_options.option_id"], name="fk_decisions_option"),
        sa.ForeignKeyConstraint(["spec_id", "spec_hash"], ["protocol_specs.spec_id", "protocol_specs.spec_hash"], name="fk_decisions_spec"),
        check("decisions", "version", "version >= 1"), check("decisions", "rule_version", one_of("rule_version", RULE_VALUES)),
        check("decisions", "status", one_of("status", STATUS_VALUES)), check("decisions", "readiness", one_of("readiness", READINESS_VALUES)),
        check("decisions", "recommended", "(status IN ('consensus', 'majority')) = (recommended_option_id IS NOT NULL)"),
        check("decisions", "agreement", "(agreement IS NULL) = (recommended_option_id IS NULL)"),
        check("decisions", "board_sha256", "length(board_sha256) = 64"), check("decisions", "record_sha256", "length(record_sha256) = 64"))


def downgrade():
    op.drop_index("ix_quotes_run_id", table_name="quotes")
    for table in TABLES:
        op.drop_table(table)
    op.drop_index("uq_step_contribution", table_name="steps")
    for column in ("peer_order_seed", "packet_sha256", "contract_version"):
        op.drop_column("steps", column)
