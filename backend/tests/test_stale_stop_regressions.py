"""Stale Stop remains a spending fence across real worker transitions.

All provider sends use the native live configuration and in-process MockHTTP
transport. Each generated example owns its configuration, patches and SQLite DB.
"""

from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient
from hypothesis import given, settings, strategies as st
import pytest
from sqlalchemy import select

from backend.tests.test_api import command
from backend.tests.test_orchestration import elapse_retry_wait
from backend.tests.test_runtime_regressions import live_app, start_live
from backend.tests.test_study_runner import mock_registry
from round_robin.database.models import (
    Attempt, BudgetOperation, Command, Event, Outbox, ReportVersion, Run, Step,
)
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import operations_exposure
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import ProviderFailure
from round_robin.worker.tasks import execute_step


def _snapshot(client, run_id):
    response = client.get(f"/api/runs/{run_id}/snapshot")
    assert response.status_code == 200, response.text
    return response.json()


def _advance(factory, run_id):
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))


def _rows(factory, model, run_id):
    table = model.__table__
    scope = table.c.id == run_id if model is Run else (
        table.c.resource_id == run_id if model is Command else table.c.run_id == run_id
    )
    order = table.c.command_id if model is Command else table.c.id
    with factory() as session:
        return [deepcopy(dict(row)) for row in session.execute(
            select(table).where(scope).order_by(order),
        ).mappings()]


def _effects(factory, run_id):
    # Includes admission timestamps, every step counter, money holds, work,
    # reports and receipts; an error/replay must leave this entire set alone.
    return {model.__name__: _rows(factory, model, run_id) for model in (
        Run, Step, Attempt, BudgetOperation, Event, Outbox, ReportVersion, Command,
    )}


def _until_stage(factory, client, run_id, stage, registry):
    history = [_snapshot(client, run_id)["run"]]
    for _ in range(10):
        _advance(factory, run_id)
        current = _snapshot(client, run_id)["run"]
        if current["version"] != history[-1]["version"]:
            history.append(current)
        with factory() as session:
            pending = list(session.scalars(select(Step.id).where(
                Step.run_id == run_id, Step.status == "pending",
            ).order_by(Step.id)))
        assert current["status"] == "running" and pending, current
        if current["stage"] == stage:
            return history, pending
        for step_id in pending:
            elapse_retry_wait(factory, step_id)
            assert execute_step(step_id, session_factory=factory, adapter_registry=registry)["status"] == "persisted"
    raise AssertionError(f"worker did not reach {stage}")


def _conflict(response, code="run_conflict", *, read=False):
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == code
    assert error["command_outcome"] == "not_committed"
    if read:
        assert error["retry_scope"] == "read"
        assert "reload" in error["message"].lower()


@settings(max_examples=6, deadline=None, derandomize=True, database=None)
@given(stage=st.sampled_from(["intake", "proposals", "synthesis"]),
       observed=st.sampled_from(["oldest", "previous"]))
