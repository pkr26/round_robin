"""Decision records and the clerk's requests made without a database (rd-8-record-minutes-replays), for the tests of
decision/record.py, decision/build.py and deliberation/minutes.py. Not a test module: the tests import it, and it imports
no test module (IMPROVEMENT_PLAN 3.7, rule 4).

``recorded`` gives the record of a hand-made Board; ``scripted`` that of the Board which scripted seats' openings give, each
cell and quote read as orchestration/council.py reads a run's; and ``golden_records`` that of each golden case with two
oracle seats and its wrong seat. ``clerk_request`` is the request of a clerk on a record, ``judge`` what the worker keeps
of an answer to it, and ``true_answer`` the minutes the scripted oracle copies from its packet, as a JSON object.
"""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
import json
from types import SimpleNamespace

from backend.tests.council.council_support import VALUATION
from backend.tests.council.simulator_support import GOLDEN_MEETINGS, golden_scripts
from round_robin.database.council_models import MAX_RECORD
from round_robin.decision.build import build_record
from round_robin.decision.record import DecisionRecord
from round_robin.deliberation.agenda import build_pack
from round_robin.deliberation.board import Board, Cell, Seat
from round_robin.deliberation.decide import Decision, decide
from round_robin.deliberation.minutes import clerk_packet
from round_robin.deliberation.packets import NEUTRAL, opening_packet
from round_robin.deliberation.salvage import salvage
from round_robin.deliberation.schemas import OPENING
from round_robin.deliberation.simulator import Script, ScriptedSeat, Truth
from round_robin.deliberation.spec import SPECS
from round_robin.domain.frame import DEFER
from round_robin.orchestration import council, council_steps
from round_robin.providers.base import ProviderResult
from round_robin.providers.scripted_council import CLERK, CouncilRequest

PIN = SPECS["council-quick-v2"].pin


def built(frame, board, quotes=(), *, pack=None, day=VALUATION, limit: int = MAX_RECORD) -> tuple[DecisionRecord, dict, Decision]:
    """The record of ``board``'s decision, why each degraded section is missing, and the decision."""
    decision = decide(frame, board, valuation_date=day)
    pack = build_pack(frame, (), valuation_date=day) if pack is None else pack
    record, missing = build_record(frame, decision=council._plain(decision), board=council._plain(board), quotes=list(quotes), items=council._plain(pack.items),
                                   spec=PIN, computed_from_step_ids=["step_a", "step_b"], valuation_date=day, limit=limit)
    return record, missing, decision


def recorded(frame, board, quotes=(), **keywords) -> DecisionRecord:
    """The record of ``board``'s decision, which has each of its sections."""
    record, missing, _ = built(frame, board, quotes, **keywords)
    assert missing == {}, missing
    return record


def quote(seat: str, option: str, criterion: str, handle: str, text: str, outcome: str = "verified", *, binds: bool = True) -> dict:
    """A quote as the builder takes it."""
    return {"seat": seat, "option": option, "criterion": criterion, "handle": handle, "text": text, "outcome": outcome, "binds": binds}


def scripted(frame, pack, scripts: dict, seed: int = 0) -> tuple[DecisionRecord, Decision]:
    """The record and the Decision of the Board that the openings of ``scripts`` (a letter to a Script) give."""
    scope, state = opening_packet(frame, pack, NEUTRAL).scope, SimpleNamespace(frame=frame, pack=pack)
    kept = {letter: salvage(OPENING, scope, ScriptedSeat(letter, script, seed).opening(frame, pack)) for letter, script in scripts.items()}
    cells, quotes = [], []
    for letter, result in kept.items():
        for index, cell in enumerate(result.contribution.cells):
            evidence, party, handles, checked = council._cell_evidence(state, cell, f"$.cells[{index}]" in result.unsupported)
            cells.append(Cell(letter, cell.option, cell.criterion, cell.verdict, cell.reason, handles, evidence, party))
            quotes += [quote(letter, cell.option, cell.criterion, item.evidence, item.text, outcome, binds=pack.item(item.evidence).binds(cell.option))
                       for item, outcome in checked]
    board = Board(tuple(Seat(letter, "neutral", position=result.position) for letter, result in kept.items()), tuple(cells),
                  unknowns=council._unknowns({letter: result.contribution for letter, result in kept.items()}))
    record, missing, decision = built(frame, board, quotes, pack=pack)
    assert missing == {}, missing
    return record, decision


@lru_cache(maxsize=1)
def golden_records() -> tuple:
    """Each golden case with its Frame, pack, record and Decision: seats A and B are its oracle and seat C its wrong seat."""
    found = []
    for case, frame, pack in GOLDEN_MEETINGS:
        oracle, wrong = golden_scripts(case, frame, pack)
        found.append((case, frame, pack, *scripted(frame, pack, {"A": oracle, "B": oracle, "C": wrong})))
    return tuple(found)


def clerk_request(frame, pack, record: DecisionRecord, decision: Decision, repair: str = "") -> CouncilRequest:
    return CouncilRequest("run_x", "step_x", "minutes", CLERK, frame, pack, 8_000, 60, decision=decision, clerk_packet=clerk_packet(frame, record, repair))


def judge(request: CouncilRequest, answer: object) -> tuple[dict | None, dict]:
    """What the worker keeps of ``answer``, a text or a JSON object, and its salvage record (council_steps.py kept_minutes)."""
    text = answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
    return council_steps.kept_minutes(request, ProviderResult(None, Decimal("0"), {}, True, "openai", "model", None, text))


def true_answer(request: CouncilRequest) -> dict:
    """The minutes the oracle clerk copies from the request's packet."""
    return json.loads(ScriptedSeat("A", Script("oracle", Truth((DEFER,)))).minutes(request.frame, request.pack, request.decision, request.clerk_packet))
