"""Builders for the Council's tables (database/council_models.py) on SQLite and PostgreSQL. Not a test module: the tests
import it, and it imports no test module but simulator_support.py (IMPROVEMENT_PLAN 3.7, rule 4).

``factory(url, schema)`` gives a session factory over a database whose tables come from the ORM metadata (``metadata``),
from the migrations (``migrated``) or are already there (``existing``), with SQLite's foreign keys on as the product turns
them on. ``seed(session, ...)`` stores a council run as a writer would: its legacy owner, meeting, preflight, run and one
opening step for each seat, then its frame, seats, cells, positions, quotes, the stored spec and a decision.

``named_constraints(metadata)`` gives each constraint and unique index of the council tables, and of ``steps`` each
CHECK constraint of its council columns and each unique index that a council table's foreign key names, by name.
``CONSTRAINTS`` holds, under the name of each of them but the two ``FK_TARGETS``, changes to a seeded run that break it,
and ``ACCEPTED`` holds, under the name of each CHECK constraint, changes that store a row it allows at its edges, with
what that row holds. ``outcome`` applies one change and always rolls it back. ``without(name)`` is a copy of the ORM
metadata without one constraint, and ``sqlite_factory`` builds a SQLite database from a metadata, with or without its
foreign keys on. ``WORD_LISTS`` holds, under the name of each CHECK constraint that keeps a column in a list of words,
the column and the words of the module that defines them, and ``word_lists`` reads such lists from CHECK constraints'
SQL. ``schema(url, tables)`` is what an inspector reports of a database's tables; ``SAVED_ROWS`` are legacy rows a
migration test saves before it upgrades; ``migration()`` loads the migration's module. ``hostile_problems`` sweeps the
shared hostile table over each new column.

``CHECKS`` holds each CHECK constraint with its table, the columns its SQL names and an oracle of its rule, which takes
the rule's words and bounds from the module that defines them where one does and is written from neither the
constraint's SQL nor database/council_models.py, and ``DOMAINS`` the values each of those columns is tried with.
``groups()`` joins the CHECK constraints of a table that share a column. ``seed_full`` stores a run of ``FULL_FRAME``, a
frame with every option and criterion, and a run whose frame has no other council row. ``check_row`` writes one group's
values to a probe row in a transaction it rolls back, and requires the row to be refused exactly when an oracle says it
breaks a rule, and then for a rule it breaks; ``check_problems`` does so for each combination of each group's values,
and requires each CHECK constraint but those of IMPLIED to be the only one that some combination breaks.
``check_declaration_problems`` holds CHECKS and DOMAINS to the constraints' SQL. ``check_sql`` generates each CHECK
constraint's SQL from the constants of the modules that define its rule, ``offline_upgrade`` is the SQL that alembic's
offline mode writes for the migration, and ``drawn_rows`` draws rows for a Hypothesis property. ``classes`` are what
check_assignments is tried with, and ``mapped`` tells the mapped classes of Base among them.
"""

from __future__ import annotations

import ast
import dataclasses
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
import functools
import hashlib
import importlib.util
import io
import itertools
import json
from pathlib import Path
import re
import string
import typing

from alembic import command
from hypothesis import strategies as st
from sqlalchemy import CheckConstraint, Column, Integer, MetaData, create_engine, delete, event, func, inspect, select, update
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from backend.tests.council.simulator_support import GOLDEN_MEETINGS, hostile_values
from round_robin.database import columns
from round_robin.database.council_models import (COUNCIL_MODELS, CouncilCell, CouncilDecision, CouncilFrame, CouncilFrameCriterion, CouncilFrameOption,
                                                 CouncilPosition, CouncilQuote, CouncilSeat, ProtocolSpecRow, record_spec)
from round_robin.database.models import Base, Meeting, Owner, PreflightRecord, Run, Step, utcnow
from round_robin.database.session import configure_database
from round_robin.deliberation import board, quotes as quote_check, schemas, spec as specs, vote
from round_robin.deliberation.decide import RULE_VERSION
from round_robin.domain import frame as frames
from round_robin.domain.frame import Budget, Criterion, Deadline, Frame, FrameOption, LeadTime
from round_robin.operations.recovery import alembic_config
from round_robin.providers.base import PROVIDERS
from round_robin.research import currencies
from round_robin.schemas.reports import Readiness

SPEC = specs.SPECS["council-quick-v1"]
LETTERS = ("A", "B", "C")
#: The migration's revision, the one before it, and what it adds.
REVISION, BEFORE = "b2bdcb365cfd", "6682d49e23b1"
MIGRATION = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "b2bdcb365cfd_council_tables_and_protocol_specs.py"
COUNCIL_TABLES = {"protocol_specs", "frames", "frame_options", "frame_criteria", "seats", "cells", "positions", "quotes", "decisions"}
COUNCIL_COLUMNS = {"contract_version", "packet_sha256", "peer_order_seed"}
TABLES = (*COUNCIL_MODELS, ProtocolSpecRow)
#: The rows ``seed`` stores for one run, by table.
SEEDED_COUNTS = {"quotes": 6, "positions": 12, "cells": 9, "decisions": 1, "seats": 3, "frame_criteria": 1, "frame_options": 3, "frames": 1,
                 "protocol_specs": 1}


def migration():
    """The migration's module, loaded from its file."""
    found = importlib.util.spec_from_file_location("council_tables_migration", MIGRATION)
    module = importlib.util.module_from_spec(found)
    found.loader.exec_module(module)
    return module


def factory(url: str, schema: str) -> sessionmaker:
    """A session factory over ``url``, whose tables come from the ORM metadata or the migrations, or are already there."""
    assert schema in ("metadata", "migrated", "existing")
    if schema == "migrated":
        command.upgrade(alembic_config(url), "head")
    engine, made = configure_database(url)
    if schema == "metadata":
        import round_robin.database.claim_models, round_robin.database.visual_models  # noqa: E401, F401 - every table, as the app has them
        Base.metadata.create_all(engine)
    return made


def _limit(limit) -> tuple[str | None, str | None]:
    if isinstance(limit, Budget):
        return "budget", limit.amount
    if isinstance(limit, Deadline):
        return "deadline", limit.on.isoformat()
    if isinstance(limit, LeadTime):
        return "lead_time", str(limit.days)
    return None, None


def frame_rows(run_id: str, frame: Frame) -> list:
    """The rows of a run's frame: the frame, its options in order and its criteria."""
    facts = [{"id": item.id, "text": item.text, "origin": item.origin, "party": item.party, "source": item.source} for item in frame.facts]
    unknowns = [{"id": item.id, "text": item.text, "decisive": item.decisive, "option": item.option, "criterion": item.criterion} for item in frame.unknowns]
    rows = [CouncilFrame(run_id=run_id, kind=frame.kind, question=frame.question, timezone=frame.timezone, currency=frame.currency,
                         horizon_months=frame.horizon_months, facts=facts, unknowns=unknowns)]
    for ordinal, option in enumerate(frame.options, 1):
        lines = {name: [line.model_dump(mode="json") for line in getattr(option, name)] for name in ("cost_lines", "tax_rates", "exchange_rates")}
        rows.append(CouncilFrameOption(run_id=run_id, option_id=option.id, ordinal=ordinal, label=option.label, role=option.role, quote_lines=lines))
    for item in frame.criteria:
        kind, value = _limit(item.limit)
        rows.append(CouncilFrameCriterion(run_id=run_id, criterion_id=item.id, rank=item.rank, label=item.label, must_have=item.must_have,
                                          limit_kind=kind, limit_value=value))
    return rows


def legacy_run(session: Session, run_id: str, *, configuration: dict | None = None, owner: str | None = None) -> Run:
    """A run row and the rows it needs: an owner, a meeting and a preflight; its configuration pins the spec."""
    owner, meeting, preflight = owner or f"owner_{run_id}", f"meeting_{run_id}", f"preflight_{run_id}"
    if session.get(Owner, owner) is None:
        session.add(Owner(id=owner))
        session.flush()
    session.add(Meeting(id=meeting, owner_id=owner, title="Council schema"))
    session.flush()
    session.add(PreflightRecord(id=preflight, meeting_id=meeting, owner_id=owner, draft_revision=1, draft_hash="0" * 64, configuration_hash="0" * 64,
                                payload={}, expires_at=utcnow() + timedelta(minutes=10)))
    session.flush()
    run = Run(id=run_id, meeting_id=meeting, owner_id=owner, preflight_id=preflight, input_snapshot={},
              configuration={"mode": "simulated", **SPEC.pin} if configuration is None else configuration,
              initial_admission_expires_at=utcnow() + timedelta(minutes=30))
    session.add(run)
    session.flush()
    return run


def step_id(run_id: str, letter: str) -> str:
    return f"step_{run_id}_{letter}"


@dataclass(frozen=True)
class Seeded:
    run_id: str
    frame: Frame


def seed(session: Session, run_id: str = "run_council_a", frame: Frame | None = None, *, owner: str | None = None) -> Seeded:
    """A complete council run: every row each table holds for one meeting of three seats, one round of openings."""
    frame = frame or GOLDEN_MEETINGS[0][1]
    legacy_run(session, run_id, owner=owner)
    for letter in LETTERS:
        session.add(Step(id=step_id(run_id, letter), run_id=run_id, stage="opening", round=1, stage_iteration=0, role_slot_id=letter, provider="openai",
                         contract_version="rr_opening_v1", packet_sha256=hashlib.sha256(letter.encode()).hexdigest(), peer_order_seed=7))
    session.add_all(frame_rows(run_id, frame))
    session.flush()
    for index, letter in enumerate(LETTERS):
        session.add(CouncilSeat(run_id=run_id, seat_id=letter, lens_id="neutral", lens_version="neutral-v1", vendor=("openai", "anthropic", "google")[index],
                                model="simulated-model", assignment_seed=11, duty="seat"))
    session.flush()
    first = frame.option_ids[0]
    for letter in LETTERS:
        for option in frame.option_ids:
            for criterion in frame.criterion_ids:
                session.add(CouncilCell(run_id=run_id, seat_id=letter, round=1, option_id=option, criterion_id=criterion, step_id=step_id(run_id, letter),
                                        verdict="pass", evidence="verified", party=option, reason="The quote says so.", handles=["E1"], decisive=False))
        lean = {alternative: Decimal("0.0000") for alternative in frame.alternatives} | {first: Decimal("1.0000")}
        for rank, alternative in enumerate(frame.alternatives, 1):
            session.add(CouncilPosition(run_id=run_id, seat_id=letter, round=1, alternative=alternative, option_id=None if alternative == "DEFER" else alternative,
                                        step_id=step_id(run_id, letter), rank=rank, p=lean[alternative]))
    session.flush()
    for letter in LETTERS:
        session.add(CouncilQuote(id=f"quote_{run_id}_{letter}", run_id=run_id, seat_id=letter, round=1, step_id=step_id(run_id, letter), option_id=first,
                                 criterion_id=frame.criterion_ids[0], handle="E1", text="Supplier A quotes the printer.", outcome="verified"))
        session.add(CouncilQuote(id=f"finding_{run_id}_{letter}", run_id=run_id, seat_id=letter, round=1, step_id=step_id(run_id, letter), option_id=None,
                                 criterion_id=None, handle="E2", text="Another passage of the pack.", outcome="mismatch"))
    record_spec(session, SPEC)
    record = json.dumps({"status": "consensus", "recommended": first}, sort_keys=True)
    session.add(CouncilDecision(run_id=run_id, version=1, spec_id=SPEC.spec_id, spec_hash=SPEC.spec_hash, rule_version="board-decision-v2", status="consensus",
                                recommended_option_id=first, agreement="3-0", readiness="conditional", board_sha256="b" * 64,
                                record_sha256=hashlib.sha256(record.encode()).hexdigest(), record=record,
                                computed_from_step_ids=[step_id(run_id, letter) for letter in LETTERS]))
    session.flush()
    return Seeded(run_id, frame)