def test_stale_stop_fences_real_progress_and_replays_without_more_effects(stage, observed):
    # Function-scoped fixtures would leak state between generated examples.
    with TemporaryDirectory(prefix="stale-stop-") as directory, pytest.MonkeyPatch.context() as patches:
        app, configuration = live_app(Path(directory), patches)
        registry, requests = mock_registry(configuration)
        factory = app.state.session_factory
        try:
            with TestClient(app) as client:
                _, run_id = start_live(client)
                history, pending = _until_stage(factory, client, run_id, stage, registry)
                current = history[-1]
                seen = history[0] if observed == "oldest" else history[-2]
                assert 1 <= seen["version"] < current["version"]
                with factory() as session:
                    run = session.get(Run, run_id)
                    assert run.first_admitted_at is not None
                    fence = run.execution_fence

                before = _effects(factory, run_id)
                _conflict(client.post(f"/api/runs/{run_id}/cancel", json=command(
                    expected_run_version=current["version"] + 1,
                )), read=True)
                assert _effects(factory, run_id) == before

                body = command(expected_run_version=seen["version"])
                stopped = client.post(f"/api/runs/{run_id}/cancel", json=body)
                assert stopped.status_code == 200, stopped.text
                assert stopped.json()["status"] == "cancel_requested"
                with factory() as session:
                    run = session.get(Run, run_id)
                    assert (run.version, run.execution_fence) == (current["version"] + 1, fence + 1)
                committed = _effects(factory, run_id)
                assert client.post(f"/api/runs/{run_id}/cancel", json=body).json() == stopped.json()
                _conflict(client.post(f"/api/runs/{run_id}/cancel", json={
                    **body, "expected_run_version": current["version"],
                }), "command_conflict")
                assert _effects(factory, run_id) == committed

                sent, attempts = len(requests), _rows(factory, Attempt, run_id)
                for step_id in pending:
                    execute_step(step_id, session_factory=factory, adapter_registry=registry)
                _advance(factory, run_id)
                assert len(requests) == sent
                assert _rows(factory, Attempt, run_id) == attempts
                assert _snapshot(client, run_id)["run"]["status"] == "cancelled"
                final = _effects(factory, run_id)
                assert client.post(f"/api/runs/{run_id}/cancel", json=body).json() == stopped.json()
                assert _effects(factory, run_id) == final
        finally:
            app.state.engine.dispose()


@pytest.mark.parametrize("missing_usage", [False, True], ids=["reported-charge", "unknown-charge"])
def test_stale_stop_during_mock_http_send_keeps_receipt_and_fences_late_content(tmp_path, monkeypatch, missing_usage):
    app, configuration = live_app(tmp_path, monkeypatch)
    factory = app.state.session_factory
    with TestClient(app) as client:
        _, run_id = start_live(client)
        body = command(expected_run_version=_snapshot(client, run_id)["run"]["version"])
        accepted = []

        def stop_during_send(provider, packet):
            if packet["stage"] != "proposal":
                return
            with factory() as session:
                attempt = session.scalar(select(Attempt).where(
                    Attempt.run_id == run_id, Attempt.provider == provider,
                    Attempt.status == "authorized", Attempt.completed_at.is_(None),
                ))
                assert attempt.status == "authorized" and attempt.completed_at is None
                assert session.get(Run, run_id).version > body["expected_run_version"]
            response = client.post(f"/api/runs/{run_id}/cancel", json=body)
            assert response.status_code == 200, response.text
            assert response.json()["status"] == "cancel_requested"
            accepted.append(response.json())

        registry, requests = mock_registry(configuration, on_request=stop_during_send, missing_usage=missing_usage)
        _, pending = _until_stage(factory, client, run_id, "proposals", registry)
        result = execute_step(pending[0], session_factory=factory, adapter_registry=registry)
        assert result["status"] == "late_result_fenced" and len(accepted) == 1
        with factory() as session:
            step = session.get(Step, pending[0])
            attempt = session.scalar(select(Attempt).where(Attempt.step_id == step.id))
            operation = session.get(BudgetOperation, attempt.id)
            assert step.result_json is None
            assert attempt.completed_at is not None
            assert attempt.usage_certainty == ("unknown" if missing_usage else "reported")
            assert operation.status == ("unknown" if missing_usage else "settled")
            if missing_usage:
                assert operation.settled_usd is None and Decimal(operation.reserved_usd) > 0
            else:
                assert Decimal(operation.settled_usd) > 0
            attempt_id = attempt.id
            receipt = _rows(factory, BudgetOperation, run_id)

        sent, attempts = len(requests), _rows(factory, Attempt, run_id)
        for step_id in pending:
            execute_step(step_id, session_factory=factory, adapter_registry=registry)
        _advance(factory, run_id)
        assert len(requests) == sent == 2  # completed intake plus the already authorized proposal
        assert _rows(factory, Attempt, run_id) == attempts
        snapshot = _snapshot(client, run_id)
        assert snapshot["run"]["status"] == "cancelled"
        assert snapshot["report"] is not None
        if missing_usage:
            assert attempt_id in snapshot["report"]["usage"]["unknown_operation_ids"]
            assert snapshot["report"]["usage"]["actual_cost"] is None
        with factory() as session:
            operations = list(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id)))
            assert operations_exposure(operations) > 0
        assert [row for row in _rows(factory, BudgetOperation, run_id) if row["id"] == attempt_id] == [
            row for row in receipt if row["id"] == attempt_id
        ]
        final = _effects(factory, run_id)
        assert final["ReportVersion"]
        assert client.post(f"/api/runs/{run_id}/cancel", json=body).json() == accepted[0]
        assert _effects(factory, run_id) == final


