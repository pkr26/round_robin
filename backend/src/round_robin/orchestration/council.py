"""The Council-Quick executor (IMPROVEMENT_PLAN 2.4 R1 and C1, 2.5 and 3.4 T3): the transition of a council run.

orchestration/controller.py advance_run and finalize_run hand a council run (orchestration/council_store.py is_council) to
``advance`` and ``finalize``. ``advance`` admits the run as advance_run does (orchestration/admission.py admit_run, which
checks it with check_eligible first), then takes the action ``next_action`` names:

- ``frame``: store the spec, the Frame's rows and the seats, and spawn one opening step for each seat of the spec (stage
  opening, round 1, the seat's letter as its role slot), each with its contract and its packet's SHA-256; or, when
  ``refusal`` names what the spec states that this executor does not apply, end the run failed with stop reason
  protocol_spec_unsupported;
- ``wait``: queue an execution again for each pending opening or clerk's step that has no execution intention pending or
  published in the outbox;
- ``decide`` (C1): verify the quotes of each succeeded opening (deliberation/quotes.py), store its cells, positions and
  quotes, compile the Board (``compile_board``), decide it (deliberation/decide.py) and store the decision as a decision
  record (decision/build.py build_record) whose hash the run's journal keeps; then ask the clerk, or else ``publish``;
- ``minutes``: ask the clerk a second time, with the repair text of its first answer, or else ``publish``;
- ``publish``: store a report version of kind ``KIND``, sealed at publication (reports/integrity.py, ADR 0012), which
  holds the stored record, the run's valuation date and the Frame's timezone among its values, with the minutes
  (deliberation/minutes.py published), and end the run: completed when each seat voted, completed_with_limitations when a
  seat did not vote or too few did, and failed when none did.

The clerk is asked by a step of stage minutes and role slot clerk (docs/adr/0030), on the vendor
orchestration/council_store.py clerk_vendor gives. It is not asked when the spec has no minutes stage, when too few
advisers voted, or when its packet cannot be built or would repeat the first one; the minutes are then the template, as
they are when none of its answers is kept. Before it publishes, ``publish`` checks the stored record (``stored_record``),
that the Board compiled again and the steps used are the record's, and the seal of a kept clerk's answer and the record's
hash in it; otherwise it raises and publishes nothing.

A cell's evidence is verified when one of its quotes verifies in its item, its party then that of the first such item
that may bind the cell's option (deliberation/agenda.py EvidenceItem.binds), else of the first such item; a calculation,
neutral, when it quotes nothing, cites one and its criterion is not a must-have (docs/adr/0030); and otherwise unverified
and unbound, which it also is when salvage marked it unsupported.
"""

from __future__ import annotations

from dataclasses import fields, is_dataclass
from datetime import date
from decimal import Decimal
from fractions import Fraction
import logging

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from round_robin.database.council_models import MAX_RECORD, CouncilCell, CouncilDecision, CouncilPosition, CouncilQuote, record_spec
from round_robin.database.models import Attempt, BudgetOperation, Event, Meeting, Outbox, ReportVersion, Step, utcnow
from round_robin.database.services import append_event, enqueue, new_id
from round_robin.decision.build import build_record
from round_robin.decision.record import DecisionRecord
from round_robin.deliberation.board import Board, Cell, KnownUnknown, OwnerAttestation, Position, Seat, board_sha256
from round_robin.deliberation.decide import Decision, decide
from round_robin.deliberation.minutes import clerk_packet, published
from round_robin.deliberation.packets import opening_packet
from round_robin.deliberation.quotes import VERIFIED, verify
from round_robin.deliberation.schemas import Opening
from round_robin.deliberation.spec import ProtocolSpec
from round_robin.domain.frame import DEFER, NEUTRAL, UNBOUND
from round_robin.errors import ENVIRONMENT_ERRORS
from round_robin.providers.base import MAX_OUTPUT_TOKENS_CEILING, MAX_STAGE_TIMEOUT_SECONDS
from round_robin.providers.scripted_council import CLERK
from round_robin.reports import integrity