# --- changes to a seeded run ------------------------------------------------------------------------------------------


def _update(model, **values):
    """A change that sets ``values`` on the seeded run's rows of ``model`` (all of them)."""
    def change(session: Session, seeded: Seeded) -> None:
        session.execute(update(model).where(model.run_id == seeded.run_id).values(**values))
    return change


def _seat_a(model, **values):
    """A change that sets ``values`` on seat A's rows of ``model``."""
    def change(session: Session, seeded: Seeded) -> None:
        session.execute(update(model).where(model.run_id == seeded.run_id, model.seat_id == "A").values(**values))
    return change


def _seat_a_step(**values):
    def change(session: Session, seeded: Seeded) -> None:
        session.execute(update(Step).where(Step.id == step_id(seeded.run_id, "A")).values(**values))
    return change


def _one_position(**values):
    """A change that sets ``values`` on seat A's position for DEFER alone."""
    def change(session: Session, seeded: Seeded) -> None:
        session.execute(update(CouncilPosition).where(CouncilPosition.run_id == seeded.run_id, CouncilPosition.seat_id == "A",
                                                      CouncilPosition.alternative == "DEFER").values(**values))
    return change


def _one_option(**values):
    """A change that sets ``values`` on the frame's first option alone."""
    def change(session: Session, seeded: Seeded) -> None:
        session.execute(update(CouncilFrameOption).where(CouncilFrameOption.run_id == seeded.run_id,
                                                         CouncilFrameOption.option_id == seeded.frame.option_ids[0]).values(**values))
    return change


def _added(make):
    """A change that adds the row ``make(seeded)`` gives."""
    def change(session: Session, seeded: Seeded) -> None:
        session.add(make(seeded))
    return change


def _first_cell(session: Session, seeded: Seeded) -> CouncilCell:
    return session.scalars(select(CouncilCell).where(CouncilCell.run_id == seeded.run_id).order_by(CouncilCell.seat_id, CouncilCell.option_id)).first()


def _insert_cell(**values):
    def change(session: Session, seeded: Seeded) -> None:
        cell = _first_cell(session, seeded)
        fields = {name: getattr(cell, name) for name in ("run_id", "seat_id", "round", "option_id", "criterion_id", "step_id", "verdict", "evidence", "party",
                                                          "reason", "handles", "decisive")}
        session.add(CouncilCell(**{**fields, **values}))
    return change


def _first_cell_holds(**values):
    """A change that sets ``values`` on the seeded run's first cell alone."""
    def change(session: Session, seeded: Seeded) -> None:
        cell = _first_cell(session, seeded)
        session.execute(update(CouncilCell).where(*(getattr(CouncilCell, name) == getattr(cell, name) for name in
                                                    ("run_id", "seat_id", "round", "option_id", "criterion_id"))).values(**values))
    return change


def _other_run_option(session: Session, seeded: Seeded) -> None:
    # A second run whose frame has an option, O4, that the seeded run's frame does not.
    other = next(frame for _, frame, _ in GOLDEN_MEETINGS if "O4" in frame.option_ids)
    assert "O4" not in seeded.frame.option_ids
    legacy_run(session, "run_council_other")
    session.add_all(frame_rows("run_council_other", other))
    session.flush()
    _insert_cell(option_id="O4")(session, seeded)


def _quote_of_another_seats_cell(session: Session, seeded: Seeded) -> None:
    # Seat A's cells of the second option are gone, while seats B and C keep theirs: A's quote may not name that cell.
    second = seeded.frame.option_ids[1]
    session.execute(delete(CouncilCell).where(CouncilCell.run_id == seeded.run_id, CouncilCell.seat_id == "A", CouncilCell.option_id == second))
    session.execute(update(CouncilQuote).where(CouncilQuote.id == f"quote_{seeded.run_id}_A").values(option_id=second))


def _drop_quotes_then(change):
    def wrapped(session: Session, seeded: Seeded) -> None:
        session.execute(delete(CouncilQuote).where(CouncilQuote.run_id == seeded.run_id))
        change(session, seeded)
    return wrapped


def _step(session: Session, seeded: Seeded, letter: str, round: int) -> str:
    """A new opening step of the seeded run for seat ``letter`` in ``round``; its id."""
    identifier = f"step_{seeded.run_id}_{letter}_round_{round}"
    session.add(Step(id=identifier, run_id=seeded.run_id, stage="opening", round=round, stage_iteration=0, role_slot_id=letter, provider="openai"))
    session.flush()
    return identifier


def _cell_on_own_step(letter: str, round: int):
    """A change that adds a cell of seat ``letter`` in ``round``, from a new step of that seat and round."""
    def change(session: Session, seeded: Seeded) -> None:
        first, criterion = seeded.frame.option_ids[0], seeded.frame.criterion_ids[0]
        session.add(CouncilCell(run_id=seeded.run_id, seat_id=letter, round=round, option_id=first, criterion_id=criterion,
                                step_id=_step(session, seeded, letter, round), verdict="pass", evidence="verified", party=first, reason="", handles=["E1"]))
    return change


def _position_on_own_step(letter: str, round: int):
    def change(session: Session, seeded: Seeded) -> None:
        first = seeded.frame.option_ids[0]
        session.add(CouncilPosition(run_id=seeded.run_id, seat_id=letter, round=round, alternative=first, option_id=first,
                                    step_id=_step(session, seeded, letter, round), rank=1, p=None))
    return change


def _finding_on_own_step(letter: str, round: int):
    def change(session: Session, seeded: Seeded) -> None:
        session.add(CouncilQuote(id=f"finding_{seeded.run_id}_{letter}_round_{round}", run_id=seeded.run_id, seat_id=letter, round=round,
                                 step_id=_step(session, seeded, letter, round), option_id=None, criterion_id=None, handle="E1", text="A passage.",
                                 outcome="verified"))
    return change


def _on_another_runs_step(model):
    """A change that moves seat A's rows of ``model`` to the step of seat A, round 1, of another run."""
    def change(session: Session, seeded: Seeded) -> None:
        legacy_run(session, "run_council_other")
        session.add(Step(id="step_run_council_other_A", run_id="run_council_other", stage="opening", round=1, stage_iteration=0, role_slot_id="A",
                         provider="openai"))
        session.flush()
        _seat_a(model, step_id="step_run_council_other_A")(session, seeded)
    return change


def _bare(make):
    """A change that adds a run with no frame and the row ``make(run_id)`` gives for it."""
    def change(session: Session, seeded: Seeded) -> None:
        legacy_run(session, "run_council_bare")
        session.add(make("run_council_bare"))
    return change


def _spec_row(spec_id: str, spec_hash: str):
    return _added(lambda seeded: ProtocolSpecRow(spec_id=spec_id, spec_hash=spec_hash, protocol_version="council-v1", body="{}"))


def _split_decision(run_id: str, version: int = 1) -> CouncilDecision:
    return CouncilDecision(run_id=run_id, version=version, spec_id=SPEC.spec_id, spec_hash=SPEC.spec_hash, rule_version="board-decision-v2", status="split",
                           recommended_option_id=None, agreement=None, readiness="conditional", board_sha256="b" * 64, record_sha256="r" * 64, record="{}",
                           computed_from_step_ids=[])


def _option(run_id: str, option_id: str = "O1", ordinal: int = 1) -> CouncilFrameOption:
    return CouncilFrameOption(run_id=run_id, option_id=option_id, ordinal=ordinal, label="An option", role="candidate", quote_lines={})


def _criterion(run_id: str, criterion_id: str = "K1", rank: int = 1) -> CouncilFrameCriterion:
    return CouncilFrameCriterion(run_id=run_id, criterion_id=criterion_id, rank=rank, label="A criterion", must_have=False)


def _seat(run_id: str, seat_id: str = "A") -> CouncilSeat:
    return CouncilSeat(run_id=run_id, seat_id=seat_id, lens_id="neutral", lens_version="neutral-v1", vendor="openai", model="m", assignment_seed=0, duty="seat")


def _frame(run_id: str) -> CouncilFrame:
    return CouncilFrame(run_id=run_id, kind="choose_one", question="A question?", timezone="UTC", currency=None, horizon_months=None, facts=[], unknowns=[])


def _steps(**values):
    def change(session: Session, seeded: Seeded) -> None:
        session.execute(update(Step).where(Step.run_id == seeded.run_id).values(**values))
    return change


#: The parties an owner's evidence and a calculation must have, as deliberation/board.py Cell checks them.
PARTY_OF = {"owner": frames.OWNER, "calculation": frames.NEUTRAL}


def _cell_accepts(evidence: str, party: str) -> bool:
    try:
        board.Cell(seat="A", option="O1", criterion="K1", verdict="pass", handles=("E1",), evidence=evidence, party=party)
    except board.InvalidBoard:
        return False
    return True


def _pairs(accepted: bool) -> dict[str, tuple[str, str]]:
    """Each evidence and party pair of the cells' word lists that board.Cell accepts, or refuses, by a label."""
    return {f"evidence {evidence} of party {party}": (evidence, party) for evidence in board.EVIDENCE
            for party in (*schemas.FAMILIES["option"][0][:-1], frames.OWNER, frames.NEUTRAL, frames.UNBOUND) if _cell_accepts(evidence, party) is accepted}


