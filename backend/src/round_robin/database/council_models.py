"""The Council's typed tables (IMPROVEMENT_PLAN 3.3; migration b2bdcb365cfd).

A council run's rows hang off its frame: ``frames`` holds at most one row for a run, and each other table but
``protocol_specs`` reaches that row through foreign keys. On PostgreSQL, and on SQLite with its foreign keys on (as
database/session.py configure_database turns them on), the database itself refuses:

- a cell for an option or a criterion that is not one of its run's frame (composite foreign keys to ``frame_options``
  and ``frame_criteria``), and likewise a position's option, a decision's recommended option and a quote's cell;
- a cell, position or quote whose step is not a step of the same run, seat and round (a composite foreign key to
  ``steps`` (id, run_id, role_slot_id, round)), or whose seat is not a seat of the run;
- a lean ``p`` outside 0 to 1, and a value outside its list in each of the 19 columns that a CHECK constraint keeps in a
  list of words, such as ``cells.verdict``;
- a decision that recommends an option without a consensus or a majority, or the reverse, and one whose spec id and
  hash are not a stored spec's.

Each CHECK constraint is named ``ck_<table>_<rule>``. Before the database sees a value, each column's type
(database/columns.py) refuses one it does not take, when the value is bound and when it is assigned. The ``*_VALUES``
tuples hold the words of those lists, and the migration keeps its own copy. ``purge_council_rows`` deletes a set of
runs' rows in an order the foreign keys allow, and ``record_spec`` and ``stored_spec`` keep each spec's document under its
id.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import hashlib
import re

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, Index, PrimaryKeyConstraint, UniqueConstraint, delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from .columns import BigWhole, Code, Flag, Instant, InvalidRow, Json, Lean, Whole, Words, check_assignments
from .models import Base, utcnow

__all__ = ["ALTERNATIVE_VALUES", "CONTRACT_VALUES", "COUNCIL_MODELS", "CRITERION_VALUES", "DUTY_VALUES", "EVIDENCE_HANDLE_VALUES", "EVIDENCE_VALUES",
           "KIND_VALUES", "LIMIT_VALUES", "OPTION_VALUES", "OUTCOME_VALUES", "PARTY_VALUES", "PROTOCOL_VALUES", "READINESS_VALUES", "ROLE_VALUES",
           "RULE_VALUES", "SEAT_VALUES", "STATUS_VALUES", "VENDOR_VALUES", "VERDICT_VALUES", "CouncilCell", "CouncilDecision", "CouncilFrame",
           "CouncilFrameCriterion", "CouncilFrameOption", "CouncilPosition", "CouncilQuote", "CouncilSeat", "ProtocolSpecRow", "one_of",
           "purge_council_rows", "record_spec", "stored_spec"]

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
WORD = re.compile(r"[A-Za-z0-9_-]+")
#: The longest spec document (deliberation/spec.py MAX_DOCUMENT) and the longest decision record a row holds.
MAX_SPEC_DOCUMENT, MAX_RECORD = 16_384, 1_000_000


def one_of(column: str, values: tuple[str, ...]) -> str:
    """The SQL condition that ``column`` holds one of ``values``; InvalidRow unless ``values`` is of exactly the type tuple
    and holds at least one value, and ``column`` and each value are of exactly the type str and hold 1 to 64 ASCII letters,
    digits, hyphens and underscores."""
    words = (column, *values) if type(values) is tuple and values else ()
    if not words or not all(type(word) is str and len(word) <= 64 and WORD.fullmatch(word) for word in words):
        raise InvalidRow("A condition names a column and words of letters, digits, hyphens and underscores")
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


def _check(table: str, name: str, condition: str) -> CheckConstraint:
    return CheckConstraint(condition, name=f"ck_{table}_{name}")


def _to_step(table: str) -> ForeignKeyConstraint:
    return ForeignKeyConstraint(["step_id", "run_id", "seat_id", "round"], ["steps.id", "steps.run_id", "steps.role_slot_id", "steps.round"],
                                name=f"fk_{table}_step")


def _sha256(table: str, column: str) -> CheckConstraint:
    return _check(table, column, f"length({column}) = 64")


class ProtocolSpecRow(Base):
    """A spec's document, stored once under its id (deliberation/spec.py)."""

    __tablename__ = "protocol_specs"
    __table_args__ = (PrimaryKeyConstraint("spec_id", name="pk_protocol_specs"),
                      UniqueConstraint("spec_id", "spec_hash", name="uq_protocol_specs_pin"),
                      UniqueConstraint("spec_hash", name="uq_protocol_specs_hash"),
                      _check("protocol_specs", "protocol_version", one_of("protocol_version", PROTOCOL_VALUES)),
                      _sha256("protocol_specs", "spec_hash"))
    spec_id: Mapped[str] = mapped_column(Code(64))
    spec_hash: Mapped[str] = mapped_column(Code(64))
    protocol_version: Mapped[str] = mapped_column(Code(32))
    body: Mapped[str] = mapped_column(Words(MAX_SPEC_DOCUMENT))
    created_at: Mapped[datetime] = mapped_column(Instant(), default=utcnow)