from .admission import ADMISSION_RETRY, PAUSES, TERMINAL, admit_run
from .budget import BudgetDenied, checked_finish_hold, freeze_active, release_unused_finish, validate_run_ledger
from .council_store import (MINUTES, OPENING, CouncilRunState, CouncilStateError, clerk_vendor, decision_rows, owner_attestations, record_frame, refusing,
                            standing, stored_rows)
from .saved_state import read_saved_steps

__all__ = ["KIND", "NOT_KEPT", "SETTLED", "advance", "board_view", "clerk_repair", "compile_board", "finalize", "next_action", "refusal", "stored_record"]

logger = logging.getLogger(__name__)
#: The kind of a council report version.
KIND = "council-decision-v1"
#: The statuses of a step that has settled.
SETTLED = frozenset({"succeeded", "failed", "skipped"})
UNSETTLED = ("pending", "claimed", "authorized")
UNSUPPORTED = "protocol_spec_unsupported"
#: The error code of a step whose answer arrived but was not kept (worker/tasks.py).
NOT_KEPT = "answer_not_kept"
#: The journal event of a stored decision, and why a report's minutes are the template when no clerk was asked.
RECORDED, NO_CLERK = "decision.recorded", "no_clerk_call"


@refusing
def refusal(spec: ProtocolSpec) -> str | None:
    """What ``spec`` states that this executor does not apply, or None: a depth other than quick, a stage other than the
    opening and the minutes, an owner pause, an opening's repair or any failover, an output cap above providers/base.py
    MAX_OUTPUT_TOKENS_CEILING, or a time ceiling above its MAX_STAGE_TIMEOUT_SECONDS. CouncilStateError when ``spec`` is not
    of exactly the type ProtocolSpec."""
    if type(spec) is not ProtocolSpec:
        raise CouncilStateError("refusal() takes a ProtocolSpec")
    if spec.depth != "quick":
        return f"the {spec.depth} depth"
    if spec.gates.owner_pauses:
        return "owner pauses"
    for stage in spec.stages:
        if stage.stage not in (OPENING, MINUTES):
            return f"the {stage.stage} stage"
        if stage.failovers or stage.repairs and stage.stage == OPENING:
            return "repairs and failovers"
        if stage.max_output_tokens > MAX_OUTPUT_TOKENS_CEILING or stage.ceiling_seconds > MAX_STAGE_TIMEOUT_SECONDS:
            return "an output cap or a time ceiling above the worker's"
    return None


@refusing
def next_action(state: CouncilRunState) -> str:
    """The action for the state of a council run that has not ended (see the module's docstring): frame while its frame
    rows are not stored, wait while an opening or a clerk's step has not settled, decide while no decision is stored,
    minutes when the clerk's last answer was not kept and its stage has a repair left, and otherwise publish.
    CouncilStateError when ``state`` is not of exactly the type CouncilRunState."""
    if type(state) is not CouncilRunState:
        raise CouncilStateError("next_action() takes a CouncilRunState")
    if not state.framed:
        return "frame"
    if any(step.status not in SETTLED for step in (*state.steps, *state.minutes)):
        return "wait"
    if not state.decided:
        return "decide"
    refused = bool(state.minutes) and state.minutes[-1].status == "failed" and state.minutes[-1].error_code == NOT_KEPT
    return "minutes" if refused and len(state.minutes) <= state.spec.stage(MINUTES).repairs else "publish"


# --- frame and wait ---------------------------------------------------------------------------------------------------


def _spawn(session, run, stage, packet, *, slot: str, vendor: str, number: int = 1) -> None:
    step = Step(id=new_id("step"), run_id=run.id, stage=stage.stage, round=number, stage_iteration=0, role_slot_id=slot, provider=vendor,
                status="pending", calls=0, infrastructure_claims=0, generation=run.recovery_generation, contract_version=stage.contract,
                packet_sha256=packet.packet_sha256)
    session.add(step)
    session.flush()
    enqueue(session, run, "execute", step_id=step.id)