#: For each named constraint of the council tables and of the council parts of steps, but FK_TARGETS: changes to a
#: seeded council run (``seed``) that break it. Tables without one of those constraints that is not a primary key accept
#: each of its changes, with SQLite's foreign keys on, but those under IMPLIED
#: (test_council_schema.py test_each_named_constraint_is_the_only_reason_its_writes_are_refused).
CONSTRAINTS: dict[str, dict[str, typing.Callable]] = {
    "pk_protocol_specs": {"council-quick-v1's id with another hash": _spec_row(SPEC.spec_id, "c" * 64)},
    "uq_protocol_specs_hash": {"another id with council-quick-v1's hash": _spec_row("council-other-v1", SPEC.spec_hash)},
    "ck_protocol_specs_protocol_version": {"a stored spec of protocol council-v2": lambda session, seeded: session.execute(
        update(ProtocolSpecRow).values(protocol_version="council-v2"))},
    "ck_protocol_specs_spec_hash": {"another id with a hash of 63 characters": _spec_row("council-other-v1", "a" * 63)},
    "pk_frames": {"a second frame for the run": _added(lambda seeded: _frame(seeded.run_id))},
    "fk_frames_run": {"a frame of a run that does not exist": _added(lambda seeded: _frame("run_council_missing"))},
    "ck_frames_kind": {"a frame of kind plan_review": _update(CouncilFrame, kind="plan_review")},
    "ck_frames_currency": {"a frame with a two-letter currency": _update(CouncilFrame, currency="US")},
    "ck_frames_horizon_months": {"a horizon of 121 months": _update(CouncilFrame, horizon_months=121), "a horizon of 0 months": _update(CouncilFrame, horizon_months=0)},
    "pk_frame_options": {"the first option again, at ordinal 8": _added(lambda seeded: _option(seeded.run_id, seeded.frame.option_ids[0], 8))},
    "fk_frame_options_frame": {"an option of a run with no frame": _bare(_option)},
    "uq_frame_options_ordinal": {"every option at ordinal 1": _update(CouncilFrameOption, ordinal=1)},
    "ck_frame_options_option_id": {"an option O9": _added(lambda seeded: _option(seeded.run_id, "O9", 8))},
    "ck_frame_options_ordinal": {"the first option at ordinal 9": _one_option(ordinal=9), "the first option at ordinal 0": _one_option(ordinal=0)},
    "ck_frame_options_role": {"options of role incumbent": _update(CouncilFrameOption, role="incumbent")},
    "pk_frame_criteria": {"the criterion again, at rank 12": _added(lambda seeded: _criterion(seeded.run_id, seeded.frame.criterion_ids[0], 12))},
    "fk_frame_criteria_frame": {"a criterion of a run with no frame": _bare(_criterion)},
    "uq_frame_criteria_rank": {"K12 at rank 1": _added(lambda seeded: _criterion(seeded.run_id, "K12", 1))},
    "ck_frame_criteria_criterion_id": {"a criterion K13": _added(lambda seeded: _criterion(seeded.run_id, "K13", 12))},
    "ck_frame_criteria_rank": {"the criterion at rank 13": _update(CouncilFrameCriterion, rank=13), "the criterion at rank 0": _update(CouncilFrameCriterion, rank=0)},
    "ck_frame_criteria_limit_kind": {"a limit of kind budgetish": _update(CouncilFrameCriterion, limit_kind="budgetish")},
    "ck_frame_criteria_limit_value": {"a limit without its value": _update(CouncilFrameCriterion, limit_value=None)},
    "pk_seats": {"seat A again": _added(lambda seeded: _seat(seeded.run_id))},
    "fk_seats_frame": {"a seat of a run with no frame": _bare(_seat)},
    "ck_seats_seat_id": {"a seat F": _added(lambda seeded: _seat(seeded.run_id, "F"))},
    "ck_seats_vendor": {"seats of vendor mistral": _update(CouncilSeat, vendor="mistral")},
    "ck_seats_duty": {"seats of duty chair": _update(CouncilSeat, duty="chair")},
    "ck_seats_assignment_seed": {"a seed of -1": _update(CouncilSeat, assignment_seed=-1)},
    "pk_cells": {"the first cell again": _insert_cell()},
    "fk_cells_seat": {"a cell of seat D, from a step of seat D": _cell_on_own_step("D", 1)},
    "fk_cells_option": {"a cell for O8, which the frame does not have": _insert_cell(option_id="O8"),
                        "a cell for O4, an option of another run's frame": _other_run_option},
    "fk_cells_criterion": {"a cell for K12, which the frame does not have": _insert_cell(criterion_id="K12")},
    "fk_cells_step": {"cells from seat B's step": _drop_quotes_then(_update(CouncilCell, step_id=step_id("run_council_a", "B"))),
                      "cells of round 2 from round-1 steps": _drop_quotes_then(_update(CouncilCell, round=2)),
                      "seat A's cells from another run's step": _on_another_runs_step(CouncilCell)},
    "ck_cells_round": {"a cell of round 0, from a step of round 0": _cell_on_own_step("A", 0)},
    "ck_cells_verdict": {"cells with verdict maybe": _update(CouncilCell, verdict="maybe")},
    "ck_cells_evidence": {"cells with evidence hearsay": _update(CouncilCell, evidence="hearsay")},
    "ck_cells_party": {"cells of party O9": _update(CouncilCell, party="O9")},
    "ck_cells_evidence_party": {"cells with the owner's evidence of their option's party": _update(CouncilCell, evidence="owner"),
                                "cells with a calculation of their option's party": _update(CouncilCell, evidence="calculation"),
                                **{label: _first_cell_holds(evidence=evidence, party=party) for label, (evidence, party) in _pairs(accepted=False).items()}},
    "pk_positions": {"seat A's first option again, at rank 9": _added(lambda seeded: CouncilPosition(
        run_id=seeded.run_id, seat_id="A", round=1, alternative=seeded.frame.option_ids[0], option_id=seeded.frame.option_ids[0],
        step_id=step_id(seeded.run_id, "A"), rank=9, p=None))},
    "uq_positions_rank": {"each seat's O2 at rank 1": lambda session, seeded: session.execute(
        update(CouncilPosition).where(CouncilPosition.run_id == seeded.run_id, CouncilPosition.alternative == "O2").values(rank=1))},
    "fk_positions_seat": {"a position of seat D, from a step of seat D": _position_on_own_step("D", 1)},
    "fk_positions_option": {"positions for O8, which the frame does not have": lambda session, seeded: session.execute(
        update(CouncilPosition).where(CouncilPosition.run_id == seeded.run_id, CouncilPosition.alternative == "DEFER").values(alternative="O8", option_id="O8"))},
    "fk_positions_step": {"seat A's positions from seat B's step": _seat_a(CouncilPosition, step_id=step_id("run_council_a", "B")),
                          "seat A's positions from another run's step": _on_another_runs_step(CouncilPosition)},
    "ck_positions_round": {"a position of round 0, from a step of round 0": _position_on_own_step("A", 0)},
    "ck_positions_alternative": {"seat A's DEFER position as alternative O9 with option O9": _one_position(alternative="O9", option_id="O9")},
    "ck_positions_option_id": {"positions for O1 with option O2": lambda session, seeded: session.execute(
        update(CouncilPosition).where(CouncilPosition.run_id == seeded.run_id, CouncilPosition.alternative == "O1").values(option_id="O2")),
        "positions for O1 with no option": lambda session, seeded: session.execute(
        update(CouncilPosition).where(CouncilPosition.run_id == seeded.run_id, CouncilPosition.alternative == "O1").values(option_id=None)),
        "positions for DEFER with option O1": lambda session, seeded: session.execute(
        update(CouncilPosition).where(CouncilPosition.run_id == seeded.run_id, CouncilPosition.alternative == "DEFER").values(option_id="O1"))},
    "ck_positions_rank": {"seat A's DEFER position at rank 10": _one_position(rank=10), "seat A's DEFER position at rank 0": _one_position(rank=0)},
    "ck_positions_p": {"a lean of 1.2": _update(CouncilPosition, p=Decimal("1.2000")), "a lean of 1.0001": _update(CouncilPosition, p=Decimal("1.0001")),
                       "a lean of -0.0001": _update(CouncilPosition, p=Decimal("-0.0001"))},
    "pk_quotes": {"a finding with seat A's quote's id": _added(lambda seeded: CouncilQuote(
        id=f"quote_{seeded.run_id}_A", run_id=seeded.run_id, seat_id="A", round=1, step_id=step_id(seeded.run_id, "A"), option_id=None, criterion_id=None,
        handle="E1", text="A passage.", outcome="verified"))},
    "fk_quotes_step": {"seat A's quotes from seat B's step": _seat_a(CouncilQuote, step_id=step_id("run_council_a", "B")),
                       "seat A's quotes from another run's step": _on_another_runs_step(CouncilQuote)},
    "fk_quotes_seat": {"a finding of seat D, from a step of seat D": _finding_on_own_step("D", 1)},
    "fk_quotes_cell": {"seat A's quote for a cell only seats B and C wrote": _quote_of_another_seats_cell},
    "ck_quotes_round": {"a finding of round 0, from a step of round 0": _finding_on_own_step("A", 0)},
    "ck_quotes_cell": {"a finding naming an option and no criterion": lambda session, seeded: session.execute(
        update(CouncilQuote).where(CouncilQuote.id == f"finding_{seeded.run_id}_A").values(option_id="O1"))},
    "ck_quotes_handle": {"quotes of handle E151": _update(CouncilQuote, handle="E151")},
    "ck_quotes_outcome": {"quotes with outcome plausible": _update(CouncilQuote, outcome="plausible")},
    "pk_decisions": {"version 1 again": _added(lambda seeded: _split_decision(seeded.run_id))},
    "fk_decisions_frame": {"a split decision of a run with no frame": _bare(_split_decision)},
    "fk_decisions_option": {"a recommendation of O8, which the frame does not have": _update(CouncilDecision, recommended_option_id="O8")},
    "fk_decisions_spec": {"a decision of a spec that is not stored": _update(CouncilDecision, spec_id="council-quick-v9"),
                          "a decision whose spec hash is not its spec's": _update(CouncilDecision, spec_hash="0" * 64)},
    "ck_decisions_version": {"a decision of version 0": _update(CouncilDecision, version=0)},
    "ck_decisions_rule_version": {"a decision of rule board-decision-v3": _update(CouncilDecision, rule_version="board-decision-v3")},
    "ck_decisions_status": {"a decision of status landslide, recommending nothing": _update(CouncilDecision, status="landslide", recommended_option_id=None,
                                                                                             agreement=None)},
    "ck_decisions_readiness": {"a decision of readiness probably": _update(CouncilDecision, readiness="probably")},
    "ck_decisions_recommended": {"a split that recommends an option": _update(CouncilDecision, status="split"),
                                 "a consensus that recommends nothing": _update(CouncilDecision, recommended_option_id=None, agreement=None)},
    "ck_decisions_agreement": {"a split that recommends nothing, with an agreement": _update(CouncilDecision, status="split", recommended_option_id=None)},
    "ck_decisions_board_sha256": {"a board hash of 63 characters": _update(CouncilDecision, board_sha256="b" * 63)},
    "ck_decisions_record_sha256": {"a record hash of 63 characters": _update(CouncilDecision, record_sha256="r" * 63)},
    "ck_steps_contract_version": {"steps of contract rr_debate_v1": _steps(contract_version="rr_debate_v1")},
    "ck_steps_packet_sha256": {"packet hashes of 63 characters": _steps(packet_sha256="0" * 63)},
    "ck_steps_peer_order_seed": {"a peer-order seed of -1": _steps(peer_order_seed=-1)},
}
#: The unique keys that only give composite foreign keys their target: each holds its table's primary key, so no write
#: breaks one while the primary key holds.
FK_TARGETS = frozenset({"uq_protocol_specs_pin", "uq_step_contribution"})
#: The constraints that other constraints imply while foreign keys are on, with those constraints: each is the only one
#: that refuses its writes when SQLite's foreign keys are off.
IMPLIED = {"ck_positions_alternative": ("ck_positions_option_id", "fk_positions_option", "ck_frame_options_option_id")}


