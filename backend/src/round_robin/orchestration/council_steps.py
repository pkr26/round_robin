"""The worker's council steps (IMPROVEMENT_PLAN 3.4 T1 and T2): the request of an opening or of the clerk's minutes, the
receipt of its answer, and the simulated advisers of a simulated council run.

- ``opening_request`` builds an opening step's CouncilRequest (providers/scripted_council.py) from the run's state: the
  seat's card, the pinned stage's output cap and effort, and a timeout that is the least of the stage's time ceiling and
  the spec's active time left after ``margin``. BudgetDenied when the packet is not the one the step was spawned with, or
  the request's contract's schema does not hash to the stage's pin (invalid_frozen_inputs); when the run's openings have
  made the stage's calls already (step_call_limit); when the timeout would be under ``floor`` (deadline_infeasible); or
  when the run's active clock started more than a second after now (clock_regression, orchestration/budget.py
  active_elapsed). ProviderFailure, not sent, when the call does not fit what the seat's model can take
  (deliberation/packets.py ``unfit``, which preflight and the adapter ask too): reasoning_effort_unsupported for the
  effort, and context_limit for any other limit.
- ``minutes_request`` builds a clerk's step's CouncilRequest in the same way, its calls counted over both rounds against
  the stage's calls and repairs, from the stored decision record (orchestration/council.py stored_record). It computes the
  decision again from the Board and refuses, with the log naming what differs, a decision whose outcome or wording is not
  the record's, a vendor that is not the step's and a packet that is not the one the step was spawned with
  (invalid_frozen_inputs). Its call must fit the model of its vendor's seat.
- ``kept_opening`` salvages the answer's text in the request's scope (deliberation/salvage.py), whatever adapter wrote it,
  and gives the contribution's record, or None when salvage keeps no opening, and the salvage's record. ``kept_minutes``
  does the same with the minutes, which deliberation/minutes.py ``judged`` must also let stand; their record holds what
  the clerk chose and the decision record's hash, and none of the clerk's text but what the salvage's record quotes.
- ``simulated_advisers`` is the adapter a simulated council run's steps are sent to when no adapter is given: each seat
  ranks DEFER first and rates each option on each criterion unknown, citing nothing in those cells
  (deliberation/simulator.py's oracle persona with the truth DEFERRING), so such a meeting recommends no option
  (deliberation/vote.py rules 2 to 4); and its clerk copies the first sentences of each list.
"""

from __future__ import annotations

from collections import Counter
import hashlib
import logging

from round_robin.database.models import Run, Step
from round_robin.deliberation.decide import decide
from round_robin.deliberation.minutes import choice, clerk_packet, judged
from round_robin.deliberation.packets import opening_packet, unfit
from round_robin.deliberation.salvage import Salvage, salvage
from round_robin.deliberation.schemas import dump, schema_bytes
from round_robin.deliberation.scripts import SEATS, _number
from round_robin.deliberation.simulator import Script, ScriptedSeat, Truth
from round_robin.deliberation.spec import MAX_ACTIVE_SECONDS, Stage
from round_robin.domain.capacity import CapacityModel
from round_robin.domain.frame import DEFER
from round_robin.providers.base import ProviderFailure, ProviderResult
from round_robin.providers.scripted_council import CLERK, CouncilRequest, ScriptedCouncilProvider

from .budget import BudgetDenied, active_elapsed
from .council import _plain, clerk_repair, compile_board, stored_record
from .council_store import MINUTES, OPENING, CouncilRunState, CouncilStateError, checked_row, clerk_vendor, refusing

__all__ = ["kept_minutes", "kept_opening", "minutes_request", "opening_request", "simulated_advisers"]

logger = logging.getLogger(__name__)
#: The truth of a simulated adviser: it ranks DEFER first and holds no reading.
DEFERRING = Truth((DEFER,))


def _checked(call: str, state, margin, floor) -> None:
    if (type(state) is not CouncilRunState or not _number(margin, (int, float), 0, MAX_ACTIVE_SECONDS)
            or not _number(floor, (int, float), 0, MAX_ACTIVE_SECONDS, above=True)):
        raise CouncilStateError(f"{call}() takes a CouncilRunState, a margin and a floor in seconds")


def _timeout(state: CouncilRunState, run, stage: Stage, steps: tuple, *, margin: float, floor: float) -> float:
    if sum(item.calls for item in steps) >= stage.calls + stage.repairs:
        raise BudgetDenied("step_call_limit")
    left = state.spec.active_seconds - active_elapsed(run) - margin
    if left < floor:
        raise BudgetDenied("deadline_infeasible")
    return min(stage.ceiling_seconds, left)


def _sendable(request: CouncilRequest, stage: Stage, capacity: CapacityModel) -> CouncilRequest:
    if hashlib.sha256(schema_bytes(request.contract)).hexdigest() != stage.contract_sha256:
        raise BudgetDenied("invalid_frozen_inputs")
    broken = unfit(request.pack, request.packet(), capacity, cap=request.max_output_tokens, effort=request.reasoning_effort)
    if broken is not None:
        raise ProviderFailure("reasoning_effort_unsupported" if broken.limit == "effort" else "context_limit", may_have_sent=False)
    return request


