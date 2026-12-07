"""Synthetic real-path execution-mode gates; no provider or broker traffic."""
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
from uuid import uuid4

import pytest
import round_robin.orchestration.configuration as configuration_module
from fastapi.testclient import TestClient
from round_robin.database.models import (
    Attempt,
    BudgetOperation,
    Outbox,
    PreflightRecord,
    Run,
    Step,
)
from round_robin.database.services import enqueue
from round_robin.dispatcher.service import dispatch_once
from round_robin.fixtures import sample_brief
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.worker.tasks import execute_step
from sqlalchemy import select

from backend.tests.test_runtime_regressions import live_app, start_live
from backend.tests.test_study_runner import mock_registry


def command(**values):
    return {"command_id": str(uuid4()), **values}


@pytest.fixture
def flow(tmp_path, monkeypatch):
    app, configuration = live_app(tmp_path, monkeypatch)
    try:
        yield app, configuration
    finally:
        app.state.engine.dispose()


def ledger_snapshot(factory):
    with factory() as session:
        return deepcopy([(row.id, row.run_id, row.owner_id, row.kind, row.status,
                          row.reserved_usd, row.settled_usd, row.metadata_json)
                         for row in session.scalars(select(BudgetOperation).order_by(BudgetOperation.id))])


def prepare_worker(app):
    with TestClient(app) as client:
        _meeting_id, run_id = start_live(client)
    factory = app.state.session_factory
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id))
    return run_id, step_id


def test_start_revalidates_process_mode_before_consuming_preflight(flow):
    app, _configuration = flow
    factory = app.state.session_factory
    with TestClient(app) as client:
        created = client.post("/api/meetings", json=command(brief=sample_brief().model_dump(mode="json")))
        assert created.status_code == 201
        meeting = created.json()
        quote = client.post(f"/api/meetings/{meeting['id']}/preflight",
                            json=command(expected_draft_revision=1, mode="live"))
        assert quote.status_code == 200 and quote.json()["blockers"] == []
        app.state.settings = replace(app.state.settings, execution_mode="simulated")
        result = client.post(f"/api/meetings/{meeting['id']}/runs",
                             json=command(expected_draft_revision=1, preflight_id=quote.json()["id"]))
        assert result.status_code == 403
        assert result.json()["error"]["code"] == "execution_mode_disabled"
    with factory() as session:
        assert session.get(PreflightRecord, quote.json()["id"]).consumed_by_run_id is None
        for model in (Run, Attempt, BudgetOperation, Outbox):
            assert session.scalar(select(model.id)) is None


def test_dispatcher_keeps_live_intention_pending_until_its_process_is_live(flow, monkeypatch):
    app, _configuration = flow
    factory = app.state.session_factory
    with TestClient(app) as client:
        _meeting_id, run_id = start_live(client)
    with factory() as session:
        before = [(r.id, r.status, r.publication_attempts, r.published_at)
                  for r in session.scalars(select(Outbox).where(Outbox.run_id == run_id))]
    monkeypatch.setattr(configuration_module, "settings", replace(app.state.settings, execution_mode="simulated"))
    sent = []
    assert dispatch_once(session_factory=factory, sender=lambda *item: sent.append(item)) == 0
    assert sent == []
    with factory() as session:
        assert [(r.id, r.status, r.publication_attempts, r.published_at)
                for r in session.scalars(select(Outbox).where(Outbox.run_id == run_id))] == before
        assert session.scalar(select(Attempt.id)) is None
        assert session.scalar(select(BudgetOperation.id)) is None
    monkeypatch.setattr(configuration_module, "settings", app.state.settings)
    assert dispatch_once(session_factory=factory, sender=lambda *item: sent.append(item)) > 0
    assert any(kind == "advance" and argument == run_id for kind, argument in sent)