def _frame(session, run, state: CouncilRunState) -> None:
    record_spec(session, state.spec)
    record_frame(session, state)
    stage = state.spec.stage(OPENING)
    existing = {step.role_slot_id for step in state.steps}
    letters = []
    for seat in state.seats:
        if seat.letter in existing:
            continue
        _spawn(session, run, stage, opening_packet(state.frame, state.pack, seat.card), slot=seat.letter, vendor=seat.vendor)
        letters.append(seat.letter)
    run.stage = OPENING
    run.version += 1
    append_event(session, run, "stage.started", {"stage": OPENING, "roles": letters})


def _recover_intents(session, run, state: CouncilRunState) -> None:
    for step in (*state.steps, *state.minutes):
        if step.status != "pending":
            continue
        intent = session.scalar(select(Outbox.id).where(Outbox.run_id == run.id, Outbox.step_id == step.id, Outbox.kind == "execute",
                                                        Outbox.status.in_(["pending", "published"])).limit(1))
        if intent is None:
            enqueue(session, run, "execute", step_id=step.id)


# --- C1: the openings' rows and the Board -------------------------------------------------------------------------------


def _contribution(step) -> Opening:
    return Opening.model_validate_json(step.result_json["contribution"])


# A calculation states what an option costs, and code cannot tell whether a criterion in the owner's words is about cost. So
# naming one supports no reading on a must-have, which can eliminate an option, and on no criterion does it stand in for a
# quote that failed. A cell whose quote salvage dropped is marked, and is unverified before this is asked.
def _rests_on_calculations(state: CouncilRunState, cell) -> bool:
    return bool(cell.calculations) and not cell.quotes and cell.criterion not in state.frame.must_haves


def _cell_evidence(state: CouncilRunState, cell, marked: bool) -> tuple[str, str, tuple[str, ...], list[tuple[object, str]]]:
    pack = state.pack
    calculations = tuple(pack.item(handle).text for handle in cell.calculations)
    checked = [(quote, verify(quote.text, pack.item(quote.evidence).text, cell.reason, calculations)) for quote in cell.quotes]
    verified = [quote for quote, outcome in checked if outcome == VERIFIED]
    if marked:
        return "unverified", UNBOUND, pack.cell_handles(state.frame, tuple(quote.evidence for quote in cell.quotes) + cell.calculations), checked
    if verified:
        bound = [quote for quote in verified if pack.item(quote.evidence).binds(cell.option)]
        party = pack.item((bound or verified)[0].evidence).party
        return "verified", party, pack.cell_handles(state.frame, tuple(quote.evidence for quote in verified)), checked
    if _rests_on_calculations(state, cell):
        return "calculation", NEUTRAL, pack.cell_handles(state.frame, cell.calculations), checked
    return "unverified", UNBOUND, pack.cell_handles(state.frame, tuple(quote.evidence for quote in cell.quotes) + cell.calculations), checked


def _position(opening: Opening) -> Position:
    return Position(opening.ranking, tuple(zip(opening.ranking, opening.p_best)), opening.case)