class CouncilFrame(Base):
    __tablename__ = "frames"
    __table_args__ = (PrimaryKeyConstraint("run_id", name="pk_frames"),
                      ForeignKeyConstraint(["run_id"], ["runs.id"], name="fk_frames_run"),
                      _check("frames", "kind", one_of("kind", KIND_VALUES)),
                      _check("frames", "currency", "currency IS NULL OR length(currency) = 3"),
                      _check("frames", "horizon_months", "horizon_months IS NULL OR horizon_months BETWEEN 1 AND 120"))
    run_id: Mapped[str] = mapped_column(Code(96))
    kind: Mapped[str] = mapped_column(Code(16))
    question: Mapped[str] = mapped_column(Words(4000))
    timezone: Mapped[str] = mapped_column(Code(64))
    currency: Mapped[str | None] = mapped_column(Code(3), nullable=True)
    horizon_months: Mapped[int | None] = mapped_column(Whole(), nullable=True)
    facts: Mapped[list] = mapped_column(Json(list))
    unknowns: Mapped[list] = mapped_column(Json(list))


class CouncilFrameOption(Base):
    __tablename__ = "frame_options"
    __table_args__ = (PrimaryKeyConstraint("run_id", "option_id", name="pk_frame_options"),
                      ForeignKeyConstraint(["run_id"], ["frames.run_id"], name="fk_frame_options_frame"),
                      UniqueConstraint("run_id", "ordinal", name="uq_frame_options_ordinal"),
                      _check("frame_options", "option_id", one_of("option_id", OPTION_VALUES)),
                      _check("frame_options", "ordinal", "ordinal BETWEEN 1 AND 8"),
                      _check("frame_options", "role", one_of("role", ROLE_VALUES)))
    run_id: Mapped[str] = mapped_column(Code(96))
    option_id: Mapped[str] = mapped_column(Code(8))
    ordinal: Mapped[int] = mapped_column(Whole())
    label: Mapped[str] = mapped_column(Code(500))
    role: Mapped[str] = mapped_column(Code(16))
    quote_lines: Mapped[dict] = mapped_column(Json(dict))


class CouncilFrameCriterion(Base):
    __tablename__ = "frame_criteria"
    __table_args__ = (PrimaryKeyConstraint("run_id", "criterion_id", name="pk_frame_criteria"),
                      ForeignKeyConstraint(["run_id"], ["frames.run_id"], name="fk_frame_criteria_frame"),
                      UniqueConstraint("run_id", "rank", name="uq_frame_criteria_rank"),
                      _check("frame_criteria", "criterion_id", one_of("criterion_id", CRITERION_VALUES)),
                      _check("frame_criteria", "rank", "rank BETWEEN 1 AND 12"),
                      _check("frame_criteria", "limit_kind", "limit_kind IS NULL OR " + one_of("limit_kind", LIMIT_VALUES)),
                      _check("frame_criteria", "limit_value", "(limit_kind IS NULL) = (limit_value IS NULL)"))
    run_id: Mapped[str] = mapped_column(Code(96))
    criterion_id: Mapped[str] = mapped_column(Code(8))
    rank: Mapped[int] = mapped_column(Whole())
    label: Mapped[str] = mapped_column(Code(500))
    must_have: Mapped[bool] = mapped_column(Flag())
    limit_kind: Mapped[str | None] = mapped_column(Code(16), nullable=True)
    limit_value: Mapped[str | None] = mapped_column(Code(64), nullable=True)