def test_worker_rejects_new_live_authorization_without_spending_or_losing_queued_step(flow, monkeypatch):
    app, configuration = flow
    factory = app.state.session_factory
    run_id, step_id = prepare_worker(app)
    registry, requests = mock_registry(configuration)
    before = ledger_snapshot(factory)
    monkeypatch.setattr(configuration_module, "settings", replace(app.state.settings, execution_mode="simulated"))
    result = execute_step(step_id, session_factory=factory, adapter_registry=registry)
    assert result["status"] == "dispatch_paused"
    assert requests == [] and ledger_snapshot(factory) == before
    with factory() as session:
        step = session.get(Step, step_id)
        assert (step.status, step.calls, step.infrastructure_claims) == ("pending", 0, 0)
        assert session.scalar(select(Attempt.id)) is None
        assert session.get(Run, run_id).status == "running"
    monkeypatch.setattr(configuration_module, "settings", app.state.settings)
    assert execute_step(step_id, session_factory=factory, adapter_registry=registry)["status"] == "persisted"
    assert len(requests) == 1


def test_process_mode_change_after_send_preserves_paid_receipt_and_ledger(flow, monkeypatch):
    app, configuration = flow
    factory = app.state.session_factory
    run_id, step_id = prepare_worker(app)
    def stop_new_work(_provider, _packet):
        monkeypatch.setattr(configuration_module, "settings", replace(app.state.settings, execution_mode="simulated"))
    registry, requests = mock_registry(configuration, on_request=stop_new_work)
    assert execute_step(step_id, session_factory=factory, adapter_registry=registry)["status"] == "persisted"
    assert len(requests) == 1
    with factory() as session:
        attempt = session.scalar(select(Attempt).where(Attempt.run_id == run_id))
        operation = session.get(BudgetOperation, attempt.id)
        assert attempt.status == "succeeded" and attempt.usage_certainty == "reported"
        assert attempt.response_json.get("content_discarded") is not True
        assert operation.status == "settled" and Decimal(operation.settled_usd) > 0
        assert operation.settled_usd == attempt.settled_usd
        assert session.get(Step, step_id).status == "succeeded"


def test_simulated_process_keeps_cancel_and_finalize_deliveries_available(flow, monkeypatch):
    app, _configuration = flow
    factory = app.state.session_factory
    with TestClient(app) as client:
        _meeting_id, run_id = start_live(client)
    with factory.begin() as session:
        run = session.get(Run, run_id)
        run.status = "cancel_requested"
        enqueue(session, run, "finalize")
    monkeypatch.setattr(configuration_module, "settings", replace(app.state.settings, execution_mode="simulated"))
    sent = []
    dispatch_once(session_factory=factory, sender=lambda *item: sent.append(item))
    assert any(kind == "finalize" for kind, _argument in sent)
    with factory() as session:
        assert session.scalar(select(Attempt.id)) is None


@pytest.mark.parametrize("saved_mode", [None, "unrecognized"])
@pytest.mark.parametrize("process_mode", ["simulated", "live"])
def test_unknown_saved_mode_cannot_authorize_paid_work(flow, monkeypatch, saved_mode, process_mode):
    app, configuration = flow
    factory = app.state.session_factory
    run_id, step_id = prepare_worker(app)
    with factory.begin() as session:
        run = session.get(Run, run_id)
        run.configuration = {**run.configuration, "mode": saved_mode}
    registry, requests = mock_registry(configuration)
    before = ledger_snapshot(factory)
    monkeypatch.setattr(configuration_module, "settings", replace(app.state.settings, execution_mode=process_mode))
    result = execute_step(step_id, session_factory=factory, adapter_registry=registry)
    assert result["status"] == "dispatch_paused"
    assert requests == [] and ledger_snapshot(factory) == before
    with factory() as session:
        assert session.scalar(select(Attempt.id)) is None
        assert session.get(Run, run_id).configuration["mode"] == saved_mode
        assert session.get(Step, step_id).status == "pending"
