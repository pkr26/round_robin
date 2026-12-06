"""Bounded proof-only emergency clock/configuration compatibility check."""

import pytest
from sqlalchemy import select

import round_robin.app
from backend.tests.test_durability_finalization_histories import _admit, _record, _scenario, _stop
from round_robin.database.models import Attempt, BudgetOperation, Event, ReportVersion, Run
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import guard_run_progress
from round_robin.orchestration.saved_state import SavedStateUnreadable


@pytest.mark.parametrize("boundary", ["saved_state", "publication"])
@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.parametrize("configuration", [None, [], "malformed configuration", {"durability_pause": ["malformed saved pause"]}])
@pytest.mark.parametrize("recording", ["marker_only", "db_only"])
def test_emergency_fencing_keeps_cutoff_with_unreadable_configuration(tmp_path, monkeypatch, boundary, cancelled, configuration, recording):
    with _scenario(tmp_path, monkeypatch) as (app, client, clock, _):
        run_id, version, fence, authority = _admit(app, client)
        if cancelled:
            clock.seconds = 5
            _stop(client, run_id, version)
        clock.seconds = 13
        _record(app, monkeypatch, recording)
        with app.state.session_factory.begin() as session:
            run = session.get(Run, run_id)
            run.configuration = configuration
        with app.state.session_factory() as session:
            run = session.get(Run, run_id)
            original = {key:getattr(run,key) for key in ("version","execution_fence","recovery_generation","deployment_epoch","initial_admission_expires_at","input_snapshot")}
            hold = session.get(BudgetOperation,"finish_"+run_id)
            original_hold = (hold.status,hold.reserved_usd,hold.settled_usd,hold.metadata_json)
        clock.seconds = 113
        failure = None
        try:
            with app.state.session_factory.begin() as session:
                run = lock_work_run(session, run_id)
                with guard_run_progress(session, run):
                    if boundary == "saved_state":
                        raise SavedStateUnreadable("Synthetic unreadable saved step")
                    raise ValueError("Synthetic rejected publication")
        except Exception as error:
            failure = type(error).__name__
        assert failure is None, {"boundary":boundary,"configuration":type(configuration).__name__,"failure":failure,"recording":recording}
        with app.state.session_factory() as session:
            run = session.get(Run,run_id)
            expected_reason = "user_cancellation" if cancelled else "saved_state_integrity_failed" if boundary == "saved_state" else "report_publication_blocked"
            assert (run.status,run.stop_reason,run.active_seconds,run.active_started_at) == ("cancelled" if cancelled else "failed",expected_reason,13,None)
            assert (run.version,run.execution_fence) == (original["version"]+1,original["execution_fence"]+1)
            assert all(getattr(run,key)==original[key] for key in ("recovery_generation","deployment_epoch","initial_admission_expires_at","input_snapshot"))
            hold = session.get(BudgetOperation,"finish_"+run_id)
            assert (hold.status,hold.reserved_usd,hold.settled_usd,hold.metadata_json) == original_hold
            assert session.scalar(select(Attempt.id).where(Attempt.run_id==run_id)) is None
            assert session.scalar(select(ReportVersion.id).where(ReportVersion.run_id==run_id)) is None
            event = "run.saved_state_unavailable" if boundary == "saved_state" else "run.report_publication_blocked"
            assert len(list(session.scalars(select(Event.id).where(Event.run_id==run_id,Event.event_type==event)))) == 1