def _record_opening(session, state: CouncilRunState, step, opening: Opening) -> None:
    letter, run_id, number = step.role_slot_id, state.run_id, step.round
    marked = set(step.result_json["salvage"]["unsupported"])
    for index, cell in enumerate(opening.cells):
        evidence, party, handles, checked = _cell_evidence(state, cell, f"$.cells[{index}]" in marked)
        session.add(CouncilCell(run_id=run_id, seat_id=letter, round=number, option_id=cell.option, criterion_id=cell.criterion, step_id=step.id,
                                verdict=cell.verdict, evidence=evidence, party=party, reason=cell.reason, handles=list(handles), decisive=cell.decisive))
        session.flush()
        for place, (quote, outcome) in enumerate(checked):
            session.add(CouncilQuote(id=f"{step.id}-c{index}-q{place}", run_id=run_id, seat_id=letter, round=number, step_id=step.id,
                                     option_id=cell.option, criterion_id=cell.criterion, handle=quote.evidence, text=quote.text, outcome=outcome))
    for index, finding in enumerate(opening.findings):
        calculations = tuple(state.pack.item(handle).text for handle in finding.calculations)
        for place, quote in enumerate(finding.quotes):
            outcome = verify(quote.text, state.pack.item(quote.evidence).text, finding.text, calculations)
            session.add(CouncilQuote(id=f"{step.id}-f{index}-q{place}", run_id=run_id, seat_id=letter, round=number, step_id=step.id,
                                     option_id=None, criterion_id=None, handle=quote.evidence, text=quote.text, outcome=outcome))
    if not opening.ranking:
        session.flush()
        return
    position = _position(opening)
    lean = dict(position.p_best)
    for rank, alternative in enumerate(position.ranking, 1):
        session.add(CouncilPosition(run_id=run_id, seat_id=letter, round=number, alternative=alternative, option_id=None if alternative == DEFER else alternative,
                                    step_id=step.id, rank=rank, p=lean.get(alternative)))
    session.flush()


def _used(state: CouncilRunState) -> list[str]:
    return sorted(step.id for step in state.steps if step.status == "succeeded")


def _opening_steps(session, state: CouncilRunState) -> list:
    found = []
    for step in state.steps:
        if step.status != "succeeded":
            continue
        if opening_packet(state.frame, state.pack, state.seat(step.role_slot_id).card).packet_sha256 != step.packet_sha256:
            raise CouncilStateError("An opening's packet is not the one its step was sent")
        found.append(step)
    integrity.verify_contributions(session, state.run_id, found)
    return found


def _seat_position(plan, positions: list, cells: list, openings: dict) -> Position | None:
    ranked = [row for row in positions if row.seat_id == plan.letter]
    if not ranked or plan.letter not in openings:
        return None
    lean = tuple((row.alternative, row.p) for row in ranked) if all(row.p is not None for row in ranked) else ()
    decisive = tuple((row.option_id, row.criterion_id) for row in cells if row.seat_id == plan.letter and row.decisive)
    return Position(tuple(row.alternative for row in ranked), lean, openings[plan.letter].case, decisive)


def _unknowns(openings: dict) -> tuple:
    return tuple(KnownUnknown(f"{letter}-U{index}", item.text, letter, item.options[0] if item.options else None,
                              item.criteria[0] if item.criteria else None)
                 for letter, opening in sorted(openings.items()) for index, item in enumerate(opening.unknowns, 1))


def _attestations(session, state: CouncilRunState) -> tuple:
    held = standing(state.frame, owner_attestations(session, state.run_id))
    return tuple(OwnerAttestation(*cell, "pass" if item.result == "supported" else item.result, item.attestation, item.valid_until) for cell, item in held.items())


def compile_board(session, state: CouncilRunState) -> Board:
    """The Board of the run's stored cells and positions, with each succeeded opening's statement and known unknowns and the
    owner's standing attestations (orchestration/council_store.py ``standing``), one that an option's costs are complete as a
    pass on its budget. Each succeeded opening is first checked against its seat's packet (CouncilStateError) and its
    contribution's seal (reports/integrity.py IntegrityFailure); CouncilStateError when ``state`` is not of exactly the type
    CouncilRunState."""
    if type(state) is not CouncilRunState:
        raise CouncilStateError("compile_board() takes a CouncilRunState")
    cells, positions, _ = stored_rows(session, state.run_id)
    openings = {step.role_slot_id: _contribution(step) for step in _opening_steps(session, state)}
    seats = tuple(Seat(plan.letter, plan.card.lens, plan.vendor, plan.model, position=_seat_position(plan, positions, cells, openings))
                  for plan in state.seats)
    board_cells = tuple(Cell(row.seat_id, row.option_id, row.criterion_id, row.verdict, row.reason, tuple(row.handles), row.evidence, row.party)
                        for row in cells)
    return Board(seats, board_cells, attestations=_attestations(session, state), unknowns=_unknowns(openings))


