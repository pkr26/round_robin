"""The worker's council steps (IMPROVEMENT_PLAN 3.4 T1 and T2): the request of an opening, the receipt of its answer, and
the simulated advisers of a simulated council run.

- ``opening_request`` builds an opening step's CouncilRequest (providers/scripted_council.py) from the run's state: the
  seat's card, the pinned stage's output cap and effort, and a timeout that is the least of the stage's time ceiling and
  the spec's active time left after ``margin``. BudgetDenied when the packet is not the one the step was spawned with, or
  the request's contract's schema does not hash to the stage's pin (invalid_frozen_inputs); when the run's openings have
  made the stage's calls already (step_call_limit); when the timeout would be under ``floor`` (deadline_infeasible); or
  when the run's active clock started more than a second after now (clock_regression, orchestration/budget.py
  active_elapsed).
- ``kept_opening`` salvages the answer's text in the request's scope (deliberation/salvage.py), whatever adapter wrote it,
  and gives the contribution's record, or None when salvage keeps no opening, and the salvage's record.
- ``simulated_advisers`` is the adapter a simulated council run's openings are sent to when no adapter is given: each
  seat ranks DEFER first and rates each option on each criterion unknown, citing nothing in those cells
  (deliberation/simulator.py's oracle persona with the truth DEFERRING), so such a meeting recommends no option
  (deliberation/vote.py rules 2 to 4).
"""

from __future__ import annotations

from collections import Counter
import hashlib

from round_robin.database.models import Run, Step
from round_robin.deliberation.packets import opening_packet
from round_robin.deliberation.salvage import salvage
from round_robin.deliberation.schemas import dump, schema_bytes
from round_robin.deliberation.scripts import SEATS, _number
from round_robin.deliberation.simulator import Script, ScriptedSeat, Truth
from round_robin.deliberation.spec import MAX_ACTIVE_SECONDS
from round_robin.domain.frame import DEFER
from round_robin.providers.base import ProviderResult
from round_robin.providers.scripted_council import CouncilRequest, ScriptedCouncilProvider

from .budget import BudgetDenied, active_elapsed
from .council_store import OPENING, CouncilRunState, CouncilStateError, checked_row, refusing

__all__ = ["kept_opening", "opening_request", "simulated_advisers"]

#: The truth of a simulated adviser: it ranks DEFER first and holds no reading.
DEFERRING = Truth((DEFER,))


def opening_request(state: CouncilRunState, run, step, *, margin: float, floor: float) -> CouncilRequest:
    """The request of an opening step (see the module's docstring). CouncilStateError unless ``state`` is a CouncilRunState,
    ``run`` a Run row and ``step`` a Step row (orchestration/council_store.py checked_row), and ``margin`` a number from 0
    and ``floor`` one above 0, each an int or a float, neither above deliberation/spec.py MAX_ACTIVE_SECONDS."""
    if (type(state) is not CouncilRunState or not _number(margin, (int, float), 0, MAX_ACTIVE_SECONDS)
            or not _number(floor, (int, float), 0, MAX_ACTIVE_SECONDS, above=True)):
        raise CouncilStateError("opening_request() takes a CouncilRunState, a margin and a floor in seconds")
    run, step = checked_row(run, Run), checked_row(step, Step)
    seat = state.seat(step.role_slot_id)
    stage = state.spec.stage(OPENING)
    if opening_packet(state.frame, state.pack, seat.card).packet_sha256 != step.packet_sha256:
        raise BudgetDenied("invalid_frozen_inputs")
    if sum(item.calls for item in state.steps) >= stage.calls:
        raise BudgetDenied("step_call_limit")
    left = state.spec.active_seconds - active_elapsed(run) - margin
    if left < floor:
        raise BudgetDenied("deadline_infeasible")
    request = CouncilRequest(run.id, step.id, OPENING, seat.letter, state.frame, state.pack, stage.max_output_tokens, min(stage.ceiling_seconds, left),
                             card=seat.card, reasoning_effort=stage.effort)
    if hashlib.sha256(schema_bytes(request.contract)).hexdigest() != stage.contract_sha256:
        raise BudgetDenied("invalid_frozen_inputs")
    return request


@refusing
def kept_opening(request: CouncilRequest, result: ProviderResult) -> tuple[dict | None, dict]:
    """The contribution's record and the salvage's record of an answer (see the module's docstring): an answer whose text is
    not of exactly the type str is salvaged as empty text. CouncilStateError unless ``request`` is a CouncilRequest and
    ``result`` a ProviderResult, each of exactly its type."""
    if type(request) is not CouncilRequest or type(result) is not ProviderResult:
        raise CouncilStateError("kept_opening() takes a CouncilRequest and a ProviderResult")
    answer = result.raw_text if type(result.raw_text) is str else ""
    kept = salvage(request.contract, request.scope, answer)
    record = {"rules": dict(sorted(Counter(item.rule for item in kept.actions).items())), "repair": kept.repair(),
              "unsupported": list(kept.unsupported), "not_assessed": [list(pair) for pair in kept.not_assessed], "tokens": kept.tokens,
              "target": kept.target}
    if not kept.kept:
        return None, record
    return {"contract": request.contract, "contribution": dump(kept.contribution), "salvage": record, "usage": result.usage, "simulated": result.simulated,
            "actual_provider": result.actual_provider, "actual_model": result.actual_model}, record


def simulated_advisers(provider: str) -> ScriptedCouncilProvider:
    """The simulated advisers' adapter for ``provider`` (see the module's docstring)."""
    return ScriptedCouncilProvider(provider, seats={letter: ScriptedSeat(letter, Script("oracle", DEFERRING), 0) for letter in SEATS})