def named_constraints(metadata: MetaData = Base.metadata) -> dict[str, tuple[str, object]]:
    """Each constraint and unique index of the council tables, and of ``steps`` each CHECK constraint of its council
    columns and each unique index that a council table's foreign key names, by name (None for one with no name), with its
    table's name."""
    targets = {tuple(element.column.name for element in key.elements) for table in metadata.tables.values() if table.name in COUNCIL_TABLES
               for key in table.foreign_key_constraints if key.referred_table.name == "steps"}
    found: dict = {}
    for table in metadata.tables.values():
        if table.name in COUNCIL_TABLES:
            items = [*table.constraints, *(item for column in table.columns for item in column.constraints), *(index for index in table.indexes if index.unique)]
        elif table.name == "steps":
            items = [*(item for column in table.columns if column.name in COUNCIL_COLUMNS for item in column.constraints),
                     *(item for item in table.constraints if {column.name for column in item.columns} & COUNCIL_COLUMNS),
                     *(index for index in table.indexes if index.unique and tuple(column.name for column in index.columns) in targets)]
        else:
            continue
        for item in items:
            found.setdefault(item.name, (table.name, item))
    return found


def without(name: str) -> MetaData:
    """A copy of the ORM metadata, every table of it, with the constraint ``name`` taken out and nothing else changed."""
    copy = MetaData()
    for table in Base.metadata.sorted_tables:
        table.to_metadata(copy)
    table = copy.tables[named_constraints()[name][0]]
    for holder in (table.constraints, *(column.constraints for column in table.columns), table.indexes):
        for item in [item for item in holder if item.name == name]:
            holder.discard(item)
    assert set(named_constraints()) - set(named_constraints(copy)) == {name} and set(named_constraints(copy)) <= set(named_constraints())
    return copy


def sqlite_factory(url: str, metadata: MetaData, *, foreign_keys: bool = True) -> sessionmaker:
    """A session factory over a new SQLite database at ``url`` with the tables of ``metadata``; its foreign keys on, as
    database/session.py turns them on, or off, as a plain SQLite connection has them."""
    engine = create_engine(url)
    if foreign_keys:
        @event.listens_for(engine, "connect")
        def enable_foreign_keys(connection, _record):
            connection.execute("PRAGMA foreign_keys=ON")
    metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


class _Undo(Exception):
    """Rolls back a change the database took."""


def outcome(made: sessionmaker, run: Seeded, change) -> tuple[str, Exception | None]:
    """What applying ``change`` to the seeded run and flushing did: ``refused`` with the IntegrityError, ``accepted``, or
    what else it raised. The change is rolled back in each case."""
    with made() as session:
        try:
            with session.begin():
                change(session, run)
                session.flush()
                raise _Undo
        except IntegrityError as error:
            return "refused", error
        except _Undo:
            return "accepted", None
        except Exception as error:  # noqa: BLE001 - reported to the test
            return f"raised {type(error).__name__}: {str(error)[:120]}", error


# --- the words and the edges of the CHECK constraints ------------------------------------------------------------------

_OPTIONS = schemas.FAMILIES["option"][0][:-1]
#: For each CHECK constraint that keeps a column in a list of words: the column, and the words of the module that
#: defines them.
WORD_LISTS: dict[str, tuple[str, tuple[str, ...]]] = {
    "ck_protocol_specs_protocol_version": ("protocol_version", specs.PROTOCOL_VERSIONS), "ck_frames_kind": ("kind", frames.KINDS),
    "ck_frame_options_option_id": ("option_id", _OPTIONS), "ck_frame_options_role": ("role", frames.ROLES),
    "ck_frame_criteria_criterion_id": ("criterion_id", schemas.FAMILIES["criterion"][0]),
    "ck_frame_criteria_limit_kind": ("limit_kind", tuple(_limit(item)[0] for item in (Budget("1", "USD"), Deadline(date(2027, 1, 1)), LeadTime(3)))),
    "ck_seats_seat_id": ("seat_id", schemas.FAMILIES["seat"][0]), "ck_seats_vendor": ("vendor", PROVIDERS), "ck_seats_duty": ("duty", board.DUTIES),
    "ck_cells_verdict": ("verdict", board.VERDICTS), "ck_cells_evidence": ("evidence", board.EVIDENCE),
    "ck_cells_party": ("party", (*_OPTIONS, frames.OWNER, frames.NEUTRAL, frames.UNBOUND)),
    "ck_positions_alternative": ("alternative", schemas.FAMILIES["option"][0]), "ck_quotes_handle": ("handle", schemas.FAMILIES["evidence"][0]),
    "ck_quotes_outcome": ("outcome", quote_check.RESULTS), "ck_decisions_rule_version": ("rule_version", (RULE_VERSION,)),
    "ck_decisions_status": ("status", vote.STATUSES), "ck_decisions_readiness": ("readiness", typing.get_args(Readiness)),
    "ck_steps_contract_version": ("contract_version", schemas.CONTRACTS),
}
#: A CHECK constraint's SQL that keeps a column in a list of words, NULL allowed when it says so.
WORD_CHECK = re.compile(r"(?:(\w+) IS NULL OR )?(\w+) IN \(([^()]*)\)")


def word_lists(checks: dict[str, str]) -> dict[str, tuple[str, tuple[str, ...], bool]]:
    """Each of ``checks`` (SQL by name) that keeps a column in a list of words: the column, the words and whether NULL is
    allowed."""
    found = {}
    for name, sql in checks.items():
        match = WORD_CHECK.fullmatch(sql)
        if match and match.group(1) in (None, match.group(2)):
            found[name] = (match.group(2), ast.literal_eval(f"({match.group(3)},)"), match.group(1) is not None)
    return found


def _with_option(word: str):
    """A change that adds option ``word`` at ordinal 8, unless the frame has it, and seat A's position for it at rank 9."""
    def change(session: Session, seeded: Seeded) -> None:
        if word != frames.DEFER and word not in seeded.frame.option_ids:
            session.add(_option(seeded.run_id, word, 8))
            session.flush()
            session.add(CouncilPosition(run_id=seeded.run_id, seat_id="A", round=1, alternative=word, option_id=word, step_id=step_id(seeded.run_id, "A"),
                                        rank=9, p=None))
    return change


def _unless(word: str, held, make):
    """A change that adds the row ``make(seeded)`` gives, unless ``held(seeded)`` holds ``word``."""
    def change(session: Session, seeded: Seeded) -> None:
        if word not in held(seeded):
            session.add(make(seeded))
    return change


def _status(word: str):
    """A change to a decision of status ``word``, recommending the first option, with an agreement, for a consensus or a
    majority, and nothing otherwise."""
    def change(session: Session, seeded: Seeded) -> None:
        recommends = word in ("consensus", "majority")
        _update(CouncilDecision, status=word, recommended_option_id=seeded.frame.option_ids[0] if recommends else None,
                agreement="2-1" if recommends else None)(session, seeded)
    return change


#: For each CHECK constraint of WORD_LISTS, the change that stores a row holding a given word of its list.
_STORE_WORD = {
    "ck_protocol_specs_protocol_version": lambda word: lambda session, seeded: session.execute(update(ProtocolSpecRow).values(protocol_version=word)),
    "ck_frames_kind": lambda word: _update(CouncilFrame, kind=word),
    "ck_frame_options_option_id": lambda word: _unless(word, lambda seeded: seeded.frame.option_ids, lambda seeded: _option(seeded.run_id, word, 8)),
    "ck_frame_options_role": lambda word: _one_option(role=word),
    "ck_frame_criteria_criterion_id": lambda word: _unless(word, lambda seeded: seeded.frame.criterion_ids, lambda seeded: _criterion(seeded.run_id, word, 12)),
    "ck_frame_criteria_limit_kind": lambda word: _update(CouncilFrameCriterion, limit_kind=word, limit_value="1"),
    "ck_seats_seat_id": lambda word: _unless(word, lambda seeded: LETTERS, lambda seeded: _seat(seeded.run_id, word)),
    "ck_seats_vendor": lambda word: _seat_a(CouncilSeat, vendor=word), "ck_seats_duty": lambda word: _seat_a(CouncilSeat, duty=word),
    "ck_cells_verdict": lambda word: _update(CouncilCell, verdict=word),
    "ck_cells_evidence": lambda word: _update(CouncilCell, evidence=word, **({"party": PARTY_OF[word]} if word in PARTY_OF else {})),
    "ck_cells_party": lambda word: _update(CouncilCell, party=word), "ck_positions_alternative": _with_option,
    "ck_quotes_handle": lambda word: _update(CouncilQuote, handle=word), "ck_quotes_outcome": lambda word: _update(CouncilQuote, outcome=word),
    "ck_decisions_rule_version": lambda word: _update(CouncilDecision, rule_version=word), "ck_decisions_status": _status,
    "ck_decisions_readiness": lambda word: _update(CouncilDecision, readiness=word),
    "ck_steps_contract_version": lambda word: _seat_a_step(contract_version=word),
}
_HASH = "0" * 64
#: For each CHECK constraint of the council tables and of the council columns of steps: changes to a seeded run that
#: store a row the constraint allows at its edges (None where the seed stores it), each with column values that a row of
#: the constraint's table then holds. They include each word of each of WORD_LISTS, and each evidence and party pair of
#: the cells' words that board.Cell accepts.
ACCEPTED: dict[str, dict[str, tuple[typing.Callable | None, tuple[tuple[str, object], ...]]]] = {
    **{name: {word: (_STORE_WORD[name](word), ((column, word),)) for word in words} for name, (column, words) in WORD_LISTS.items()},
    "ck_cells_evidence_party": {label: (_first_cell_holds(evidence=evidence, party=party), (("evidence", evidence), ("party", party)))
                                for label, (evidence, party) in _pairs(accepted=True).items()},
    "ck_protocol_specs_spec_hash": {"a hash of 64 characters": (None, (("spec_hash", SPEC.spec_hash),))},
    "ck_frames_currency": {"USD": (None, (("currency", "USD"),)), "no currency": (_update(CouncilFrame, currency=None), (("currency", None),))},
    "ck_frames_horizon_months": {"1 month": (_update(CouncilFrame, horizon_months=1), (("horizon_months", 1),)),
                                 "120 months": (_update(CouncilFrame, horizon_months=120), (("horizon_months", 120),)),
                                 "no horizon": (_update(CouncilFrame, horizon_months=None), (("horizon_months", None),))},
    "ck_frame_options_ordinal": {"ordinal 1": (None, (("ordinal", 1),)), "ordinal 8": (_one_option(ordinal=8), (("ordinal", 8),))},
    "ck_frame_criteria_rank": {"rank 1": (None, (("rank", 1),)), "rank 12": (_update(CouncilFrameCriterion, rank=12), (("rank", 12),))},
    "ck_frame_criteria_limit_value": {"a limit with its value": (None, (("limit_kind", "budget"), ("limit_value", "2500"))),
                                      "no limit": (_update(CouncilFrameCriterion, limit_kind=None, limit_value=None), (("limit_kind", None), ("limit_value", None)))},
    "ck_seats_assignment_seed": {"a seed of 0": (_seat_a(CouncilSeat, assignment_seed=0), (("assignment_seed", 0),))},
    "ck_cells_round": {"round 1": (None, (("round", 1),))},
    "ck_positions_round": {"round 1": (None, (("round", 1),))},
    "ck_positions_option_id": {"DEFER with no option": (None, (("alternative", "DEFER"), ("option_id", None))),
                               "O1 with option O1": (None, (("alternative", "O1"), ("option_id", "O1")))},
    "ck_positions_rank": {"rank 1": (None, (("rank", 1),)), "rank 9": (_one_position(rank=9), (("rank", 9),))},
    "ck_positions_p": {"a lean of 0": (None, (("p", Decimal(0)),)), "a lean of 1": (None, (("p", Decimal(1)),)),
                       "no lean": (_one_position(p=None), (("p", None),))},
    "ck_quotes_round": {"round 1": (None, (("round", 1),))},
    "ck_quotes_cell": {"a finding, of no cell": (None, (("option_id", None), ("criterion_id", None))),
                       "a quote of a cell": (None, (("option_id", "O1"), ("criterion_id", "K1")))},
    "ck_decisions_version": {"version 1": (None, (("version", 1),))},
    "ck_decisions_recommended": {"a consensus that recommends O1": (None, (("status", "consensus"), ("recommended_option_id", "O1"))),
                                 "a split that recommends nothing": (_update(CouncilDecision, status="split", recommended_option_id=None, agreement=None),
                                                                     (("status", "split"), ("recommended_option_id", None)))},
    "ck_decisions_agreement": {"an agreement with its recommendation": (None, (("agreement", "3-0"), ("recommended_option_id", "O1"))),
                               "neither": (_update(CouncilDecision, status="split", recommended_option_id=None, agreement=None),
                                           (("agreement", None), ("recommended_option_id", None)))},
    "ck_decisions_board_sha256": {"a hash of 64 characters": (None, (("board_sha256", "b" * 64),))},
    "ck_decisions_record_sha256": {"a hash of 64 characters": (_update(CouncilDecision, record_sha256=_HASH), (("record_sha256", _HASH),))},
    "ck_steps_packet_sha256": {"a hash of 64 characters": (_seat_a_step(packet_sha256=_HASH), (("packet_sha256", _HASH),)),
                               "no hash": (_seat_a_step(packet_sha256=None), (("packet_sha256", None),))},
    "ck_steps_peer_order_seed": {"a seed of 0": (_seat_a_step(peer_order_seed=0), (("peer_order_seed", 0),)),
                                 "no seed": (_seat_a_step(peer_order_seed=None), (("peer_order_seed", None),))},
}
ACCEPTED["ck_steps_contract_version"]["no contract"] = (_seat_a_step(contract_version=None), (("contract_version", None),))


