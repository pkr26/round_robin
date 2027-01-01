"""The Council-Quick executor (IMPROVEMENT_PLAN 2.4 R1 and C1, 2.5 and 3.4 T3): the transition of a council run.

orchestration/controller.py advance_run and finalize_run hand a council run (orchestration/council_store.py is_council) to
``advance`` and ``finalize``. ``advance`` admits the run as advance_run does (orchestration/admission.py admit_run, which
checks it with check_eligible first), then takes the action ``next_action`` names:

- ``frame``: store the spec, the Frame's rows and the seats, and spawn one opening step for each seat of the spec (stage
  opening, round 1, the seat's letter as its role slot), each with its contract and its packet's SHA-256; or, when
  ``refusal`` names what the spec states that this executor does not apply, end the run failed with stop reason
  protocol_spec_unsupported;
- ``wait``: queue an execution again for each pending opening that has no execution intention pending or published in
  the outbox;
- ``decide`` (C1): verify the quotes of each succeeded opening (deliberation/quotes.py), store its cells, positions and
  quotes, compile the Board (``compile_board``), decide it (deliberation/decide.py) and store the decision; then
  ``publish``;
- ``publish``: store a report version of kind ``KIND``, sealed at publication (reports/integrity.py, ADR 0012), which
  records the run's valuation date and the Frame's timezone with the decision, and end the run: completed when each seat
  voted, completed_with_limitations when a seat did not vote or too few did, and failed when none did.

A cell's evidence is verified when one of its quotes verifies in its item, its party then that of the first such item
that may bind the cell's option (deliberation/agenda.py EvidenceItem.binds), else of the first such item; a calculation,
neutral, when it cites one and none of its quotes verifies; and otherwise unverified and unbound, which it also is when
salvage marked it unsupported.
"""

from __future__ import annotations

from dataclasses import fields, is_dataclass
from datetime import date
from decimal import Decimal
from fractions import Fraction
import hashlib
import json

from sqlalchemy import select

from round_robin.database.council_models import CouncilCell, CouncilDecision, CouncilPosition, CouncilQuote, record_spec
from round_robin.database.models import BudgetOperation, Meeting, Outbox, ReportVersion, Step, utcnow
from round_robin.database.services import append_event, enqueue, new_id
from round_robin.deliberation.board import Board, Cell, KnownUnknown, Position, Seat, board_sha256
from round_robin.deliberation.decide import decide
from round_robin.deliberation.packets import opening_packet
from round_robin.deliberation.quotes import VERIFIED, verify
from round_robin.deliberation.schemas import Opening
from round_robin.deliberation.spec import ProtocolSpec
from round_robin.domain.frame import DEFER, NEUTRAL, UNBOUND
from round_robin.providers.base import MAX_OUTPUT_TOKENS_CEILING, MAX_STAGE_TIMEOUT_SECONDS
from round_robin.reports import integrity

from .admission import ADMISSION_RETRY, PAUSES, TERMINAL, admit_run
from .budget import BudgetDenied, checked_finish_hold, freeze_active, release_unused_finish, validate_run_ledger
from .council_store import OPENING, CouncilRunState, CouncilStateError, record_frame, refusing, stored_rows
from .saved_state import read_saved_steps

__all__ = ["KIND", "SETTLED", "advance", "board_view", "compile_board", "finalize", "next_action", "refusal"]

#: The kind of a council report version.
KIND = "council-decision-v1"
#: The statuses of a step that has settled.
SETTLED = frozenset({"succeeded", "failed", "skipped"})
UNSETTLED = ("pending", "claimed", "authorized")
UNSUPPORTED = "protocol_spec_unsupported"


@refusing
def refusal(spec: ProtocolSpec) -> str | None:
    """What ``spec`` states that this executor does not apply, or None: a depth other than quick, a stage other than the
    opening, an owner pause, a repair or a failover, an output cap above providers/base.py MAX_OUTPUT_TOKENS_CEILING, or a
    time ceiling above its MAX_STAGE_TIMEOUT_SECONDS. CouncilStateError when ``spec`` is not of exactly the type
    ProtocolSpec."""
    if type(spec) is not ProtocolSpec:
        raise CouncilStateError("refusal() takes a ProtocolSpec")
    if spec.depth != "quick":
        return f"the {spec.depth} depth"
    if spec.gates.owner_pauses:
        return "owner pauses"
    for stage in spec.stages:
        if stage.stage != OPENING:
            return f"the {stage.stage} stage"
        if stage.repairs or stage.failovers:
            return "repairs and failovers"
        if stage.max_output_tokens > MAX_OUTPUT_TOKENS_CEILING or stage.ceiling_seconds > MAX_STAGE_TIMEOUT_SECONDS:
            return "an output cap or a time ceiling above the worker's"
    return None