class CouncilSeat(Base):
    __tablename__ = "seats"
    __table_args__ = (PrimaryKeyConstraint("run_id", "seat_id", name="pk_seats"),
                      ForeignKeyConstraint(["run_id"], ["frames.run_id"], name="fk_seats_frame"),
                      _check("seats", "seat_id", one_of("seat_id", SEAT_VALUES)),
                      _check("seats", "vendor", one_of("vendor", VENDOR_VALUES)),
                      _check("seats", "duty", one_of("duty", DUTY_VALUES)),
                      _check("seats", "assignment_seed", "assignment_seed >= 0"))
    run_id: Mapped[str] = mapped_column(Code(96))
    #: The seat's letter, which its cells', positions' and quotes' steps have as their role_slot_id.
    seat_id: Mapped[str] = mapped_column(Code(1))
    lens_id: Mapped[str] = mapped_column(Code(40))
    lens_version: Mapped[str] = mapped_column(Code(40))
    vendor: Mapped[str] = mapped_column(Code(32))
    model: Mapped[str] = mapped_column(Code(120))
    assignment_seed: Mapped[int] = mapped_column(BigWhole())
    duty: Mapped[str] = mapped_column(Code(16))


class CouncilCell(Base):
    """One seat's verdict on one option and criterion in one round, from the step that wrote it."""

    __tablename__ = "cells"
    __table_args__ = (PrimaryKeyConstraint("run_id", "seat_id", "round", "option_id", "criterion_id", name="pk_cells"),
                      ForeignKeyConstraint(["run_id", "seat_id"], ["seats.run_id", "seats.seat_id"], name="fk_cells_seat"),
                      ForeignKeyConstraint(["run_id", "option_id"], ["frame_options.run_id", "frame_options.option_id"], name="fk_cells_option"),
                      ForeignKeyConstraint(["run_id", "criterion_id"], ["frame_criteria.run_id", "frame_criteria.criterion_id"],
                                           name="fk_cells_criterion"),
                      _to_step("cells"),
                      _check("cells", "round", "round >= 1"),
                      _check("cells", "verdict", one_of("verdict", VERDICT_VALUES)),
                      _check("cells", "evidence", one_of("evidence", EVIDENCE_VALUES)),
                      _check("cells", "party", one_of("party", PARTY_VALUES)),
                      _check("cells", "evidence_party", "(evidence <> 'owner' OR party = 'owner') AND (evidence <> 'calculation' OR party = 'neutral')"))
    run_id: Mapped[str] = mapped_column(Code(96))
    seat_id: Mapped[str] = mapped_column(Code(1))
    round: Mapped[int] = mapped_column(Whole())
    option_id: Mapped[str] = mapped_column(Code(8))
    criterion_id: Mapped[str] = mapped_column(Code(8))
    step_id: Mapped[str] = mapped_column(Code(96))
    verdict: Mapped[str] = mapped_column(Code(16))
    evidence: Mapped[str] = mapped_column(Code(16))
    party: Mapped[str] = mapped_column(Code(16))
    reason: Mapped[str] = mapped_column(Words(2000, minimum=0))
    handles: Mapped[list] = mapped_column(Json(list))
    decisive: Mapped[bool] = mapped_column(Flag(), default=False)


class CouncilPosition(Base):
    """One alternative of one seat's ranking in one round: its rank and the seat's lean ``p`` (None without a lean).
    ``option_id`` is the alternative, or None for DEFER, which is not an option of the frame."""

    __tablename__ = "positions"
    __table_args__ = (PrimaryKeyConstraint("run_id", "seat_id", "round", "alternative", name="pk_positions"),
                      UniqueConstraint("run_id", "seat_id", "round", "rank", name="uq_positions_rank"),
                      ForeignKeyConstraint(["run_id", "seat_id"], ["seats.run_id", "seats.seat_id"], name="fk_positions_seat"),
                      ForeignKeyConstraint(["run_id", "option_id"], ["frame_options.run_id", "frame_options.option_id"], name="fk_positions_option"),
                      _to_step("positions"),
                      _check("positions", "round", "round >= 1"),
                      _check("positions", "alternative", one_of("alternative", ALTERNATIVE_VALUES)),
                      _check("positions", "option_id", "(alternative = 'DEFER' AND option_id IS NULL) OR "
                             "(alternative <> 'DEFER' AND option_id IS NOT NULL AND option_id = alternative)"),
                      _check("positions", "rank", "rank BETWEEN 1 AND 9"),
                      _check("positions", "p", "p IS NULL OR (p >= 0 AND p <= 1)"))
    run_id: Mapped[str] = mapped_column(Code(96))
    seat_id: Mapped[str] = mapped_column(Code(1))
    round: Mapped[int] = mapped_column(Whole())
    alternative: Mapped[str] = mapped_column(Code(8))
    option_id: Mapped[str | None] = mapped_column(Code(8), nullable=True)
    step_id: Mapped[str] = mapped_column(Code(96))
    rank: Mapped[int] = mapped_column(Whole())
    p: Mapped[Decimal | None] = mapped_column(Lean(), nullable=True)