def _quotes(session, state: CouncilRunState) -> list[dict]:
    _, _, quotes = stored_rows(session, state.run_id)
    return [{"seat": item.seat_id, "option": item.option_id, "criterion": item.criterion_id, "handle": item.handle, "text": item.text,
             "outcome": item.outcome} for item in quotes]


def board_view(session, state: CouncilRunState) -> dict:
    """The run's Board as JSON (``compile_board``), its hash, and whether a decision is stored and the Board hash the newest
    one recorded; CouncilStateError when ``state`` is not of exactly the type CouncilRunState."""
    board = compile_board(session, state)
    recorded, _ = decision_rows(session, state.run_id)
    return {"run_id": state.run_id, "spec": state.spec.pin, "board_sha256": board_sha256(board), "decided": recorded is not None,
            "decision_board_sha256": recorded.board_sha256 if recorded is not None else None, "board": _plain(board), "quotes": _quotes(session, state)}


# --- the decision record ------------------------------------------------------------------------------------------------


def _plain(value: object) -> object:
    if is_dataclass(value):
        return {item.name: _plain(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, (tuple, list)):
        return [_plain(item) for item in value]
    if isinstance(value, (Decimal, date)):
        return str(value)
    if isinstance(value, Fraction):
        return f"{value.numerator}/{value.denominator}"
    return value


# The quotes that each succeeded opening gave for its cells, each checked in its item again. They come from the sealed openings and
# not from the quotes table, which nothing seals, because a later version of the record shows them again.
def _opening_quotes(state: CouncilRunState) -> list[dict]:
    return [{"seat": step.role_slot_id, "option": cell.option, "criterion": cell.criterion, "handle": quote.evidence, "text": quote.text, "outcome": outcome,
             "binds": state.pack.item(quote.evidence).binds(cell.option)}
            for step in state.steps if step.status == "succeeded" for cell in _contribution(step).cells
            for quote, outcome in _cell_evidence(state, cell, False)[-1]]


def _record(run, state: CouncilRunState, board: Board, decision: Decision, day: date) -> DecisionRecord:
    record, missing = build_record(state.frame, decision=_plain(decision), board=_plain(board), quotes=_opening_quotes(state), items=_plain(state.pack.items),
                                   spec=state.spec.pin, computed_from_step_ids=_used(state), valuation_date=day, limit=MAX_RECORD)
    for name, why in missing.items():
        logger.warning("Council run %s: the decision record has no section %s (%s)", run.id, name, why)
    return record


def _columns(record: DecisionRecord) -> dict:
    body = record.body()
    decision, spec = body["decision"], body["spec"]
    return {"spec_id": spec["spec_id"], "spec_hash": spec["spec_hash"], "rule_version": decision["rule_version"], "status": decision["status"],
            "recommended_option_id": decision["recommended"], "agreement": decision["agreement"], "readiness": decision["readiness"],
            "board_sha256": body["board_sha256"], "record_sha256": record.record_sha256, "record": record.document,
            "computed_from_step_ids": body["computed_from_step_ids"]}


def stored_record(session, state: CouncilRunState) -> DecisionRecord:
    """The run's newest stored decision record. CouncilStateError unless the stored text is a decision record, its row's other
    columns are those the record gives, its hash among them, and the hashes of the run's stored decisions, by version, are
    those of its ``decision.recorded`` events, in order."""
    row, hashes = decision_rows(session, state.run_id)
    journal = list(session.scalars(select(Event).where(Event.run_id == state.run_id, Event.event_type == RECORDED).order_by(Event.sequence)))
    try:
        record = DecisionRecord(row.record)
        same = (all(getattr(row, name) == value for name, value in _columns(record).items())
                and [event.payload["record_sha256"] for event in journal] == hashes)
    except (AttributeError, KeyError, TypeError, ValueError):
        same = False
    if not same:
        raise CouncilStateError("The stored decision is not the one the run's journal records")
    return record


# Decide ``board`` as of ``day``, for a meeting that started on ``recorded_on``, and store the record as decision ``version``.
def _store_decision(session, run, state: CouncilRunState, board: Board, *, version: int, day: date, recorded_on: date) -> DecisionRecord:
    decision = decide(state.frame, board, valuation_date=day, recorded_on=recorded_on)
    if decision.rule_version != state.spec.decision_rule or (len(board.voters) < state.spec.gates.quorum) != (decision.status == "insufficient_openings"):
        raise CouncilStateError("The decision does not follow the pinned spec's rule and quorum")
    record = _record(run, state, board, decision, day)
    session.add(CouncilDecision(run_id=run.id, version=version, **_columns(record)))
    session.flush()
    append_event(session, run, RECORDED, {"status": decision.status, "recommended": decision.recommended, "board_sha256": decision.board_sha256,
                                          "record_sha256": record.record_sha256})
    return record


def _decide(session, run, state: CouncilRunState) -> None:
    steps = _opening_steps(session, state)
    for step in steps:
        _record_opening(session, state, step, _contribution(step))
    append_event(session, run, "stage.settled", {"stage": OPENING, "succeeded": len(steps), "scheduled": len(state.steps)})
    _store_decision(session, run, state, compile_board(session, state), version=1, day=state.valuation_date, recorded_on=state.valuation_date)


# --- the clerk ------------------------------------------------------------------------------------------------------------


def clerk_repair(session, state: CouncilRunState, number: int) -> str:
    """The repair text that the clerk's request of round ``number`` carries: none in the first, and in the next what was
    refused in the answer of the round before, or nothing when checking that answer raised an error."""
    before = next((step for step in state.minutes if step.round == number - 1), None)
    if before is None:
        return ""
    return session.scalars(select(Attempt.response_json).where(Attempt.step_id == before.id)).first()["salvage"]["repair"]


def _ask_clerk(session, run, state: CouncilRunState) -> bool:
    stage = next((stage for stage in state.spec.stages if stage.stage == MINUTES), None)
    record = stored_record(session, state)
    if stage is None or record.body()["decision"]["status"] == "insufficient_openings":
        return False
    number = len(state.minutes) + 1
    try:
        repair = clerk_repair(session, state, number)
        packet, vendor = clerk_packet(state.frame, record, repair), clerk_vendor(state)
    except (SQLAlchemyError, *ENVIRONMENT_ERRORS):
        raise
    except Exception as error:  # noqa: BLE001 - the decision is stored, so a fault in the clerk's packet costs the clerk's call alone
        logger.warning("Council run %s: the clerk is not asked, because its packet could not be built (%s)", run.id, type(error).__name__)
        return False
    if state.minutes and not repair:
        return False
    _spawn(session, run, stage, packet, slot=CLERK, vendor=vendor, number=number)
    run.stage = MINUTES
    run.version += 1
    append_event(session, run, "stage.started", {"stage": MINUTES, "round": number, "roles": [CLERK]})
    return True


def _kept_minutes(session, state: CouncilRunState, record: DecisionRecord) -> Step | None:
    step = next((step for step in state.minutes if step.status == "succeeded"), None)
    if step is not None:
        integrity.verify_contributions(session, state.run_id, [step])
        if step.result_json["record_sha256"] != record.record_sha256:
            raise CouncilStateError("The clerk's minutes were chosen from another decision record")
    return step


def _minutes(state: CouncilRunState, record: DecisionRecord, step) -> dict:
    if step is None:
        return published(record, chosen=None, why=state.minutes[-1].error_code if state.minutes else NO_CLERK, clerk=None)
    model = next(plan.model for plan in state.seats if plan.vendor == step.provider)
    return published(record, chosen=step.result_json["choice"], why=None, clerk={"vendor": step.provider, "model": model, "step_id": step.id})


# --- publish --------------------------------------------------------------------------------------------------------------


def _seats(state: CouncilRunState, board: Board) -> list[dict]:
    voters = {seat.letter for seat in board.voters}
    steps = {step.role_slot_id: step for step in state.steps}
    return [{"seat": plan.letter, "lens": plan.card.lens, "vendor": plan.vendor, "model": plan.model, "status": steps[plan.letter].status,
             "error_code": steps[plan.letter].error_code, "voted": plan.letter in voters} for plan in state.seats]


def _single(board: Board) -> dict | None:
    voters = board.voters
    if len(voters) != 1:
        return None
    seat = voters[0]
    return {"seat": seat.letter, "lens": seat.lens, "ranking": list(seat.position.ranking), "statement": seat.position.statement,
            "label": "One adviser's position only: it is shown, but it is not a decision."}


def _outcome(decided: str, board: Board, seats: int, reason: str | None) -> tuple[str, str]:
    voters = len(board.voters)
    if reason is not None:
        return ("completed_with_limitations" if voters else "failed"), reason
    if decided == "insufficient_openings":
        return ("completed_with_limitations" if voters else "failed"), "insufficient_openings"
    return ("completed", "protocol_complete") if voters == seats else ("completed_with_limitations", "openings_incomplete")


# The stored record and the Board it was computed from, compiled again.
def _verified(session, state: CouncilRunState) -> tuple[DecisionRecord, Board]:
    record, board = stored_record(session, state), compile_board(session, state)
    body = record.body()
    if board_sha256(board) != body["board_sha256"] or _used(state) != body["computed_from_step_ids"]:
        raise CouncilStateError("The stored decision was not computed from the run's stored openings")
    return record, board


# Store ``record`` as report version ``version`` with ``facts``, what it says of the run and its seats, sealed on ``event``, whose
# payload also holds ``more``.
def _store_report(session, run, record: DecisionRecord, *, version: int, facts: dict, minutes: dict, event: str, more: dict) -> None:
    body, report_id = record.body(), new_id("report")
    decided = body["decision"]
    content = {**body, "kind": KIND, "id": report_id, "run_id": run.id, "version": version, "event_cutoff": run.event_sequence + 1, **facts,
               "record_sha256": record.record_sha256, "minutes": minutes}
    digest = integrity.digest(content)
    report = ReportVersion(id=report_id, run_id=run.id, version=version, event_cutoff=run.event_sequence + 1, content=content, content_sha256=digest,
                           created_at=utcnow())
    session.add(report)
    run.report_version = version
    sealed_on = append_event(session, run, event, {"report_id": report_id, "version": version, "kind": KIND, "execution_status": facts["execution_status"],
                                                   "status": decided["status"], "readiness": decided["readiness"], "simulated": facts["simulated"],
                                                   "content_sha256": digest, **more})
    integrity.seal_report_version(session, report, event=sealed_on)


def _publish(session, run, state: CouncilRunState, *, reason: str | None = None) -> None:
    record, board = _verified(session, state)
    clerk = _kept_minutes(session, state, record)
    if state.minutes:
        append_event(session, run, "stage.settled", {"stage": MINUTES, "succeeded": 0 if clerk is None else 1, "scheduled": len(state.minutes)})
    status, stop = _outcome(record.body()["decision"]["status"], board, len(state.seats), reason)
    _end(run, status, stop)
    facts = {"simulated": state.simulated, "execution_status": status, "stop_reason": stop, "seats": _seats(state, board), "single_position": _single(board)}
    _store_report(session, run, record, version=run.report_version + 1, facts=facts, minutes=_minutes(state, record, clerk), event="report.published", more={})


# --- ending a run -------------------------------------------------------------------------------------------------------


def _skip_unsettled(session, run, code: str) -> None:
    for step in read_saved_steps(session, select(Step).where(Step.run_id == run.id, Step.status.in_(UNSETTLED))):
        step.status, step.error_code = "skipped", code
        step.lease_owner, step.lease_expires_at = None, None


def _end(run, status: str, stop: str) -> None:
    try:
        freeze_active(run)
    except BudgetDenied:
        run.active_started_at = None
    run.status, run.stop_reason, run.stage = status, stop, "finished"
    run.version += 1


def _stop(session, run, status: str, stop: str, event: str) -> None:
    _skip_unsettled(session, run, stop)
    _end(run, status, stop)
    release_unused_finish(session, run)
    append_event(session, run, event, {"status": status, "stop_reason": stop})


def finalize(session, run, *, reason: str | None = None, status: str | None = None) -> None:
    """End a council run that has not ended and whose meeting exists and is not deleted; its unsettled steps are skipped.
    When orchestration/budget.py checked_finish_hold or validate_run_ledger refuses its ledger, it ends failed (cancelled
    when its owner asked to stop) with stop reason ledger_integrity_failed, and releases none of its holds. Otherwise its
    unused finish money is released and it ends: cancelled with no report when its owner asked to stop; failed with no
    decision when its pin names no released spec or its meeting was not framed; and otherwise with its decision, stored or
    else computed from the openings that succeeded, published without asking the clerk, with stop reason ``reason``
    (protocol_complete when None), completed_with_limitations when a seat voted and failed when none did. ``status`` is
    taken for finalize_run's signature and not read."""
    meeting = session.get(Meeting, run.meeting_id)
    if run.status in TERMINAL or meeting is None or meeting.deleted_at:
        return
    try:
        checked_finish_hold(session, run, lock=True)
        validate_run_ledger(list(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run.id))),
                            simulated=CouncilRunState.simulated_run(run))
    except BudgetDenied:
        run.execution_fence += 1
        _skip_unsettled(session, run, "ledger_integrity_failed")
        _end(run, "cancelled" if run.status == "cancel_requested" else "failed", "ledger_integrity_failed")
        append_event(session, run, "run.accounting_unavailable", {"status": run.status})
        return
    if run.status == "cancel_requested":
        _stop(session, run, "cancelled", reason or run.stop_reason or "user_cancellation", "run.cancelled")
        return
    stop = reason or "protocol_complete"
    if not CouncilRunState.pinned(run):
        _stop(session, run, "failed", stop, "run.stopped")
        return
    state = CouncilRunState.load(session, run)
    if not state.framed:
        _stop(session, run, "failed", stop, "run.stopped")
        return
    _skip_unsettled(session, run, stop)
    if not state.decided:
        _decide(session, run, state)
    _publish(session, run, state, reason=stop)
    release_unused_finish(session, run)


