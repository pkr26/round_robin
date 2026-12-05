from datetime import timedelta
from decimal import Decimal

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import application, client, command, create, start
from backend.tests.test_orchestration import drain, factory, seed
from backend.tests.test_runtime_regressions import live_app, start_live
from backend.tests.test_study_runner import mock_registry
from round_robin.database.models import Attempt, BudgetOperation, Run, Step, utcnow
from round_robin.dispatcher.service import reconcile_once
from round_robin.fixtures import sample_brief
from round_robin.orchestration import protocol
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import operations_exposure, remaining_active
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import ProviderFailure
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker.tasks import build_request, execute_step


def _snapshot(client, run_id):
    response = client.get(f"/api/runs/{run_id}/snapshot")
    assert response.status_code == 200, response.text
    return response.json()["run"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="api-meetings-events-8")
def test_api_meetings_events_8(client, application):
    session_factory = application.state.session_factory
    started = start(client, create(client))
    assert started.status_code == 202, started.text
    run_id = started.json()["id"]
    seen = _snapshot(client, run_id)
    with session_factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))

    current = _snapshot(client, run_id)
    assert current["version"] > seen["version"] and current["status"] == "running"

    response = client.post(
        f"/api/runs/{run_id}/cancel", json=command(expected_run_version=seen["version"]),
    )
    if response.status_code == 409 and response.json()["error"]["code"] == "run_conflict":
        assert _snapshot(client, run_id)["status"] == "running"
        raise AuditBehaviorFailure("api-meetings-events-8", "A version change rejects Stop on an active meeting")
    assert response.status_code == 200, response.text
    assert response.json()["status"] in {"cancelled", "cancel_requested"}
    drain(session_factory)
    assert _snapshot(client, run_id)["status"] == "cancelled"
    with session_factory() as session:
        assert session.scalar(select(Attempt.id).where(Attempt.run_id == run_id)) is None


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="orchestration-control-8")
def test_orchestration_control_8(client, application, monkeypatch):
    brief = sample_brief().model_copy(update={"horizon_months": None})
    started = start(client, create(client, brief=brief.model_dump(mode="json")))
    assert started.status_code == 202, started.text
    run_id = started.json()["id"]
    session_factory = application.state.session_factory
    drain(session_factory)
    waiting = _snapshot(client, run_id)
    assert waiting["status"] == "awaiting_input"

    debate = protocol.POLICY["profiles"]["bounded_debate"]
    monkeypatch.setitem(debate, "minimum_proposals", debate["minimum_proposals"] + 1)
    answered = client.post(f"/api/runs/{run_id}/clarifications", json=command(
        expected_run_version=waiting["version"], brief=sample_brief().model_dump(mode="json"),
    ))
    assert answered.status_code == 200, answered.text
    drain(session_factory)
    result = _snapshot(client, run_id)
    if result["status"] == "failed" and result["stop_reason"] == "discussion_policy_incompatible":
        raise AuditBehaviorFailure(
            "orchestration-control-8", "Changing the experiment profile invalidates a waiting production meeting",
        )
    assert result["status"] == "completed", result