def test_stale_retry_has_reload_error_and_terminal_discard_keeps_exact_version(tmp_path, monkeypatch):
    app, configuration = live_app(tmp_path, monkeypatch)
    factory = app.state.session_factory

    def fail_synthesis(provider, packet):
        if packet["stage"] == "synthesis":
            raise ProviderFailure("timeout", retryable=False, may_have_sent=True)

    registry, requests = mock_registry(configuration, on_request=fail_synthesis)
    with TestClient(app) as client:
        _, run_id = start_live(client)
        history, pending = _until_stage(factory, client, run_id, "synthesis", registry)
        assert len(pending) == 1
        assert execute_step(pending[0], session_factory=factory, adapter_registry=registry)["status"] == "persisted"
        _advance(factory, run_id)
        terminal = _snapshot(client, run_id)
        current = terminal["run"]["version"]
        stale = history[-1]["version"]
        assert stale < current
        assert terminal["run"]["status"] == "completed_with_limitations"
        assert terminal["retryable_stages"] == ["synthesis"]
        assert terminal["retry_reserve"]["release_available"] is True
        before, sent = _effects(factory, run_id), len(requests)

        _conflict(client.post(f"/api/runs/{run_id}/retries", json=command(
            expected_run_version=stale, stage="synthesis",
        )), read=True)
        _conflict(client.post(f"/api/runs/{run_id}/retries", json=command(
            expected_run_version=current, stage="audit",
        )), "retry_ineligible")
        for mismatched in (stale, current + 1):
            _conflict(client.post(f"/api/runs/{run_id}/cancel", json=command(
                expected_run_version=mismatched,
            )), read=True)
        assert _effects(factory, run_id) == before
        assert len(requests) == sent

        body = command(expected_run_version=current)
        released = client.post(f"/api/runs/{run_id}/cancel", json=body)
        assert released.status_code == 200, released.text
        after = _effects(factory, run_id)
        assert after["ReportVersion"] == before["ReportVersion"] and after["ReportVersion"]
        assert after["Attempt"] == before["Attempt"]
        assert [row for row in after["BudgetOperation"] if row["kind"] != "finish_hold"] == [
            row for row in before["BudgetOperation"] if row["kind"] != "finish_hold"
        ]
        with factory() as session:
            run = session.get(Run, run_id)
            hold = session.get(BudgetOperation, f"finish_{run_id}")
            assert run.configuration["retry_abandoned"] is True
            assert (hold.status, hold.reserved_usd) == ("released", "0")
            assert (run.version, run.execution_fence) == (current + 1, before["Run"][0]["execution_fence"] + 1)
            operations = list(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id)))
            assert any(row.status == "unknown" for row in operations)
            assert operations_exposure(operations) > 0
        assert client.post(f"/api/runs/{run_id}/cancel", json=body).json() == released.json()
        _conflict(client.post(f"/api/runs/{run_id}/cancel", json={
            **body, "expected_run_version": stale,
        }), "command_conflict")
        assert _effects(factory, run_id) == after
        assert len(requests) == sent