def accepted_problems(made: sessionmaker, run: Seeded) -> list[str]:
    """Each change of ACCEPTED that the database refuses, that raises, or after which no row of its constraint's table
    holds its values; each change is rolled back."""
    problems, tables = [], {name: Base.metadata.tables[table] for name, (table, _) in named_constraints().items() if name}
    for name, entries in ACCEPTED.items():
        table = tables[name]
        for label, (change, probe) in entries.items():
            held = None

            def stored(session: Session, seeded: Seeded) -> None:
                nonlocal held
                if change is not None:
                    change(session, seeded)
                    session.flush()
                held = session.scalar(select(func.count()).select_from(table).where(
                    *(table.c[column].is_(None) if value is None else table.c[column] == value for column, value in probe)))
            found, error = outcome(made, run, stored)
            if found != "accepted":
                problems.append(f"{name}: {label}: {found} {str(getattr(error, 'orig', error))[:100]}")
            elif not held:
                problems.append(f"{name}: {label}: no row holds {probe}")
    return problems


# --- what an inspector reports, and saved legacy rows -------------------------------------------------------------------


def schema(url: str, tables=None) -> dict:
    """What an inspector reports of each table of the database at ``url`` (``tables``, or all but alembic_version): its
    columns, sorted, with their types (and whether a type's date and time has a timezone, which the type's name does not
    show on PostgreSQL), nullability and defaults; its primary key; its unique constraints, foreign keys, indexes and CHECK
    constraints."""
    engine = create_engine(url, hide_parameters=True)
    try:
        inspector = inspect(engine)
        names = sorted(tables if tables is not None else (name for name in inspector.get_table_names() if name != "alembic_version"))
        found = {}
        for name in names:
            key = inspector.get_pk_constraint(name)
            found[name] = {
                "columns": sorted((item["name"], str(item["type"]), getattr(item["type"], "timezone", None), item["nullable"], str(item.get("default")))
                                  for item in inspector.get_columns(name)),
                "primary key": (key.get("name"), tuple(key["constrained_columns"])),
                "unique": sorted((item["name"] or "", tuple(item["column_names"])) for item in inspector.get_unique_constraints(name)),
                "foreign": sorted((item["name"] or "", tuple(item["constrained_columns"]), item["referred_table"], tuple(item["referred_columns"]))
                                  for item in inspector.get_foreign_keys(name)),
                "indexes": sorted((item["name"] or "", tuple(item["column_names"]), bool(item["unique"])) for item in inspector.get_indexes(name)),
                "checks": sorted((item["name"] or "", item["sqltext"]) for item in inspector.get_check_constraints(name))}
        return found
    finally:
        engine.dispose()


#: Legacy rows saved at the revision before the council one: an owner, a meeting, a preflight, a run and a step.
SAVED_ROWS = (
    "INSERT INTO owners (id, created_at) VALUES ('owner_saved', '2026-12-01 00:00:00')",
    "INSERT INTO meetings (id, owner_id, title, created_at, updated_at, execution_fence) VALUES ('meeting_saved', 'owner_saved', 'Saved', "
    "'2026-12-01 00:00:00', '2026-12-01 00:00:00', 0)",
    "INSERT INTO preflights (id, meeting_id, owner_id, draft_revision, draft_hash, configuration_hash, payload, created_at, expires_at) VALUES "
    "('preflight_saved', 'meeting_saved', 'owner_saved', 1, 'h', 'h', '{}', '2026-12-01 00:00:00', '2026-12-01 00:10:00')",
    "INSERT INTO runs (id, meeting_id, owner_id, preflight_id, status, stage, version, deployment_epoch, execution_fence, recovery_generation, "
    "input_snapshot, configuration, initial_admission_expires_at, active_seconds, event_sequence, report_version, created_at, updated_at) VALUES "
    "('run_saved', 'meeting_saved', 'owner_saved', 'preflight_saved', 'completed', 'publication', 1, 1, 0, 0, '{}', '{\"mode\": \"simulated\"}', "
    "'2026-12-01 00:30:00', 0, 0, 0, '2026-12-01 00:00:00', '2026-12-01 00:00:00')",
    "INSERT INTO steps (id, run_id, stage, round, stage_iteration, role_slot_id, provider, status, calls, infrastructure_claims, generation, "
    "result_json, created_at) VALUES ('step_saved', 'run_saved', 'proposal', 0, 0, 'proposal_openai', 'openai', 'succeeded', 1, 0, 0, "
    "'{\"output\": 1}', '2026-12-01 00:00:00')",
)
#: The tables SAVED_ROWS writes.
SAVED_TABLES = ("owners", "meetings", "preflights", "runs", "steps")


# --- the shared hostile table over each new column ----------------------------------------------------------------------


def counts(made: sessionmaker) -> dict[str, int]:
    with made() as session:
        return {model.__tablename__: session.scalar(select(func.count()).select_from(model)) for model in TABLES}


def rows(made: sessionmaker, model) -> list[dict]:
    key = [getattr(model, column.key) for column in model.__table__.primary_key.columns]
    with made() as session:
        return [{column.key: getattr(row, column.key) for column in model.__table__.columns} for row in session.scalars(select(model).order_by(*key))]


def new_columns() -> list:
    """Each column of the council tables, and the three council columns of steps, with its model."""
    found = [(model, column) for model in TABLES for column in model.__table__.columns]
    return found + [(Step, Step.__table__.columns[name]) for name in sorted(COUNCIL_COLUMNS)]


def stored_exactly(column, given, stored) -> bool:
    if given is None:
        return stored is None
    if isinstance(column.type, columns.Lean):
        return Decimal(given) == stored
    if isinstance(column.type, columns.Instant):
        return given == stored
    return type(stored) is type(given) and stored == given


def _assigned(session: Session, model, column, row, value, label: str) -> tuple[str, str | None]:
    """What assigning ``value`` and flushing did: ``stored`` or ``refused``, with the problem, if any."""
    original = getattr(row, column.key)
    try:
        with session.begin_nested():
            setattr(row, column.key, value)
        session.refresh(row)
        found = None if stored_exactly(column, value, getattr(row, column.key)) else f"stored {label} as {getattr(row, column.key)!r:.60}"
        with session.begin_nested():
            setattr(row, column.key, original)
        return "stored", found
    except (columns.InvalidRow, StatementError):
        return "refused", None
    except Exception as error:  # noqa: BLE001 - reported to the test
        return "raised", f"raised {type(error).__name__} for {label}"
    finally:
        session.expire(row)


def _bound(session: Session, model, column, key: dict, value, label: str) -> str | None:
    """What binding ``value`` to ``column`` of the row ``key`` names in a Core UPDATE did: None when the value is stored
    exactly, as a read of the row in the same savepoint shows, or the UPDATE raises StatementError; otherwise the problem.
    The UPDATE is rolled back."""
    found = None
    try:
        with session.begin_nested():
            session.execute(update(model).where(*(item == key[item] for item in key)).values({column.key: value}).execution_options(synchronize_session=False))
            where = [item == (value if item is column else key[item]) for item in key]
            stored = session.execute(select(column).where(*where)).scalar_one()
            if not stored_exactly(column, value, stored):
                found = f"stored {label} as {stored!r:.60} in a Core UPDATE"
            raise _Undo
    except (_Undo, StatementError):
        return found
    except Exception as error:  # noqa: BLE001 - reported to the test
        return f"raised {type(error).__name__} for {label} in a Core UPDATE"


def hostile_problems(made: sessionmaker) -> tuple[list[str], dict[str, int]]:
    """The shared hostile table assigned to each new column of a stored row, then flushed: each value is stored exactly,
    or the assignment raises InvalidRow, or the flush raises StatementError (IntegrityError and DataError are among its
    subclasses). Each value bound by a Core UPDATE is stored exactly, as a read of the row shows, or raises
    StatementError, but the value whose __class__ raises: SQLAlchemy's values() raises it while it builds the statement,
    before any column type sees it (the assignment check refuses it first). Gives each value that did otherwise, and how
    many assignments were stored and refused."""
    problems, tally = [], {"stored": 0, "refused": 0, "raised": 0}
    with made.begin() as session:
        for model, column in new_columns():
            row = session.scalars(select(model).limit(1)).first()
            key = {item: getattr(row, item.key) for item in model.__table__.primary_key.columns}
            session.expire(row)
            for label, value in hostile_values().items():
                result, found = _assigned(session, model, column, row, value, label)
                tally[result] += 1
                problems.extend(f"{model.__tablename__}.{column.name} {item}" for item in (found, None if label == "__class__ raises" else
                                                                                            _bound(session, model, column, key, value, label)) if item)
    return problems, tally