@refusing
def next_action(state: CouncilRunState) -> str:
    """The action for the state of a council run that has not ended (see the module's docstring): frame while its frame
    rows are not stored, wait while an opening step has not settled, decide while no decision is stored, and otherwise
    publish. CouncilStateError when ``state`` is not of exactly the type CouncilRunState."""
    if type(state) is not CouncilRunState:
        raise CouncilStateError("next_action() takes a CouncilRunState")
    if not state.framed:
        return "frame"
    if any(step.status not in SETTLED for step in state.steps):
        return "wait"
    return "publish" if state.decided else "decide"


# --- frame and wait ---------------------------------------------------------------------------------------------------


def _frame(session, run, state: CouncilRunState) -> None:
    record_spec(session, state.spec)
    record_frame(session, state)
    stage = state.spec.stage(OPENING)
    existing = {step.role_slot_id for step in state.steps}
    letters = []
    for seat in state.seats:
        if seat.letter in existing:
            continue
        packet = opening_packet(state.frame, state.pack, seat.card)
        step = Step(id=new_id("step"), run_id=run.id, stage=OPENING, round=1, stage_iteration=0, role_slot_id=seat.letter,
                    provider=seat.vendor, status="pending", calls=0, infrastructure_claims=0, generation=run.recovery_generation,
                    contract_version=stage.contract, packet_sha256=packet.packet_sha256)
        session.add(step)
        session.flush()
        enqueue(session, run, "execute", step_id=step.id)
        letters.append(seat.letter)
    run.stage = OPENING
    run.version += 1
    append_event(session, run, "stage.started", {"stage": OPENING, "roles": letters})


def _recover_intents(session, run, state: CouncilRunState) -> None:
    for step in state.steps:
        if step.status != "pending":
            continue
        intent = session.scalar(select(Outbox.id).where(Outbox.run_id == run.id, Outbox.step_id == step.id, Outbox.kind == "execute",
                                                        Outbox.status.in_(["pending", "published"])).limit(1))
        if intent is None:
            enqueue(session, run, "execute", step_id=step.id)


# --- C1: the openings' rows and the Board -------------------------------------------------------------------------------


def _contribution(step) -> Opening:
    return Opening.model_validate_json(step.result_json["contribution"])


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
    if cell.calculations:
        return "calculation", NEUTRAL, pack.cell_handles(state.frame, cell.calculations), checked
    return "unverified", UNBOUND, pack.cell_handles(state.frame, tuple(quote.evidence for quote in cell.quotes)), checked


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


def compile_board(session, state: CouncilRunState) -> Board:
    """The Board of the run's stored cells and positions, with each succeeded opening's statement and known unknowns. Each
    succeeded opening is first checked against its seat's packet (CouncilStateError) and its contribution's seal
    (reports/integrity.py IntegrityFailure); CouncilStateError when ``state`` is not of exactly the type CouncilRunState."""
    if type(state) is not CouncilRunState:
        raise CouncilStateError("compile_board() takes a CouncilRunState")
    cells, positions, _ = stored_rows(session, state.run_id)
    openings = {step.role_slot_id: _contribution(step) for step in _opening_steps(session, state)}
    seats = tuple(Seat(plan.letter, plan.card.lens, plan.vendor, plan.model, position=_seat_position(plan, positions, cells, openings))
                  for plan in state.seats)
    board_cells = tuple(Cell(row.seat_id, row.option_id, row.criterion_id, row.verdict, row.reason, tuple(row.handles), row.evidence, row.party)
                        for row in cells)
    return Board(seats, board_cells, unknowns=_unknowns(openings))


def board_view(session, state: CouncilRunState) -> dict:
    """The run's Board as JSON (``compile_board``), its hash, and whether a decision is stored and the Board hash it
    recorded; CouncilStateError when ``state`` is not of exactly the type CouncilRunState."""
    board = compile_board(session, state)
    recorded = session.get(CouncilDecision, (state.run_id, 1))
    _, _, quotes = stored_rows(session, state.run_id)
    return {"run_id": state.run_id, "spec": state.spec.pin, "board_sha256": board_sha256(board), "decided": recorded is not None,
            "decision_board_sha256": recorded.board_sha256 if recorded is not None else None, "board": _plain(board),
            "quotes": [{"seat": item.seat_id, "option": item.option_id, "criterion": item.criterion_id, "handle": item.handle, "text": item.text,
                        "outcome": item.outcome} for item in quotes]}