class CouncilQuote(Base):
    """A quote a step's contribution gave from one evidence item, with the verifier's outcome (deliberation/quotes.py);
    ``option_id`` and ``criterion_id`` name the cell it backs, or are both None for a finding's quote."""

    __tablename__ = "quotes"
    __table_args__ = (PrimaryKeyConstraint("id", name="pk_quotes"),
                      _to_step("quotes"),
                      ForeignKeyConstraint(["run_id", "seat_id"], ["seats.run_id", "seats.seat_id"], name="fk_quotes_seat"),
                      ForeignKeyConstraint(["run_id", "seat_id", "round", "option_id", "criterion_id"],
                                           ["cells.run_id", "cells.seat_id", "cells.round", "cells.option_id", "cells.criterion_id"], name="fk_quotes_cell"),
                      Index("ix_quotes_run_id", "run_id"),
                      _check("quotes", "round", "round >= 1"),
                      _check("quotes", "cell", "(option_id IS NULL) = (criterion_id IS NULL)"),
                      _check("quotes", "handle", one_of("handle", EVIDENCE_HANDLE_VALUES)),
                      _check("quotes", "outcome", one_of("outcome", OUTCOME_VALUES)))
    id: Mapped[str] = mapped_column(Code(96))
    run_id: Mapped[str] = mapped_column(Code(96))
    seat_id: Mapped[str] = mapped_column(Code(1))
    round: Mapped[int] = mapped_column(Whole())
    step_id: Mapped[str] = mapped_column(Code(96))
    option_id: Mapped[str | None] = mapped_column(Code(8), nullable=True)
    criterion_id: Mapped[str | None] = mapped_column(Code(8), nullable=True)
    handle: Mapped[str] = mapped_column(Code(8))
    text: Mapped[str] = mapped_column(Words(2000))
    outcome: Mapped[str] = mapped_column(Code(16))


class CouncilDecision(Base):
    """A computed decision of a run (one for each ``version``), the spec it was computed under, and its record."""

    __tablename__ = "decisions"
    __table_args__ = (PrimaryKeyConstraint("run_id", "version", name="pk_decisions"),
                      ForeignKeyConstraint(["run_id"], ["frames.run_id"], name="fk_decisions_frame"),
                      ForeignKeyConstraint(["run_id", "recommended_option_id"], ["frame_options.run_id", "frame_options.option_id"],
                                           name="fk_decisions_option"),
                      ForeignKeyConstraint(["spec_id", "spec_hash"], ["protocol_specs.spec_id", "protocol_specs.spec_hash"], name="fk_decisions_spec"),
                      _check("decisions", "version", "version >= 1"),
                      _check("decisions", "rule_version", one_of("rule_version", RULE_VALUES)),
                      _check("decisions", "status", one_of("status", STATUS_VALUES)),
                      _check("decisions", "readiness", one_of("readiness", READINESS_VALUES)),
                      _check("decisions", "recommended", "(status IN ('consensus', 'majority')) = (recommended_option_id IS NOT NULL)"),
                      _check("decisions", "agreement", "(agreement IS NULL) = (recommended_option_id IS NULL)"),
                      _sha256("decisions", "board_sha256"),
                      _sha256("decisions", "record_sha256"))
    run_id: Mapped[str] = mapped_column(Code(96))
    version: Mapped[int] = mapped_column(Whole())
    spec_id: Mapped[str] = mapped_column(Code(64))
    spec_hash: Mapped[str] = mapped_column(Code(64))
    rule_version: Mapped[str] = mapped_column(Code(32))
    status: Mapped[str] = mapped_column(Code(32))
    recommended_option_id: Mapped[str | None] = mapped_column(Code(8), nullable=True)
    agreement: Mapped[str | None] = mapped_column(Code(8), nullable=True)
    readiness: Mapped[str] = mapped_column(Code(32))
    board_sha256: Mapped[str] = mapped_column(Code(64))
    record_sha256: Mapped[str] = mapped_column(Code(64))
    record: Mapped[str] = mapped_column(Words(MAX_RECORD))
    computed_from_step_ids: Mapped[list] = mapped_column(Json(list))
    created_at: Mapped[datetime] = mapped_column(Instant(), default=utcnow)