@pytest.mark.audit_case("orchestration-control-2")
def test_orchestration_control_2(factory):
    run_id = seed(factory)
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
        intake = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))
    assert execute_step(intake, session_factory=factory)["status"] == "persisted"
    with factory() as session:
        proposal = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "proposal"))
        proposal_id, provider = proposal.id, proposal.provider

    class ReconcileWhileAuthorized(SimulatedProvider):
        def generate(self, request):
            with factory.begin() as session:
                run = lock_work_run(session, run_id)
                run.active_started_at -= timedelta(seconds=245)
                attempt = session.scalar(select(Attempt).where(Attempt.step_id == proposal_id))
                assert attempt.status == "authorized" and attempt.completed_at is None
            reconcile_once(session_factory=factory)
            return super().generate(request)

    adapter = ReconcileWhileAuthorized(provider)
    result = execute_step(proposal_id, session_factory=factory, adapter_registry={provider: adapter})
    assert adapter.calls == 1
    with factory() as session:
        run = session.get(Run, run_id)
        step = session.get(Step, proposal_id)
        if run.stop_reason == "insufficient_independent_proposals" and step.status in {"failed", "skipped"}:
            raise AuditBehaviorFailure(
                "orchestration-control-2", "The run's own authorized proposal triggered a cutoff that discarded its result",
            )
        assert step.status == "succeeded" and result["status"] == "persisted", result
    drain(factory)
    with factory() as session:
        run = session.get(Run, run_id)
        assert run.status == "completed" and run.report_version == 1
        steps = list(session.scalars(select(Step).where(Step.run_id == run_id)))
        proposals = [step for step in steps if step.stage == "proposal"]
        assert len(proposals) == 3 and len({step.provider for step in proposals}) == 3
        assert all(step.status == "succeeded" and step.calls == 1 for step in proposals)
        final_steps = [step for step in steps if step.stage in {"synthesis", "audit"}]
        assert len(final_steps) == 2 and {step.stage for step in final_steps} == {"synthesis", "audit"}
        assert all(step.status == "succeeded" and step.calls == 1 for step in final_steps)
        assert len({step.provider for step in final_steps}) == 2
        receipts = list(session.scalars(select(Attempt).where(Attempt.run_id == run_id)))
        assert len(receipts) == 6 and {receipt.step_id for receipt in receipts} == {step.id for step in steps}
        assert all(receipt.status == "succeeded" and receipt.completed_at is not None for receipt in receipts)
        assert all(not receipt.response_json.get("content_discarded") for receipt in receipts)