def opening_request(state: CouncilRunState, run, step, *, margin: float, floor: float) -> CouncilRequest:
    """The request of an opening step (see the module's docstring). CouncilStateError unless ``state`` is a CouncilRunState,
    ``run`` a Run row and ``step`` a Step row (orchestration/council_store.py checked_row), and ``margin`` a number from 0
    and ``floor`` one above 0, each an int or a float, neither above deliberation/spec.py MAX_ACTIVE_SECONDS."""
    _checked("opening_request", state, margin, floor)
    run, step = checked_row(run, Run), checked_row(step, Step)
    seat = state.seat(step.role_slot_id)
    stage = state.spec.stage(OPENING)
    if opening_packet(state.frame, state.pack, seat.card).packet_sha256 != step.packet_sha256:
        raise BudgetDenied("invalid_frozen_inputs")
    timeout = _timeout(state, run, stage, state.steps, margin=margin, floor=floor)
    return _sendable(CouncilRequest(run.id, step.id, OPENING, seat.letter, state.frame, state.pack, stage.max_output_tokens, timeout, card=seat.card,
                                    reasoning_effort=stage.effort), stage, seat.capacity)


def minutes_request(session, state: CouncilRunState, run, step, *, margin: float, floor: float) -> CouncilRequest:
    """The request of a clerk's step (see the module's docstring), for the arguments ``opening_request`` takes."""
    _checked("minutes_request", state, margin, floor)
    run, step = checked_row(run, Run), checked_row(step, Step)
    stage, record = state.spec.stage(MINUTES), stored_record(session, state)
    decision = decide(state.frame, compile_board(session, state), valuation_date=state.valuation_date)
    packet, stored = clerk_packet(state.frame, record, clerk_repair(session, state, step.round)), record.body()["decision"]
    checks = (("the decision's outcome", [*decision.outcome] == [stored["status"], stored["recommended"]]), ("the decision's wording", _plain(decision) == stored),
              ("the vendor", step.provider == clerk_vendor(state)), ("the packet", packet.packet_sha256 == step.packet_sha256))
    differs = next((name for name, same in checks if not same), None)
    if differs is not None:
        logger.warning("Council run %s: the clerk's call is refused, because %s is not the stored one", run.id, differs)
        raise BudgetDenied("invalid_frozen_inputs")
    timeout = _timeout(state, run, stage, state.minutes, margin=margin, floor=floor)
    capacity = next(seat.capacity for seat in state.seats if seat.vendor == step.provider)
    return _sendable(CouncilRequest(run.id, step.id, MINUTES, CLERK, state.frame, state.pack, stage.max_output_tokens, timeout, decision=decision,
                                    reasoning_effort=stage.effort, clerk_packet=packet), stage, capacity)


def _salvaged(request: CouncilRequest, result: ProviderResult) -> Salvage:
    return salvage(request.contract, request.scope, result.raw_text if type(result.raw_text) is str else "")


def _salvage_record(kept: Salvage) -> dict:
    return {"rules": dict(sorted(Counter(item.rule for item in kept.actions).items())), "repair": kept.repair(),
            "unsupported": list(kept.unsupported), "not_assessed": [list(pair) for pair in kept.not_assessed], "tokens": kept.tokens,
            "target": kept.target}


def _provenance(result: ProviderResult) -> dict:
    return {"usage": result.usage, "simulated": result.simulated, "actual_provider": result.actual_provider, "actual_model": result.actual_model}


@refusing
def kept_opening(request: CouncilRequest, result: ProviderResult) -> tuple[dict | None, dict]:
    """The contribution's record and the salvage's record of an answer (see the module's docstring): an answer whose text is
    not of exactly the type str is salvaged as empty text. CouncilStateError unless ``request`` is a CouncilRequest and
    ``result`` a ProviderResult, each of exactly its type."""
    if type(request) is not CouncilRequest or type(result) is not ProviderResult:
        raise CouncilStateError("kept_opening() takes a CouncilRequest and a ProviderResult")
    kept = _salvaged(request, result)
    record = _salvage_record(kept)
    if not kept.kept:
        return None, record
    return {"contract": request.contract, "contribution": dump(kept.contribution), "salvage": record, **_provenance(result)}, record


@refusing
def kept_minutes(request: CouncilRequest, result: ProviderResult) -> tuple[dict | None, dict]:
    """The same two records of a clerk's answer. CouncilStateError unless ``request`` is a CouncilRequest with a clerk's
    packet and ``result`` a ProviderResult, each of exactly its type."""
    if type(request) is not CouncilRequest or request.clerk_packet is None or type(result) is not ProviderResult:
        raise CouncilStateError("kept_minutes() takes a CouncilRequest with a clerk's packet and a ProviderResult")
    decided = request.clerk_packet.record
    kept, stands = judged(decided, _salvaged(request, result))
    record = _salvage_record(kept)
    if not stands:
        return None, record
    return {"contract": request.contract, "choice": choice(decided, kept.contribution), "record_sha256": decided.record_sha256, "salvage": record,
            **_provenance(result)}, record


def simulated_advisers(provider: str) -> ScriptedCouncilProvider:
    """The simulated advisers' adapter for ``provider`` (see the module's docstring)."""
    seats = {letter: ScriptedSeat(letter, Script("oracle", DEFERRING), 0) for letter in SEATS}
    return ScriptedCouncilProvider(provider, seats=seats, clerk=seats[SEATS[0]])