def plain_types_keep(engine) -> dict[str, object]:
    """What SQLAlchemy's own types store for the values that database/columns.py's types refuse, in a throwaway table."""
    import sqlalchemy as sa
    table = sa.Table("plain_types", sa.MetaData(), sa.Column("id", sa.Integer, primary_key=True), sa.Column("lean", sa.Numeric(5, 4)),
                     sa.Column("seed", sa.BigInteger), sa.Column("code", sa.String(3)))
    table.create(engine)
    found = {}
    for index, (name, column, value) in enumerate((("a NaN lean", "lean", Decimal("NaN")), ("a float seed", "seed", 1.5),
                                                   ("over-long text", "code", "ABCD"), ("a lone surrogate", "code", "A\ud800")), 1):
        try:
            with engine.begin() as connection:
                connection.execute(table.insert().values(id=index, **{column: value}))
                found[name] = connection.execute(sa.select(table.c[column]).where(table.c.id == index)).scalar_one()
        except Exception as error:  # noqa: BLE001 - what the database or the driver raised is the finding
            found[name] = type(error).__name__
    return found


# --- each CHECK constraint over every combination of its group's columns --------------------------------------------------

#: A frame with every option and criterion that an id list allows, the eighth option its baseline: each id of those
#: lists is one of its run's frame, so the composite foreign keys hold for each id that a probe row names.
FULL_FRAME = Frame(kind="choose_one", question="Which option?", timezone="UTC",
                   options=tuple(FrameOption(f"O{index}", f"Option {index}", "baseline" if index == frames.MAX_OPTIONS else "candidate")
                                 for index in range(1, frames.MAX_OPTIONS + 1)),
                   criteria=tuple(Criterion(f"K{index}", f"Criterion {index}", index) for index in range(1, frames.MAX_CRITERIA + 1)))
FULL_RUN, BARE_RUN = "run_council_full", "run_council_bare"
OPTIONS, CRITERIA, ALTERNATIVES = FULL_FRAME.option_ids, FULL_FRAME.criterion_ids, FULL_FRAME.alternatives
PARTIES = (*OPTIONS, frames.OWNER, frames.NEUTRAL, frames.UNBOUND)
#: The integers an integer column of a CHECK constraint is tried with, as far as its type takes them: both sides of each
#: number that a CHECK constraint of an integer column names, and the ends of a 32-bit and of a 64-bit signed integer.
INTEGERS = (-2**63, -2**31, -1, 0, 1, 2, 7, 8, 9, 10, 11, 12, 13, 119, 120, 121, 2**31 - 1, 2**63 - 1)
#: The leans positions.p is tried with: none, and both sides of 0 and of 1 at four places.
LEANS = (None, Decimal("-0.0001"), Decimal("0"), Decimal("0.0001"), Decimal("0.5"), Decimal("0.9999"), Decimal("1"), Decimal("1.0001"))
#: A word of no list.
OUTSIDE = "zz_outside"
SHA256_LENGTH = len(hashlib.sha256().hexdigest())
#: The one length of the ISO 4217 codes that research/currencies.py pins and domain/frame.py looks a currency up in.
(CURRENCY_LENGTH,) = {len(code) for code in currencies._MINOR_UNITS}


@functools.cache
def horizon() -> tuple[int, int]:
    """The least and the greatest horizon in months that domain/frame.py's Frame takes, of those from -1 to 1,000; each
    between them is taken too."""
    taken = []
    for months in range(-1, 1001):
        try:
            dataclasses.replace(FULL_FRAME, horizon_months=months)
        except frames.InvalidFrame:
            continue
        taken.append(months)
    assert taken == list(range(taken[0], taken[-1] + 1)) and taken[-1] < 1000, taken
    return taken[0], taken[-1]


@functools.cache
def recommending() -> frozenset[str]:
    """The statuses for which deliberation/vote.py count_votes recommends an option, found by counting one set of votes of
    each status."""
    frame = GOLDEN_MEETINGS[0][1]
    first, second, third = (*frame.option_ids[:3],)
    ranking = (first, second, third, frames.DEFER)
    votes = [vote.count_votes(frame, rankings, eliminated) for rankings, eliminated in (
        ({"A": ranking, "B": ranking, "C": ranking}, frozenset()), ({"A": ranking, "B": ranking, "C": (second, first, third, frames.DEFER)}, frozenset()),
        ({"A": ranking, "B": (second, first, third, frames.DEFER), "C": (third, first, second, frames.DEFER)}, frozenset()),
        ({"A": (frames.DEFER, first, second, third), "B": (frames.DEFER, first, second, third), "C": ranking}, frozenset()),
        ({"A": ranking, "B": ranking}, frozenset(frame.option_ids)), ({"A": ranking}, frozenset()))]
    assert {item.status for item in votes} == set(vote.STATUSES), [item.status for item in votes]
    return frozenset(item.status for item in votes if item.recommended is not None)


def _party_holds(evidence: str, party: str) -> bool:
    """An owner's evidence is the owner's and a calculation the neutral party's (PARTY_OF, which
    check_declaration_problems holds to deliberation/board.py Cell over the words of the lists)."""
    return PARTY_OF.get(evidence, party) == party


@dataclass(frozen=True)
class Check:
    """A CHECK constraint: its table, the columns its SQL names, and its oracle, whether a row's values keep its rule."""

    table: str
    columns: tuple[str, ...]
    holds: typing.Callable[[dict], bool]


def _within(low: int, high: int | None = None):
    return lambda value: value is None or (low <= value and (high is None or value <= high))


#: Each CHECK constraint, with an oracle that takes its rule's words and bounds from the module that defines them where
#: one does, and is written from neither the constraint's SQL nor database/council_models.py.
CHECKS: dict[str, Check] = {
    "ck_protocol_specs_protocol_version": Check("protocol_specs", ("protocol_version",), lambda row: row["protocol_version"] in specs.PROTOCOL_VERSIONS),
    "ck_protocol_specs_spec_hash": Check("protocol_specs", ("spec_hash",), lambda row: len(row["spec_hash"]) == SHA256_LENGTH),
    "ck_frames_kind": Check("frames", ("kind",), lambda row: row["kind"] in frames.KINDS),
    "ck_frames_currency": Check("frames", ("currency",), lambda row: row["currency"] is None or len(row["currency"]) == CURRENCY_LENGTH),
    "ck_frames_horizon_months": Check("frames", ("horizon_months",), lambda row: _within(*horizon())(row["horizon_months"])),
    "ck_frame_options_option_id": Check("frame_options", ("option_id",), lambda row: row["option_id"] in OPTIONS),
    "ck_frame_options_ordinal": Check("frame_options", ("ordinal",), lambda row: _within(1, frames.MAX_OPTIONS)(row["ordinal"])),
    "ck_frame_options_role": Check("frame_options", ("role",), lambda row: row["role"] in frames.ROLES),
    "ck_frame_criteria_criterion_id": Check("frame_criteria", ("criterion_id",), lambda row: row["criterion_id"] in CRITERIA),
    "ck_frame_criteria_rank": Check("frame_criteria", ("rank",), lambda row: _within(1, frames.MAX_CRITERIA)(row["rank"])),
    "ck_frame_criteria_limit_kind": Check("frame_criteria", ("limit_kind",), lambda row: row["limit_kind"] is None or row["limit_kind"] in WORD_LISTS[
        "ck_frame_criteria_limit_kind"][1]),
    "ck_frame_criteria_limit_value": Check("frame_criteria", ("limit_kind", "limit_value"), lambda row: (row["limit_kind"] is None) == (row["limit_value"] is None)),
    "ck_seats_seat_id": Check("seats", ("seat_id",), lambda row: row["seat_id"] in schemas.FAMILIES["seat"][0]),
    "ck_seats_vendor": Check("seats", ("vendor",), lambda row: row["vendor"] in PROVIDERS),
    "ck_seats_duty": Check("seats", ("duty",), lambda row: row["duty"] in board.DUTIES),
    "ck_seats_assignment_seed": Check("seats", ("assignment_seed",), lambda row: _within(0)(row["assignment_seed"])),
    "ck_cells_round": Check("cells", ("round",), lambda row: _within(1)(row["round"])),
    "ck_cells_verdict": Check("cells", ("verdict",), lambda row: row["verdict"] in board.VERDICTS),
    "ck_cells_evidence": Check("cells", ("evidence",), lambda row: row["evidence"] in board.EVIDENCE),
    "ck_cells_party": Check("cells", ("party",), lambda row: row["party"] in PARTIES),
    "ck_cells_evidence_party": Check("cells", ("evidence", "party"), lambda row: _party_holds(row["evidence"], row["party"])),
    "ck_positions_round": Check("positions", ("round",), lambda row: _within(1)(row["round"])),
    "ck_positions_alternative": Check("positions", ("alternative",), lambda row: row["alternative"] in ALTERNATIVES),
    "ck_positions_option_id": Check("positions", ("alternative", "option_id"), lambda row: row["option_id"] is None if row["alternative"] == frames.DEFER
                                    else row["option_id"] == row["alternative"]),
    "ck_positions_rank": Check("positions", ("rank",), lambda row: _within(1, len(ALTERNATIVES))(row["rank"])),
    "ck_positions_p": Check("positions", ("p",), lambda row: _within(0, 1)(row["p"])),
    "ck_quotes_round": Check("quotes", ("round",), lambda row: _within(1)(row["round"])),
    "ck_quotes_cell": Check("quotes", ("option_id", "criterion_id"), lambda row: (row["option_id"] is None) == (row["criterion_id"] is None)),
    "ck_quotes_handle": Check("quotes", ("handle",), lambda row: row["handle"] in schemas.FAMILIES["evidence"][0]),
    "ck_quotes_outcome": Check("quotes", ("outcome",), lambda row: row["outcome"] in quote_check.RESULTS),
    "ck_decisions_version": Check("decisions", ("version",), lambda row: _within(1)(row["version"])),
    "ck_decisions_rule_version": Check("decisions", ("rule_version",), lambda row: row["rule_version"] == RULE_VERSION),
    "ck_decisions_status": Check("decisions", ("status",), lambda row: row["status"] in vote.STATUSES),
    "ck_decisions_readiness": Check("decisions", ("readiness",), lambda row: row["readiness"] in typing.get_args(Readiness)),
    "ck_decisions_recommended": Check("decisions", ("status", "recommended_option_id"), lambda row: (row["recommended_option_id"] is not None) == (
        row["status"] in recommending())),
    "ck_decisions_agreement": Check("decisions", ("agreement", "recommended_option_id"), lambda row: (row["agreement"] is None) == (
        row["recommended_option_id"] is None)),
    "ck_decisions_board_sha256": Check("decisions", ("board_sha256",), lambda row: len(row["board_sha256"]) == SHA256_LENGTH),
    "ck_decisions_record_sha256": Check("decisions", ("record_sha256",), lambda row: len(row["record_sha256"]) == SHA256_LENGTH),
    "ck_steps_contract_version": Check("steps", ("contract_version",), lambda row: row["contract_version"] is None or row["contract_version"] in schemas.CONTRACTS),
    "ck_steps_packet_sha256": Check("steps", ("packet_sha256",), lambda row: row["packet_sha256"] is None or len(row["packet_sha256"]) == SHA256_LENGTH),
    "ck_steps_peer_order_seed": Check("steps", ("peer_order_seed",), lambda row: _within(0)(row["peer_order_seed"])),
}


