"""A council run's decision and Board (orchestration/council.py), as JSON.

``GET /api/runs/{run_id}/decision`` gives the run's newest report version as it was published, its seal and the
contributions it rests on checked first (reports/read_adapters.py read_council_report), and finds that version as
``GET /api/runs/{run_id}/report`` does (api/events.py current_report_row). ``GET /api/runs/{run_id}/board`` gives
orchestration/council.py ``board_view``. Each answers 404 for a run the caller does not own and for one that is not a
council run, and 503 when what it reads after the run and its meeting does not decode or fails a check made in reading
it.
"""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from round_robin.orchestration.council import board_view
from round_robin.orchestration.council_store import CouncilRunState, is_council
from round_robin.orchestration.saved_state import SavedStateUnreadable
from round_robin.reports.read_adapters import UnreadableReport, read_council_report
from .auth import get_db, require_owner
from .commands import fail
from .events import current_report_row, owned_run

router = APIRouter()
UNREADABLE = (ValueError, TypeError, KeyError, AttributeError, RecursionError, SavedStateUnreadable)


def _council_run(session: Session, run_id: str, owner: str):
    run = owned_run(session, run_id, owner)
    if not is_council(run.configuration):
        fail("not_a_council_meeting", "This meeting has no council decision or Board", 404, "read")
    return run


@router.get("/api/runs/{run_id}/decision")
def decision(run_id: str, owner=Depends(require_owner), session: Session = Depends(get_db)) -> dict:
    run = _council_run(session, run_id, owner)
    try:
        return read_council_report(session, current_report_row(session, run))
    except UNREADABLE:
        raise UnreadableReport("The council run's report could not be read") from None


@router.get("/api/runs/{run_id}/board")
def board(run_id: str, owner=Depends(require_owner), session: Session = Depends(get_db)) -> dict:
    run = _council_run(session, run_id, owner)
    try:
        return board_view(session, CouncilRunState.load(session, run))
    except UNREADABLE:
        raise UnreadableReport("The council run's stored state could not be read") from None
