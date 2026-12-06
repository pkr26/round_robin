"""A pending durability timestamp cannot charge or terminate an active interval."""

from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from backend.tests.test_api import command
from backend.tests.test_durability_clear_proof_boundaries import _case
from backend.tests.test_durability_finalization_histories import _admit, _assert_terminal, _scenario
from backend.tests.test_durability_recovery_atomicity import policy, snapshot
from round_robin.database.models import Outbox, ReportVersion
from round_robin.dispatcher.service import dispatch_once, reconcile_once
from round_robin.operations import durability


def _record_with_pending_cutoff(factory, artifacts, control, clock, patch, observation, observe):
    real_replace = durability.os.replace
    observations = []

    def before_marker_publication(source, destination):
        path = Path(destination)
        if path.parent == control and path.name.startswith("failure_") and not observations:
            before = {
                "markers": list(control.glob("failure_*.json")),
                "database_closed": bool(policy(factory).get("durability_compromised")),
                "gate_closed": durability.marker_pending(artifacts, control_directory=control),
            }
            observations.append(before)
            clock.seconds = observation
            before["work"] = observe()
        return real_replace(source, destination)

    clock.seconds = 13
    with patch.context() as injection:
        injection.setattr(durability.os, "replace", before_marker_publication)
        recorded = durability.mark_failure(
            factory, "artifact_storage_failed", artifact_directory=artifacts, control_directory=control,
        )

    assert len(observations) == 1 and "work" in observations[0], observations
    before = observations[0]
    assert before["gate_closed"] and not before["markers"] and not before["database_closed"], before
    assert recorded is True
    entries = durability._markers(control)
    assert len(entries) == 1, entries
    expected = (clock.zero + timedelta(seconds=13)).isoformat()
    assert entries[0][1]["timestamp"] == policy(factory)["durability_failed_at"] == expected
    return before["work"]


def _report_and_finalization_counts(factory, run_id):
    with factory() as session:
        reports = list(session.scalars(select(ReportVersion.id).where(ReportVersion.run_id == run_id)))
        pending = list(session.scalars(select(Outbox.id).where(
            Outbox.run_id == run_id, Outbox.kind == "finalize", Outbox.status == "pending",
        )))
    return len(reports), len(pending)


@pytest.mark.parametrize("observation", [17, 613])
def test_reconcile_waits_for_original_failure_timestamp(tmp_path, monkeypatch, observation):
    with _case(tmp_path, monkeypatch) as (factory, artifacts, control, run_id, clock, patch):
        original = snapshot(factory, run_id)

        def observe():
            reconciled = reconcile_once(session_factory=factory)
            run = snapshot(factory, run_id)
            published = []
            dispatch_once(session_factory=factory, sender=lambda *args: published.append(args))
            return {
                "reconciled": reconciled, "run": run, "published": published,
                "reports": _report_and_finalization_counts(factory, run_id)[0],
            }

        before = _record_with_pending_cutoff(factory, artifacts, control, clock, patch, observation, observe)
        restored = snapshot(factory, run_id)

        assert restored["status"] == "running" and restored["seconds"] == 13, restored
        assert restored["started"] == "None" and not restored["invalid"], restored
        assert restored["authority"] == original["authority"] and restored["attempts"] == 0, restored
        assert restored["steps"] == original["steps"], restored

        interim = before["run"]
        assert (interim["status"], interim["seconds"], interim["started"], interim["pause"]) == (
            "running", original["seconds"], original["started"], original["pause"],
        ), before
        assert interim["authority"] == original["authority"] and interim["attempts"] == 0, before
        assert before["reports"] == 0 and before["published"] == [], before


def test_stop_before_marker_publication_fences_and_uses_recorded_cutoff(tmp_path, monkeypatch):
    with _scenario(tmp_path, monkeypatch) as (application, client, clock, patch):
        run_id, version, fence, authority = _admit(application, client)
        factory = application.state.session_factory
        settings = application.state.settings
        original = snapshot(factory, run_id)
        payload = command(expected_run_version=version)
        path = f"/api/runs/{run_id}/cancel"

        def observe():
            stopped = client.post(path, json=payload)
            replay = client.post(path, json=payload)
            committed = snapshot(factory, run_id)
            reconcile_once(session_factory=factory)
            return {
                "http": (stopped.status_code, stopped.json()),
                "replay": (replay.status_code, replay.json()),
                "committed": committed,
                "after_reconcile": snapshot(factory, run_id),
                "reports_and_pending_finalizations": _report_and_finalization_counts(factory, run_id),
            }

        before = _record_with_pending_cutoff(
            factory, settings.artifact_directory, settings.durability_control_directory, clock, patch, 17, observe,
        )
        assert before["http"][0] == 200 and before["http"][1]["status"] == "cancel_requested", before
        assert before["http"] == before["replay"], before
        assert before["committed"]["authority"] == [version + 1, fence + 1, *original["authority"][2:]], before
        assert before["committed"]["status"] == "cancel_requested", before
        interim = before["after_reconcile"]
        assert interim["status"] == "cancel_requested" and interim["seconds"] == original["seconds"], before
        assert interim["started"] == original["started"] and interim["attempts"] == 0, before
        assert before["reports_and_pending_finalizations"] == (0, 1), before

        clock.seconds = 113
        reconcile_once(session_factory=factory)
        saved = _assert_terminal(application, run_id, 13, authority, fence + 1, version + 1)
        reconcile_once(session_factory=factory)
        assert _assert_terminal(application, run_id, 13, authority, fence + 1, version + 1) == saved