def _words(name: str) -> tuple:
    return (*WORD_LISTS[name][1], OUTSIDE)


def _integers(model, column: str) -> tuple:
    bound = 2**31 if isinstance(model.__table__.c[column].type, columns.Whole) else 2**63
    return tuple(value for value in INTEGERS if -bound <= value < bound)


def _hashes(nullable: bool) -> tuple:
    """Texts of 1, 63 and 64 characters, and of 32 and 64 two-byte characters, so that a count of bytes would differ."""
    return (*((None,) if nullable else ()), "a", "a" * (SHA256_LENGTH - 1), "a" * SHA256_LENGTH, "é" * (SHA256_LENGTH // 2), "é" * SHA256_LENGTH)


#: Each column a CHECK constraint names, with the values it is tried with: each word of its list and one outside it, each
#: id of FULL_FRAME and ids outside it (but for the columns of a foreign key), the integers of INTEGERS its type takes, the
#: leans of LEANS, texts either side of a length the SQL names, and NULL where the column takes it. Each is a value the
#: column's type takes, so the database decides.
DOMAINS: dict[tuple[str, str], tuple] = {
    ("protocol_specs", "protocol_version"): _words("ck_protocol_specs_protocol_version"), ("protocol_specs", "spec_hash"): _hashes(False),
    ("frames", "kind"): _words("ck_frames_kind"), ("frames", "currency"): (None, "U", "US", "USD", "é", "éU", "ééé"),
    ("frames", "horizon_months"): (None, *_integers(CouncilFrame, "horizon_months")),
    ("frame_options", "option_id"): (*OPTIONS, "O9", "O0", OUTSIDE[:8]), ("frame_options", "ordinal"): _integers(CouncilFrameOption, "ordinal"),
    ("frame_options", "role"): _words("ck_frame_options_role"),
    ("frame_criteria", "criterion_id"): (*CRITERIA, "K13", "K0", "K01"), ("frame_criteria", "rank"): _integers(CouncilFrameCriterion, "rank"),
    ("frame_criteria", "limit_kind"): (None, *_words("ck_frame_criteria_limit_kind")), ("frame_criteria", "limit_value"): (None, "1"),
    ("seats", "seat_id"): (*schemas.FAMILIES["seat"][0], "F", "a"), ("seats", "vendor"): _words("ck_seats_vendor"), ("seats", "duty"): _words("ck_seats_duty"),
    ("seats", "assignment_seed"): _integers(CouncilSeat, "assignment_seed"),
    ("cells", "round"): _integers(CouncilCell, "round"), ("cells", "verdict"): _words("ck_cells_verdict"), ("cells", "evidence"): _words("ck_cells_evidence"),
    ("cells", "party"): (*PARTIES, "O9", OUTSIDE),
    ("positions", "round"): _integers(CouncilPosition, "round"), ("positions", "alternative"): (*ALTERNATIVES, "O9", "defer"),
    ("positions", "option_id"): (None, *OPTIONS), ("positions", "rank"): _integers(CouncilPosition, "rank"), ("positions", "p"): LEANS,
    ("quotes", "round"): _integers(CouncilQuote, "round"), ("quotes", "option_id"): (None, *OPTIONS), ("quotes", "criterion_id"): (None, *CRITERIA),
    ("quotes", "handle"): (*schemas.FAMILIES["evidence"][0], "E151", "E0"), ("quotes", "outcome"): _words("ck_quotes_outcome"),
    ("decisions", "version"): _integers(CouncilDecision, "version"), ("decisions", "rule_version"): _words("ck_decisions_rule_version"),
    ("decisions", "status"): _words("ck_decisions_status"), ("decisions", "readiness"): _words("ck_decisions_readiness"),
    ("decisions", "recommended_option_id"): (None, *OPTIONS), ("decisions", "agreement"): (None, "3-0"),
    ("decisions", "board_sha256"): _hashes(False), ("decisions", "record_sha256"): _hashes(False),
    ("steps", "contract_version"): (None, *_words("ck_steps_contract_version")), ("steps", "packet_sha256"): _hashes(True),
    ("steps", "peer_order_seed"): (None, *_integers(Step, "peer_order_seed")),
}
#: The columns of a composite foreign key among those of DOMAINS: they are tried only with ids of FULL_FRAME and NULL.
FOREIGN = frozenset({("positions", "option_id"), ("quotes", "option_id"), ("quotes", "criterion_id"), ("decisions", "recommended_option_id")})


def groups() -> list[tuple[str, tuple[str, ...]]]:
    """The CHECK constraints of each table joined by the columns they share: each group's table and columns."""
    found: list[tuple[str, set[str]]] = []
    for check in CHECKS.values():
        joined = [group for group in found if group[0] == check.table and group[1] & set(check.columns)]
        found = [group for group in found if group not in joined] + [(check.table, set(check.columns).union(*(group[1] for group in joined)))]
    return [(table, tuple(sorted(names))) for table, names in found]


def seed_full(made: sessionmaker) -> str:
    """A council run of FULL_FRAME (``seed``), and BARE_RUN, a run with a frame and no other council row; the full run's id."""
    with made.begin() as session:
        run = seed(session, FULL_RUN, FULL_FRAME)
        legacy_run(session, BARE_RUN)
        session.add(_frame(BARE_RUN))
    return run.run_id


def _row_of(session: Session, model, *where) -> dict:
    found = session.scalars(select(model).where(*where)).one()
    return {column.key: getattr(found, column.key) for column in model.__table__.columns}


_NEW_ROWS = {
    "protocol_specs": (ProtocolSpecRow, {"spec_id": "council-other-v1", "spec_hash": "a" * 64, "protocol_version": "council-v1", "body": "{}"}),
    "frame_options": (CouncilFrameOption, {"run_id": BARE_RUN, "option_id": "O1", "ordinal": 1, "role": "candidate", "label": "An option", "quote_lines": {}}),
    "frame_criteria": (CouncilFrameCriterion, {"run_id": BARE_RUN, "criterion_id": "K1", "rank": 1, "label": "A criterion", "must_have": False,
                                               "limit_kind": None, "limit_value": None}),
    "seats": (CouncilSeat, {"run_id": BARE_RUN, "seat_id": "A", "lens_id": "neutral", "lens_version": "neutral-v1", "vendor": "openai", "model": "m",
                            "assignment_seed": 0, "duty": "seat"}),
}


def _probe_write(session: Session, run_id: str, table: str, values: dict) -> tuple[dict, typing.Callable[[], None]]:
    """The values the probe row of ``table`` holds once ``values`` are written to it, and the write: a new row of BARE_RUN
    (or a second spec) for frame_options, frame_criteria, seats and protocol_specs; for a round, a new row of a new seat D
    from a step of that round; one position of seat A in round 1, in place of its others; and otherwise an update of the
    full run's frame, of seat A's step, of its decision, of seat A's cell of O1 and K1, or of seat A's finding."""
    if table in _NEW_ROWS:
        model, defaults = _NEW_ROWS[table]
        row = {**defaults, **values}
        return row, lambda: session.add(model(**row))
    if "round" in values:
        step = f"step_{run_id}_D_round_{values['round']}"
        model, row = {"cells": (CouncilCell, {"run_id": run_id, "seat_id": "D", "round": values["round"], "option_id": "O1", "criterion_id": "K1", "step_id": step,
                                               "verdict": "pass", "evidence": "verified", "party": "O1", "reason": "", "handles": ["E1"], "decisive": False}),
                      "positions": (CouncilPosition, {"run_id": run_id, "seat_id": "D", "round": values["round"], "alternative": "O1", "option_id": "O1",
                                                      "step_id": step, "rank": 1, "p": None}),
                      "quotes": (CouncilQuote, {"id": f"finding_round_{values['round']}", "run_id": run_id, "seat_id": "D", "round": values["round"], "step_id": step,
                                                "option_id": None, "criterion_id": None, "handle": "E1", "text": "A passage.", "outcome": "verified"})}[table]

        def add_on_new_seat() -> None:
            session.add(_seat(run_id, "D"))
            session.add(Step(id=step, run_id=run_id, stage="opening", round=values["round"], stage_iteration=0, role_slot_id="D", provider="openai"))
            session.flush()
            session.add(model(**row))
        return row, add_on_new_seat
    if table == "positions":
        row = {"run_id": run_id, "seat_id": "A", "round": 1, "alternative": "O1", "option_id": "O1", "step_id": step_id(run_id, "A"), "rank": 1, "p": None,
               **values}

        def replace_positions() -> None:
            session.execute(delete(CouncilPosition).where(CouncilPosition.run_id == run_id, CouncilPosition.seat_id == "A", CouncilPosition.round == 1))
            session.add(CouncilPosition(**row))
        return row, replace_positions
    model, where = {"frames": (CouncilFrame, (CouncilFrame.run_id == run_id,)), "steps": (Step, (Step.id == step_id(run_id, "A"),)),
                    "decisions": (CouncilDecision, (CouncilDecision.run_id == run_id,)),
                    "cells": (CouncilCell, (CouncilCell.run_id == run_id, CouncilCell.seat_id == "A", CouncilCell.round == 1, CouncilCell.option_id == "O1",
                                            CouncilCell.criterion_id == "K1")),
                    "quotes": (CouncilQuote, (CouncilQuote.id == f"finding_{run_id}_A",))}[table]
    return {**_row_of(session, model, *where), **values}, lambda: session.execute(update(model).where(*where).values(**values))


_CHECK_FAILED = re.compile(r"CHECK constraint failed: (\w+)")


def reported(error: IntegrityError) -> str:
    """The constraint an IntegrityError names: PostgreSQL's diagnostic, or the name in SQLite's message (else the message)."""
    name = getattr(getattr(error.orig, "diag", None), "constraint_name", None)
    if name:
        return name
    found = _CHECK_FAILED.search(str(error.orig))
    return found.group(1) if found else str(error.orig)[:80]


def check_row(made: sessionmaker, run_id: str, table: str, values: dict) -> tuple[str | None, frozenset[str]]:
    """Write ``values`` to the probe row of ``table`` in a transaction that is rolled back: the problem, or None when the
    database refuses the row exactly when an oracle of the table's CHECK constraints says it breaks one, and then for one it
    breaks; and the CHECK constraints the row breaks."""
    names = [name for name, check in CHECKS.items() if check.table == table]
    broken: frozenset[str] = frozenset()
    with made() as session:
        try:
            with session.begin():
                row, write = _probe_write(session, run_id, table, values)
                broken = frozenset(name for name in names if not CHECKS[name].holds(row))
                write()
                session.flush()
                raise _Undo
        except IntegrityError as error:
            name = reported(error)
            return (None if name in broken else f"{table} {values}: refused for {name}, breaking {sorted(broken)}"), broken
        except _Undo:
            return (f"{table} {values}: accepted, breaking {sorted(broken)}" if broken else None), broken
        except Exception as error:  # noqa: BLE001 - reported to the test
            return f"{table} {values}: raised {type(error).__name__}: {str(error)[:100]}", broken


def check_problems(made: sessionmaker, run_id: str) -> tuple[list[str], int]:
    """Each combination of the values DOMAINS gives the columns of each group (``groups``), written by ``check_row``: each
    problem, and how many were written; and each CHECK constraint but those of IMPLIED that no combination breaks alone."""
    problems, written, alone = [], 0, set()
    for table, names in groups():
        for combination in itertools.product(*(DOMAINS[(table, name)] for name in names)):
            problem, broken = check_row(made, run_id, table, dict(zip(names, combination)))
            written += 1
            problems += [problem] if problem else []
            alone |= broken if len(broken) == 1 else set()
    return problems + [f"{name}: no combination breaks it alone" for name in sorted(set(CHECKS) - alone - set(IMPLIED))], written


_IDENTIFIER, _INTEGER, _LITERAL = re.compile(r"\b[a-z_][a-z0-9_]*\b"), re.compile(r"(?<![\w.])\d+(?![\w.])"), re.compile(r"'[^']*'")


def check_declaration_problems() -> list[str]:
    """What breaks these: CHECKS declares exactly the CHECK constraints of the council tables and of the council columns
    of steps; each declares exactly the columns its SQL names; DOMAINS holds the values on both sides of each number its
    SQL names (for an integer column, the integers either side; for a lean, the leans four places either side; for a length,
    texts one character shorter and, where the column takes one, longer); FOREIGN's columns hold only FULL_FRAME's ids and
    NULL; and PARTY_OF agrees with deliberation/board.py Cell over the words of the evidence and party lists."""
    found = []
    declared = {name: (table, item) for name, (table, item) in named_constraints().items() if isinstance(item, CheckConstraint)}
    if set(declared) != set(CHECKS):
        found.append(f"CHECKS declares {sorted(set(CHECKS) - set(declared))} but not {sorted(set(declared) - set(CHECKS))}")
    for name in sorted(set(declared) & set(CHECKS)):
        table, item = declared[name]
        sql, check = _LITERAL.sub("''", item.sqltext.text), CHECKS[name]
        if table != check.table or {word for word in _IDENTIFIER.findall(sql) if word in Base.metadata.tables[table].c} != set(check.columns):
            found.append(f"{name}: its SQL names the columns {sorted(set(_IDENTIFIER.findall(sql)) & set(Base.metadata.tables[table].c.keys()))} of {table}")
        for number in map(int, _INTEGER.findall(sql)):
            for column in check.columns:
                domain, kind = DOMAINS[(table, column)], Base.metadata.tables[table].c[column].type
                if isinstance(kind, (columns.Whole, columns.BigWhole)):
                    wanted = {number - 1, number, number + 1}
                elif isinstance(kind, columns.Lean):
                    wanted = {number - Decimal("0.0001"), Decimal(number), number + Decimal("0.0001")}
                else:
                    wanted = {length for length in (number - 1, number, number + 1) if length <= kind.length}
                    domain = tuple(len(value) for value in domain if type(value) is str)
                if not wanted <= set(value for value in domain if value is not None):
                    found.append(f"{name}: {column} is not tried with each of {sorted(wanted)}")
    found += [f"{table}.{column} holds {value!r}, which is not an id of FULL_FRAME" for table, column in sorted(FOREIGN)
              for value in DOMAINS[(table, column)] if value is not None and value not in (*OPTIONS, *CRITERIA)]
    found += [f"PARTY_OF disagrees with board.Cell on {label}" for accepted in (True, False) for label, (evidence, party) in _pairs(accepted).items()
              if _party_holds(evidence, party) is not accepted]
    return found


def check_sql() -> dict[str, str]:
    """The SQL of each CHECK constraint as generated from the constants of the modules that define its rule (the words of
    WORD_LISTS, PARTY_OF, deliberation/vote.py's recommending statuses, domain/frame.py's bounds, the length of a SHA-256
    and of a currency code), in the form database/council_models.py and the migration write it."""
    def among(column: str, words) -> str:
        return f"{column} IN ({', '.join(repr(word) for word in words)})"
    found = {name: among(column, words) for name, (column, words) in WORD_LISTS.items()}
    found["ck_frame_criteria_limit_kind"] = "limit_kind IS NULL OR " + found["ck_frame_criteria_limit_kind"]
    found.update({
        "ck_protocol_specs_spec_hash": f"length(spec_hash) = {SHA256_LENGTH}", "ck_frames_currency": f"currency IS NULL OR length(currency) = {CURRENCY_LENGTH}",
        "ck_frames_horizon_months": "horizon_months IS NULL OR horizon_months BETWEEN {} AND {}".format(*horizon()),
        "ck_frame_options_ordinal": f"ordinal BETWEEN 1 AND {frames.MAX_OPTIONS}", "ck_frame_criteria_rank": f"rank BETWEEN 1 AND {frames.MAX_CRITERIA}",
        "ck_frame_criteria_limit_value": "(limit_kind IS NULL) = (limit_value IS NULL)", "ck_seats_assignment_seed": "assignment_seed >= 0",
        "ck_cells_round": "round >= 1", "ck_positions_round": "round >= 1", "ck_quotes_round": "round >= 1",
        "ck_cells_evidence_party": " AND ".join(f"(evidence <> {evidence!r} OR party = {party!r})" for evidence, party in PARTY_OF.items()),
        "ck_positions_option_id": f"(alternative = {frames.DEFER!r} AND option_id IS NULL) OR "
                                  f"(alternative <> {frames.DEFER!r} AND option_id IS NOT NULL AND option_id = alternative)",
        "ck_positions_rank": f"rank BETWEEN 1 AND {len(ALTERNATIVES)}", "ck_positions_p": "p IS NULL OR (p >= 0 AND p <= 1)",
        "ck_quotes_cell": "(option_id IS NULL) = (criterion_id IS NULL)", "ck_decisions_version": "version >= 1",
        "ck_decisions_recommended": f"({among('status', [status for status in vote.STATUSES if status in recommending()])}) = (recommended_option_id IS NOT NULL)",
        "ck_decisions_agreement": "(agreement IS NULL) = (recommended_option_id IS NULL)",
        "ck_decisions_board_sha256": f"length(board_sha256) = {SHA256_LENGTH}", "ck_decisions_record_sha256": f"length(record_sha256) = {SHA256_LENGTH}",
        "ck_steps_packet_sha256": f"length(packet_sha256) = {SHA256_LENGTH}", "ck_steps_peer_order_seed": "peer_order_seed >= 0"})
    return found


# --- the classes check_assignments is given ------------------------------------------------------------------------------


class _Abstract(Base):
    """An abstract subclass of Base: it has no mapper, and Base's registry and metadata hold nothing of it."""

    __abstract__ = True


class _AbstractWithColumn(Base):
    __abstract__ = True
    value = Column(Integer)


class _Mixin:
    pass


class _OtherBase(DeclarativeBase):
    pass


class _OtherRow(_OtherBase):
    """A mapped class of another declarative base."""

    __tablename__ = "council_other_rows"
    id = Column(Integer, primary_key=True)


def classes() -> list[tuple[str, object]]:
    """What check_assignments is tried with: the type of each value of the shared hostile table, object, type and int; Base,
    abstract subclasses of it, a mixin, another declarative base and a mapped class of it; each council model,
    ProtocolSpecRow, Step, Owner and Meeting; an instance of a mapped class and a class's name; and the shared hostile values
    themselves."""
    hostile = hostile_values()
    found = [(f"the type of {label}", type(value)) for label, value in hostile.items()] + [("object", object), ("type", type), ("int", int)]
    found += [("Base", Base), ("an abstract subclass of Base", _Abstract), ("an abstract subclass of Base with a column", _AbstractWithColumn), ("a mixin", _Mixin),
              ("a mapped class of another base", _OtherRow), ("another declarative base", _OtherBase)]
    found += [(model.__name__, model) for model in (*TABLES, Step, Owner, Meeting)]
    return found + [("a mapped row", ProtocolSpecRow()), ("a class's name", "ProtocolSpecRow"), *hostile.items()]


def mapped(value) -> bool:
    """Whether ``value`` is a mapped class of Base: one of its registry's mappers' classes, by identity, so that no hostile
    value is hashed or compared."""
    return any(value is mapper.class_ for mapper in Base.registry.mappers)


# --- the SQL of the CHECK constraints, and rows drawn for them -----------------------------------------------------------


def offline_upgrade(dialect: str) -> str:
    """The SQL that alembic's offline mode writes for the council revision alone, for ``dialect`` ("sqlite" or
    "postgresql")."""
    config = alembic_config(f"{dialect}://")
    config.output_buffer = io.StringIO()
    command.upgrade(config, f"{BEFORE}:{REVISION}", sql=True)
    return config.output_buffer.getvalue()


#: The characters of the text drawn for a column: letters, digits, a hyphen, an underscore, a space, a quote and a letter
#: of two bytes in UTF-8.
DRAWN_TEXT = string.ascii_letters + string.digits + "-_ '\u00e9"


def column_values(table: str, column: str):
    """A Hypothesis strategy of the values a column of a CHECK constraint is tried with: those of DOMAINS; and, but for the
    columns of FOREIGN, for an integer column any int its type takes and the ints within 3 of each number that check_sql
    writes in a CHECK constraint of the column, for a lean any of four places less than 10 in absolute value, and for text
    any text of DRAWN_TEXT that its type takes."""
    domain = st.sampled_from(DOMAINS[(table, column)])
    if (table, column) in FOREIGN:
        return domain
    kind = Base.metadata.tables[table].c[column].type
    if isinstance(kind, (columns.Whole, columns.BigWhole)):
        bits = 31 if isinstance(kind, columns.Whole) else 63
        numbers = sorted({int(number) for name, check in CHECKS.items() if check.table == table and column in check.columns
                          for number in _INTEGER.findall(_LITERAL.sub("''", check_sql()[name]))})
        return st.one_of(domain, st.integers(-2**bits, 2**bits - 1), *(st.integers(number - 3, number + 3) for number in numbers))
    if isinstance(kind, columns.Lean):
        return st.one_of(domain, st.decimals(min_value=Decimal("-9.9999"), max_value=Decimal("9.9999"), places=4, allow_nan=False, allow_infinity=False))
    return st.one_of(domain, st.text(DRAWN_TEXT, min_size=kind.minimum, max_size=kind.length))


def drawn_rows():
    """A Hypothesis strategy of (a table, values for the columns of one of its groups), each drawn by column_values."""
    return st.sampled_from(groups()).flatmap(lambda group: st.fixed_dictionaries({name: column_values(group[0], name) for name in group[1]}).map(
        lambda values: (group[0], values)))
