"""Retry reserve disclosure and explicit release require independent money proof."""

from copy import deepcopy
from datetime import datetime, timedelta

import pytest
from round_robin.api.auth import require_owner
from round_robin.database.models import (
    Attempt,
    BudgetOperation,
    Event,
    ReportVersion,
    Run,
    utcnow,
)
from round_robin.orchestration.budget import aware
from sqlalchemy import select, text

from backend.tests.test_api import application as application  # noqa: PLC0414
from backend.tests.test_api import client as client  # noqa: PLC0414
from backend.tests.test_api import command
from backend.tests.test_audit_runtime_fixes import retained_terminal_run
from backend.tests.test_finish_reserve_preflight import native_workflow


def _terminal(application, *, fence=None):
    application.dependency_overrides[require_owner] = lambda: "owner_test"
    now = utcnow()
    run_id = retained_terminal_run(application.state.session_factory, expires_at=now + timedelta(hours=1))
    with application.state.session_factory.begin() as session:
        run = session.get(Run, run_id)
        run.first_terminal_at = now
        if fence:
            run.configuration = {**run.configuration, fence: True}
        return run_id, now, run.version, run.execution_fence


@pytest.mark.parametrize("fence", [None, "saved_state_unavailable", "report_publication_blocked"])
def test_snapshot_discloses_valid_reserve_independently_of_retry(application, client, fence):
    run_id, first_terminal, version, execution_fence = _terminal(application, fence=fence)
    for _ in range(2):
        response = client.get(f"/api/runs/{run_id}/snapshot")
        assert response.status_code == 200, response.text
        snapshot = response.json()
        assert snapshot["retry_eligible"] is (fence is None)
        assert snapshot["retry_reserve"]["amount_usd"] == "0.38"
        assert snapshot["retry_reserve"]["release_available"] is True
        assert datetime.fromisoformat(snapshot["retry_reserve"]["expires_at"]) == first_terminal + timedelta(minutes=30)
    with application.state.session_factory() as session:
        run = session.get(Run, run_id)
        assert aware(run.first_terminal_at) == first_terminal
        assert (run.version, run.execution_fence) == (version, execution_fence)


@pytest.mark.parametrize("fence", ["saved_state_unavailable", "report_publication_blocked"])
def test_fenced_terminal_release_is_versioned_idempotent_and_preserves_unknown_money(application, client, fence):
    run_id, first_terminal, version, execution_fence = _terminal(application, fence=fence)
    with application.state.session_factory.begin() as session:
        # An emergency fence may have unreadable saved contribution output.
        # Neither independent money proof nor release needs that JSON.
        session.execute(text("UPDATE steps SET result_json=:raw WHERE run_id=:run_id"),
                        {"raw": '{"damaged":', "run_id": run_id})
        unknown = session.get(BudgetOperation, "attempt_still_unknown")
        unknown_before = {key: deepcopy(getattr(unknown, key)) for key in
                          ("status", "reserved_usd", "settled_usd", "metadata_json", "authorized_at")}
        reports_before = list(session.execute(select(ReportVersion.id, ReportVersion.version, ReportVersion.content_sha256, ReportVersion.content_mac).where(ReportVersion.run_id == run_id)))
    response = client.get(f"/api/runs/{run_id}/snapshot")
    assert response.status_code == 200, response.text
    assert response.json()["retry_reserve"]["release_available"] is True
    body = command(expected_run_version=version)
    stale = client.post(f"/api/runs/{run_id}/cancel", json={**body, "expected_run_version": version + 1})
    assert stale.status_code == 409
    released = client.post(f"/api/runs/{run_id}/cancel", json=body)
    assert released.status_code == 200, released.text
    assert client.post(f"/api/runs/{run_id}/cancel", json=body).json() == released.json()
    assert client.get(f"/api/runs/{run_id}/snapshot").json().get("retry_reserve") is None
    with application.state.session_factory() as session:
        run = session.get(Run, run_id)
        hold = session.get(BudgetOperation, f"finish_{run_id}")
        assert (hold.status, hold.reserved_usd) == ("released", "0")
        assert run.configuration["retry_abandoned"] is True
        assert run.configuration[fence] is True
        assert (run.version, run.execution_fence) == (version + 1, execution_fence + 1)
        assert aware(run.first_terminal_at) == first_terminal
        unknown = session.get(BudgetOperation, "attempt_still_unknown")
        assert {key: deepcopy(getattr(unknown, key)) for key in unknown_before} == unknown_before
        assert list(session.execute(select(ReportVersion.id, ReportVersion.version, ReportVersion.content_sha256, ReportVersion.content_mac).where(ReportVersion.run_id == run_id))) == reports_before
        assert session.scalar(select(Attempt.id).where(Attempt.run_id == run_id)) is None
        assert len(list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "run.retry_abandoned")))) == 1