def _apply(session, run, state: CouncilRunState) -> None:
    action = next_action(state)
    if action == "frame":
        if refusal(state.spec) is not None:
            _stop(session, run, "failed", UNSUPPORTED, "run.stopped")
            return
        _frame(session, run, state)
    elif action == "wait":
        _recover_intents(session, run, state)
    else:
        if action == "decide":
            _decide(session, run, state)
        if action == "publish" or not _ask_clerk(session, run, state):
            _publish(session, run, state)
            release_unused_finish(session, run)


def advance(session, run) -> None:
    """Admit a council run, then take its next action (see the module's docstring); ``finalize`` a run whose owner asked
    to stop, and leave as it is a run that has ended or awaits its owner's input. A denial (BudgetDenied) ends the run
    through ``finalize`` with the denial as its reason, but a pause (orchestration/admission.py PAUSES) leaves it
    waiting."""
    if run.status == "cancel_requested":
        finalize(session, run)
    elif run.status not in TERMINAL and run.status != "awaiting_input":
        try:
            if admit_run(session, run):
                _apply(session, run, CouncilRunState.load(session, run))
            else:
                enqueue(session, run, due_at=utcnow() + ADMISSION_RETRY)
        except BudgetDenied as denial:
            if str(denial) not in PAUSES:
                finalize(session, run, reason=str(denial))