@pytest.mark.audit_case("worker-dispatch-5")
def test_worker_dispatch_5(tmp_path, monkeypatch):
    app, configuration = live_app(tmp_path, monkeypatch)
    session_factory = app.state.session_factory
    registry, requests = mock_registry(configuration)
    with TestClient(app) as connection:
        _, run_id = start_live(connection)
        with session_factory.begin() as session:
            advance_run(session, lock_work_run(session, run_id))
            intake_id = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))
        assert execute_step(intake_id, session_factory=session_factory, adapter_registry=registry)["status"] == "persisted"
        with session_factory.begin() as session:
            run = lock_work_run(session, run_id)
            proposals = list(session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal")))
            assert len(proposals) == 3 and all(step.status == "pending" for step in proposals)
            proposal_id = next(step.id for step in proposals if step.provider == "openai")
            run.active_seconds = configuration.limits.active_seconds - 215.5
            run.active_started_at = None
            assert remaining_active(run) == 215.5

        observed = []
        original = registry["openai"]

        class RecordDeadline:
            model = original.model

            def conservative_bound(self, request):
                return original.conservative_bound(request)

            def generate(self, request):
                observed.append(request.timeout_seconds)
                return original.generate(request)

        registry["openai"] = RecordDeadline()
        send_count = len(requests)
        execute_step(proposal_id, session_factory=session_factory, adapter_registry=registry)
        if len(requests) == send_count + 1 and len(observed) == 1 and 0 < observed[0] <= 1:
            raise AuditBehaviorFailure(
                "worker-dispatch-5", f"A paid proposal was sent with only {observed[0]:.3f} seconds to answer",
            )
        assert len(requests) == send_count and not observed
        with session_factory() as session:
            assert session.scalar(select(Attempt.id).where(Attempt.step_id == proposal_id)) is None
            assert session.get(Step, proposal_id).calls == 0
            assert len(list(session.scalars(select(BudgetOperation.id).where(
                BudgetOperation.run_id == run_id, BudgetOperation.kind == "model")))) == send_count


@pytest.mark.audit_case("worker-dispatch-2")
def test_worker_dispatch_2(tmp_path, monkeypatch):
    app, configuration = live_app(tmp_path, monkeypatch)
    session_factory = app.state.session_factory
    registry, _ = mock_registry(configuration)
    with TestClient(app) as connection:
        _, run_id = start_live(connection)
        delayed = []

        def timeout_after_receiving(request):
            if request.stage != "synthesis":
                return original_generate(request)
            with session_factory.begin() as session:
                run = lock_work_run(session, run_id)
                assert run.id == request.run_id
                run.active_started_at = None
                run.active_seconds = configuration.limits.active_seconds - 190
            delayed.append(request.stage)
            raise ProviderFailure("timeout", may_have_sent=True, cost_usd=Decimal("0.01"))

        original_generate = registry["openai"].generate
        monkeypatch.setattr(registry["openai"], "generate", timeout_after_receiving)
        drain(session_factory, registry)
        reconcile_once(session_factory=session_factory)
        assert delayed == ["synthesis"]
        snapshot = _snapshot(connection, run_id)
        assert snapshot["status"] in {"failed", "completed_with_limitations"}, snapshot
        with session_factory() as session:
            run = session.get(Run, run_id)
            assert remaining_active(run) == 190
            hold = session.get(BudgetOperation, f"finish_{run_id}")
            if hold.status == "held" and Decimal(hold.reserved_usd) > 0:
                tomorrow = utcnow() + timedelta(days=1)
                assert operations_exposure([hold], now=tomorrow, period="daily") == Decimal(hold.reserved_usd)
                raise AuditBehaviorFailure(
                    "worker-dispatch-2", "A terminal meeting without a usable retry keeps its finish hold against tomorrow's budget",
                )
            assert hold.status == "released" and Decimal(hold.reserved_usd) == 0


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="worker-dispatch-3")
def test_worker_dispatch_3(tmp_path, monkeypatch):
    app, configuration = live_app(tmp_path, monkeypatch, aggregate="20")
    session_factory = app.state.session_factory
    proposals, sibling_outcomes = {}, {}

    def send_next_while_in_flight(provider, packet):
        if packet["stage"] != "proposal":
            return
        if provider == "openai":
            next_provider = "anthropic"
        elif provider == "anthropic":
            next_provider = "google"
            with session_factory() as session:
                assert all(session.get(Step, proposals[p]).status == "authorized" for p in ("openai", "anthropic"))
        else:
            pytest.fail("The third proposal should be refused by the deployment cap before send")
        sibling_outcomes[next_provider] = execute_step(
            proposals[next_provider], session_factory=session_factory, adapter_registry=registry,
        )

    registry, requests = mock_registry(configuration, on_request=send_next_while_in_flight)
    with TestClient(app) as connection:
        _, run_id = start_live(connection)
        with session_factory.begin() as session:
            advance_run(session, lock_work_run(session, run_id))
            intake_id = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))
        assert execute_step(intake_id, session_factory=session_factory, adapter_registry=registry)["status"] == "persisted"
        with session_factory.begin() as session:
            run = lock_work_run(session, run_id)
            steps = list(session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal")))
            assert len(steps) == 3
            proposals.update({step.provider: step.id for step in steps})
            bounds = {
                step.provider: registry[step.provider].conservative_bound(build_request(session, run, step))
                for step in steps
            }
            exposure = operations_exposure(list(session.scalars(select(BudgetOperation))), period="daily")
            prior_cost = Decimal("20") - exposure - bounds["openai"] - bounds["anthropic"] - bounds["google"] / 2
            assert prior_cost > 0
            session.add(BudgetOperation(
                id="earlier_same_day_spend", owner_id=run.owner_id, run_id=None, kind="model", status="settled",
                reserved_usd=str(prior_cost), settled_usd=str(prior_cost), authorized_at=utcnow(), metadata_json={},
            ))

        sibling_outcomes["openai"] = execute_step(
            proposals["openai"], session_factory=session_factory, adapter_registry=registry,
        )
        assert sibling_outcomes["google"]["code"] == "deployment_daily_budget_exhausted"
        assert [entry["provider"] for entry in requests if entry["packet"]["stage"] == "proposal"] == ["openai", "anthropic"]
        sibling_status = [sibling_outcomes[provider]["status"] for provider in ("openai", "anthropic")]
        if sibling_status == ["late_result_fenced", "late_result_fenced"]:
            assert _snapshot(connection, run_id)["status"] == "failed"
            raise AuditBehaviorFailure("worker-dispatch-3", "A third proposal's cap denial fences both paid sibling results")
        assert sibling_status == ["persisted", "persisted"]
        drain(session_factory, registry)
        report = connection.get(f"/api/runs/{run_id}/report")
        assert report.status_code == 200, report.text
        assert report.json()["assessment"]["synthesis_valid"]