@pytest.mark.parametrize("damage", ["hold_owner", "hold_metadata", "unknown_money", "configuration"])
def test_invalid_money_proof_neither_discloses_nor_releases(application, client, damage):
    run_id, _, version, execution_fence = _terminal(application, fence="saved_state_unavailable")
    with application.state.session_factory.begin() as session:
        run = session.get(Run, run_id)
        hold = session.get(BudgetOperation, f"finish_{run_id}")
        if damage == "hold_owner":
            hold.owner_id = "foreign_owner"
        elif damage == "hold_metadata":
            hold.metadata_json = {**hold.metadata_json, "model_call": True}
        elif damage == "unknown_money":
            session.get(BudgetOperation, "attempt_still_unknown").reserved_usd = "NaN"
        else:
            run.configuration = {**run.configuration, "discussion_policy": {"version": "unsupported"}}
    response = client.get(f"/api/runs/{run_id}/snapshot")
    assert response.status_code == 200, response.text
    assert response.json().get("retry_reserve") is None
    response = client.post(f"/api/runs/{run_id}/cancel", json=command(expected_run_version=version))
    assert response.status_code == 200, response.text
    with application.state.session_factory() as session:
        run = session.get(Run, run_id)
        hold = session.get(BudgetOperation, f"finish_{run_id}")
        assert (hold.status, hold.reserved_usd) == ("held", "0.38")
        assert (run.version, run.execution_fence) == (version, execution_fence)
        assert not run.configuration.get("retry_abandoned")
        assert not list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "run.retry_abandoned")))


def test_priced_fenced_reserve_can_be_released_without_decoding_step_output(tmp_path, monkeypatch):
    with native_workflow(tmp_path, monkeypatch, flagged=True, cheap=True) as flow:
        assert flow.quote()["blockers"] == []
        assert flow.start().status_code == 202
        flow.until("synthesis")
        with flow.factory.begin() as session:
            run = session.get(Run, flow.run_id)
            run.first_terminal_at = utcnow()
            run.status, run.stage = "failed", "finished"
            run.configuration = {**run.configuration, "saved_state_unavailable": True}
            version = run.version
            hold = session.get(BudgetOperation, f"finish_{run.id}")
            amount = hold.reserved_usd
            model_operations = list(session.execute(select(BudgetOperation.id, BudgetOperation.status, BudgetOperation.reserved_usd, BudgetOperation.settled_usd).where(BudgetOperation.run_id == run.id, BudgetOperation.kind == "model")))
            session.execute(text("UPDATE steps SET result_json=:raw WHERE run_id=:run_id"),
                            {"raw": '{"damaged":', "run_id": run.id})
        snapshot = flow.client.get(f"/api/runs/{flow.run_id}/snapshot")
        assert snapshot.status_code == 200, snapshot.text
        assert snapshot.json()["retry_eligible"] is False
        assert snapshot.json()["retry_reserve"]["amount_usd"] == amount
        result = flow.client.post(f"/api/runs/{flow.run_id}/cancel", json=command(expected_run_version=version))
        assert result.status_code == 200, result.text
        with flow.factory() as session:
            assert session.get(BudgetOperation, f"finish_{flow.run_id}").status == "released"
            assert list(session.execute(select(BudgetOperation.id, BudgetOperation.status, BudgetOperation.reserved_usd, BudgetOperation.settled_usd).where(BudgetOperation.run_id == flow.run_id, BudgetOperation.kind == "model"))) == model_operations