#: The council tables of a run, in an order the foreign keys allow rows to be deleted.
COUNCIL_MODELS = (CouncilQuote, CouncilPosition, CouncilCell, CouncilDecision, CouncilSeat, CouncilFrameCriterion, CouncilFrameOption, CouncilFrame)
for _model in (*COUNCIL_MODELS, ProtocolSpecRow):
    check_assignments(_model)


def purge_council_rows(session, run_ids: list[str]) -> None:
    """Delete every council row of the runs ``run_ids`` names, a list of run ids; the stored specs stay, as no run owns one.
    InvalidRow when ``run_ids`` is not a list of str, of exactly those types."""
    if type(run_ids) is not list or not all(type(run_id) is str for run_id in run_ids):
        raise InvalidRow("purge_council_rows() takes a list of run ids")
    for model in COUNCIL_MODELS:
        session.execute(delete(model).where(model.run_id.in_(run_ids)))


def record_spec(session, spec) -> ProtocolSpecRow:
    """Store a spec's document under its id, once: the row stored for its id when it holds the same hash,
    document and protocol version; SpecError when the stored row holds others, or when ``spec`` is not of exactly the type
    ProtocolSpec or does not hold a spec's document. The insert runs in a savepoint, so a row another transaction stored
    first is read and compared instead."""
    from round_robin.deliberation.spec import ProtocolSpec, SpecError
    document = getattr(spec, "document", None) if type(spec) is ProtocolSpec else None
    if type(document) is not str:
        raise SpecError("record_spec() stores a ProtocolSpec")
    # The spec its document gives (SpecError when it gives none), so the row holds what the document states.
    spec = ProtocolSpec(document)
    row = session.get(ProtocolSpecRow, spec.spec_id, populate_existing=True)
    if row is None:
        try:
            with session.begin_nested():
                session.add(ProtocolSpecRow(spec_id=spec.spec_id, spec_hash=spec.spec_hash, protocol_version=spec.protocol_version, body=spec.document))
        except IntegrityError:
            pass
        row = session.get(ProtocolSpecRow, spec.spec_id, populate_existing=True)
    if row is None or (row.spec_hash, row.body, row.protocol_version) != (spec.spec_hash, spec.document, spec.protocol_version):
        raise SpecError(f"Spec {spec.spec_id} is stored with another document; a changed spec is a new spec")
    return row


def stored_spec(session, spec_id: str):
    """The spec stored under ``spec_id``, built again from its stored document; SpecError when none is stored, or the stored
    document does not hash to the stored hash or is not a valid spec of that id and protocol version."""
    from round_robin.deliberation.spec import MAX_SPEC_ID, SPEC_ID, ProtocolSpec, SpecError
    valid = type(spec_id) is str and len(spec_id) <= MAX_SPEC_ID and SPEC_ID.fullmatch(spec_id) is not None
    row = session.get(ProtocolSpecRow, spec_id) if valid else None
    if row is None:
        raise SpecError("No spec is stored under that id")
    if type(row.body) is not str or not row.body.isascii() or hashlib.sha256(row.body.encode("ascii")).hexdigest() != row.spec_hash:
        raise SpecError(f"Spec {spec_id}'s stored document does not hash to its stored hash")
    spec = ProtocolSpec(row.body)
    if spec.spec_id != row.spec_id or spec.protocol_version != row.protocol_version:
        raise SpecError(f"Spec {spec_id}'s stored document names another id or protocol version")
    return spec
