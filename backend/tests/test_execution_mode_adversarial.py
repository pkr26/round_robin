"Independent adversarial probes; synthetic inputs and offline transports only."

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import (
    Attempt,
    BudgetOperation,
    Outbox,
    PreflightRecord,
    Run,
    Step,
    utcnow,
)
from round_robin.database.services import enqueue
from round_robin.dispatcher.service import dispatch_once
from round_robin.fixtures import sample_brief
from round_robin.orchestration import configuration as runtime_configuration
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import ProviderFailure
from round_robin.worker.tasks import execute_step
from sqlalchemy import select

from backend.tests.test_orchestration import (
    factory as factory,  # noqa: PLC0414 - pytest fixture re-export
)
from backend.tests.test_orchestration import seed
from backend.tests.test_runtime_regressions import live_app, start_live
from backend.tests.test_study_runner import mock_registry


def command(**kw):
    return dict(command_id=str(uuid4()), **kw)


@pytest.fixture
def funded(tmp_path, monkeypatch):
    (app, configuration) = live_app(tmp_path, monkeypatch, aggregate="17")
    try:
        yield (app, configuration)
    finally:
        app.state.engine.dispose()


def meeting_and_quote(client):
    brief = sample_brief().model_dump(mode="json")
    brief["title"] = "Independent execution boundary decision"
    created = client.post("/api/meetings", json=command(brief=brief))
    assert created.status_code == 201, created.text
    meeting = created.json()["id"]
    body = command(expected_draft_revision=1, mode="live")
    response = client.post(f"/api/meetings/{meeting}/preflight", json=body)
    return (meeting, body, response)


def prepare(app):
    with TestClient(app) as client:
        (_, run_id) = start_live(client)
    with app.state.session_factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id))
    return (run_id, step_id)


def money(factory):
    with factory() as session:
        return [
            (row.id, row.status, row.reserved_usd, row.settled_usd)
            for row in session.scalars(
                select(BudgetOperation).order_by(BudgetOperation.id)
            )
        ]


def test_adapted_p07_simulated_health_rejects_live_preflight_without_saved_authority(
    funded, monkeypatch
):
    (original, _) = funded
    configured = replace(original.state.settings, execution_mode="simulated")
    # Health captures process configuration at app creation.
    app = create_app(
        str(original.state.engine.url), settings=configured, initialize=True
    )
    try:
        monkeypatch.setattr(runtime_configuration, "settings", configured)
        with TestClient(app) as client:
            assert client.get("/health").json()["mode"] == "simulated"
            (_meeting, _body, result) = meeting_and_quote(client)
            assert result.status_code == 403, result.text
            assert result.json()["error"]["code"] == "execution_mode_disabled"
            assert client.get("/health").json()["mode"] == "simulated"
        with app.state.session_factory() as session:
            for model in (PreflightRecord, Run, Attempt, BudgetOperation, Outbox):
                assert session.scalar(select(model.id)) is None
    finally:
        app.state.engine.dispose()


def test_denied_start_can_retry_same_command_after_live_restore_and_replay_is_single_run(
    funded, monkeypatch
):
    (app, _) = funded
    live = app.state.settings
    with TestClient(app) as client:
        (meeting, quote_body, quote) = meeting_and_quote(client)
        assert quote.status_code == 200 and quote.json()["blockers"] == []
        body = command(expected_draft_revision=1, preflight_id=quote.json()["id"])
        app.state.settings = replace(live, execution_mode="simulated")
        # Replaying a historical quote does not authorize a new Start.
        replay = client.post(f"/api/meetings/{meeting}/preflight", json=quote_body)
        assert replay.status_code == 200 and replay.json()["id"] == quote.json()["id"]
        denied = client.post(f"/api/meetings/{meeting}/runs", json=body)
        assert denied.status_code == 403, denied.text
        app.state.settings = live
        accepted = client.post(f"/api/meetings/{meeting}/runs", json=body)
        assert accepted.status_code == 202, accepted.text
        app.state.settings = replace(live, execution_mode="simulated")
        repeated = client.post(f"/api/meetings/{meeting}/runs", json=body)
        assert (
            repeated.status_code == 202
            and repeated.json()["id"] == accepted.json()["id"]
        )
    monkeypatch.setattr(runtime_configuration, "settings", app.state.settings)
    sent = []
    assert (
        dispatch_once(
            session_factory=app.state.session_factory, sender=lambda *x: sent.append(x)
        )
        == 0
    )
    assert sent == []
    with app.state.session_factory() as session:
        assert len(list(session.scalars(select(Run.id)))) == 1
        assert session.scalar(select(Attempt.id)) is None


@pytest.mark.parametrize("process_mode", ["simulated", "live"])
@pytest.mark.parametrize(
    "saved_mode",
    ["missing", "simulated", "live", "Live", "live ", "", None, False, 1, [], {}],
)
def test_publisher_json_modes_match_exact_runtime_authority(
    factory, monkeypatch, process_mode, saved_mode
):
    run_id = seed(factory, suffix="typed_mode")
    with factory.begin() as session:
        run = session.get(Run, run_id)
        conf = dict(run.configuration)
        if saved_mode == "missing":
            conf.pop("mode", None)
        else:
            conf["mode"] = saved_mode
        run.configuration = conf
        row = session.scalar(select(Outbox).where(Outbox.run_id == run_id))
        row.kind = "research"
    monkeypatch.setattr(
        runtime_configuration,
        "settings",
        replace(Settings(), execution_mode=process_mode),
    )
    sent = []
    count = dispatch_once(
        session_factory=factory, sender=lambda *x: sent.append(x), limit=1
    )
    allowed = saved_mode in ["missing", "simulated"] or (
        saved_mode == "live" and process_mode == "live"
    )
    assert count == int(allowed) and sent == ([("research", run_id)] if allowed else [])
    with factory() as session:
        row = session.scalar(select(Outbox).where(Outbox.run_id == run_id))
        assert (row.status, row.publication_attempts) == (
            ("published", 1) if allowed else ("pending", 0)
        )
        assert session.scalar(select(Attempt.id)) is None