# --- decide and publish -------------------------------------------------------------------------------------------------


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


def _decide(session, run, state: CouncilRunState) -> None:
    steps = _opening_steps(session, state)
    for step in steps:
        _record_opening(session, state, step, _contribution(step))
    board = compile_board(session, state)
    decision = decide(state.frame, board, valuation_date=state.valuation_date)
    if decision.rule_version != state.spec.decision_rule or (len(board.voters) < state.spec.gates.quorum) != (decision.status == "insufficient_openings"):
        raise CouncilStateError("The decision does not follow the pinned spec's rule and quorum")
    used = sorted(step.id for step in steps)
    record = json.dumps({"decision": _plain(decision), "computed_from_step_ids": used, "spec": state.spec.pin}, sort_keys=True, separators=(",", ":"),
                        ensure_ascii=False)
    session.add(CouncilDecision(run_id=run.id, version=1, spec_id=state.spec.spec_id, spec_hash=state.spec.spec_hash, rule_version=decision.rule_version,
                                status=decision.status, recommended_option_id=decision.recommended, agreement=decision.agreement,
                                readiness=decision.readiness, board_sha256=board_sha256(board), record_sha256=hashlib.sha256(record.encode()).hexdigest(),
                                record=record, computed_from_step_ids=used))
    session.flush()
    append_event(session, run, "stage.settled", {"stage": OPENING, "succeeded": len(steps), "scheduled": len(state.steps)})
    append_event(session, run, "decision.recorded", {"status": decision.status, "recommended": decision.recommended, "board_sha256": board_sha256(board)})


STATUS_WORDS = {"consensus": "Consensus", "majority": "Majority", "split": "Split", "needs_evidence": "Needs evidence",
                "no_feasible_option": "No option meets the must-haves", "insufficient_openings": "Too few advisers' openings"}


def _headline(state: CouncilRunState, row) -> str:
    words = STATUS_WORDS[row.status]
    if row.recommended_option_id is None:
        return words
    return f"{words} {row.agreement} for {row.recommended_option_id}: {state.frame.option(row.recommended_option_id).label}"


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


def _outcome(row, board: Board, seats: int, reason: str | None) -> tuple[str, str]:
    voters = len(board.voters)
    if reason is not None:
        return ("completed_with_limitations" if voters else "failed"), reason
    if row.status == "insufficient_openings":
        return ("completed_with_limitations" if voters else "failed"), "insufficient_openings"
    return ("completed", "protocol_complete") if voters == seats else ("completed_with_limitations", "openings_incomplete")


def _publish(session, run, state: CouncilRunState, *, reason: str | None = None) -> None:
    row = session.get(CouncilDecision, (run.id, 1))
    board = compile_board(session, state)
    status, stop = _outcome(row, board, len(state.seats), reason)
    _end(run, status, stop)
    report_id, version = new_id("report"), run.report_version + 1
    content = {"kind": KIND, "id": report_id, "run_id": run.id, "version": version, "event_cutoff": run.event_sequence + 1, "simulated": state.simulated,
               "valuation_date": state.valuation_date.isoformat(), "valuation_timezone": state.frame.timezone,
               "execution_status": status, "stop_reason": stop, "spec": state.spec.pin, "decision": json.loads(row.record)["decision"],
               "record_sha256": row.record_sha256, "board_sha256": row.board_sha256, "computed_from_step_ids": list(row.computed_from_step_ids),
               "seats": _seats(state, board), "single_position": _single(board),
               "minutes": {"template": True, "headline": _headline(state, row)}}
    digest = integrity.digest(content)
    report = ReportVersion(id=report_id, run_id=run.id, version=version, event_cutoff=run.event_sequence + 1, content=content, content_sha256=digest,
                           created_at=utcnow())
    session.add(report)
    run.report_version = version
    published = append_event(session, run, "report.published", {"report_id": report_id, "version": version, "kind": KIND, "execution_status": status,
                                                                 "status": row.status, "readiness": row.readiness, "simulated": state.simulated,
                                                                 "content_sha256": digest})
    integrity.seal_report_version(session, report, event=published)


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
    unused finish money is released and it ends: cancelled with no decision when its owner asked to stop; failed with no
    decision when its pin names no released spec or its meeting was not framed; and otherwise with its decision computed
    from the openings that succeeded and published, with stop reason ``reason`` (protocol_complete when None),
    completed_with_limitations when a seat voted and failed when none did. ``status`` is taken for finalize_run's
    signature and not read."""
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