def test_many_paused_heads_sender_failure_and_resume_keep_progress_and_attempt_identity(
    factory, monkeypatch
):
    paused = [seed(factory, suffix=f"paused_{i}") for i in range(13)]
    first = seed(factory, suffix="allowed_first")
    second = seed(factory, suffix="allowed_second")
    with factory.begin() as session:
        for i, run_id in enumerate(paused):
            run = session.get(Run, run_id)
            run.configuration = {**run.configuration, "mode": "live"}
            row = session.scalar(select(Outbox).where(Outbox.run_id == run_id))
            row.due_at = utcnow() - timedelta(minutes=20 - i)
        for i, run_id in enumerate([first, second]):
            row = session.scalar(select(Outbox).where(Outbox.run_id == run_id))
            row.due_at = utcnow() - timedelta(seconds=20 - i)
    monkeypatch.setattr(
        runtime_configuration,
        "settings",
        replace(Settings(), execution_mode="simulated"),
    )

    def broken(*_):
        raise ConnectionError("independent broker fault")

    assert dispatch_once(session_factory=factory, sender=broken, limit=1) == 0
    sent = []
    assert (
        dispatch_once(
            session_factory=factory, sender=lambda *x: sent.append(x), limit=1
        )
        == 1
    )
    assert sent == [("advance", second)]
    with factory() as session:
        assert all(
            (row.status, row.publication_attempts, row.published_at)
            == ("pending", 0, None)
            for row in session.scalars(select(Outbox).where(Outbox.run_id.in_(paused)))
        )
        failed = session.scalar(select(Outbox).where(Outbox.run_id == first))
        assert failed.status == "pending" and failed.publication_attempts == 1
    monkeypatch.setattr(
        runtime_configuration, "settings", replace(Settings(), execution_mode="live")
    )
    assert dispatch_once(
        session_factory=factory, sender=lambda *x: sent.append(x), limit=50
    ) == len(paused)
    assert set(sent[1:]) == {("advance", run_id) for run_id in paused}


def test_cancel_cleanup_stays_publishable_for_unknown_saved_mode(factory, monkeypatch):
    run_id = seed(factory, suffix="cancel_unknown")
    with factory.begin() as session:
        run = session.get(Run, run_id)
        run.status = "cancel_requested"
        run.configuration = {**run.configuration, "mode": False}
        enqueue(session, run, "finalize")
    monkeypatch.setattr(
        runtime_configuration,
        "settings",
        replace(Settings(), execution_mode="simulated"),
    )
    sent = []
    assert (
        dispatch_once(
            session_factory=factory, sender=lambda *x: sent.append(x), limit=2
        )
        == 2
    )
    assert set(sent) == {("advance", run_id), ("finalize", run_id)}
    with factory() as session:
        assert session.scalar(select(Attempt.id)) is None


def test_mode_flip_while_computing_cost_bound_rolls_back_unsent_claim_and_ledger(
    funded, monkeypatch
):
    (app, configuration) = funded
    (_run_id, step_id) = prepare(app)
    (registry, requests) = mock_registry(configuration)
    with app.state.session_factory() as session:
        provider = session.get(Step, step_id).provider
    original = registry[provider]

    class Boundary:
        model = original.model

        def conservative_bound(self, request):
            value = original.conservative_bound(request)
            monkeypatch.setattr(
                runtime_configuration,
                "settings",
                replace(app.state.settings, execution_mode="simulated"),
            )
            return value

        def generate(self, request):
            return original.generate(request)

    before = money(app.state.session_factory)
    result = execute_step(
        step_id,
        session_factory=app.state.session_factory,
        adapter_registry={provider: Boundary()},
    )
    assert result["status"] == "dispatch_paused", result
    assert requests == [] and money(app.state.session_factory) == before
    with app.state.session_factory() as session:
        step = session.get(Step, step_id)
        assert (step.status, step.calls, step.infrastructure_claims) == (
            "pending",
            0,
            0,
        )
        assert session.scalar(select(Attempt.id)) is None


def test_unknown_receipt_after_mode_switch_preserves_liability_and_cannot_resend(
    funded, monkeypatch
):
    (app, configuration) = funded
    (run_id, step_id) = prepare(app)

    def lost(_provider, _packet):
        monkeypatch.setattr(
            runtime_configuration,
            "settings",
            replace(app.state.settings, execution_mode="simulated"),
        )
        raise ProviderFailure("timeout", may_have_sent=True)

    (registry, requests) = mock_registry(configuration, on_request=lost)
    execute_step(
        step_id, session_factory=app.state.session_factory, adapter_registry=registry
    )
    assert len(requests) == 1
    with app.state.session_factory() as session:
        attempt = session.scalars(select(Attempt).where(Attempt.run_id == run_id)).one()
        operation = session.get(BudgetOperation, attempt.id)
        assert attempt.usage_certainty == "unknown" and operation.status == "unknown"
        assert Decimal(operation.reserved_usd) > 0 and operation.settled_usd is None
    ledger = money(app.state.session_factory)
    (healthy, later) = mock_registry(configuration)
    execute_step(
        step_id, session_factory=app.state.session_factory, adapter_registry=healthy
    )
    assert later == [] and money(app.state.session_factory) == ledger
