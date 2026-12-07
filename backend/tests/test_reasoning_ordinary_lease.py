"""An ordinary text worker may send only from a live authorization."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from backend.tests.test_orchestration import factory, seed
from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_reasoning_truncation_retry import SyntheticReasoningEndpoint
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database import models, services
from round_robin.database.models import Attempt, BudgetOperation, Step
from round_robin.database.services import lock_policies
from round_robin.dispatcher import service as dispatcher
from round_robin.orchestration import admission, budget, configuration, controller, policies
from round_robin.providers import http, streaming
from round_robin.providers.inference import INFERENCE_POLICY
from round_robin.worker import tasks


@pytest.mark.parametrize("profiled", [True, False], ids=["profiled", "legacy"])
@pytest.mark.parametrize(("stall", "elapsed"), [
    pytest.param("none", 0, id="valid-send"),
    pytest.param("quote", 151, id="reconciled-quote-stall"),
    pytest.param("postcommit", 90, id="postcommit-at-expiry"),
    pytest.param("postcommit", 91, id="postcommit-after-expiry"),
    pytest.param("wall", 151, id="wall-jump-after-dispatch"),
])
def test_ordinary_worker_observes_send_deadline_and_live_authorization(
    factory, tmp_path, monkeypatch, profiled, stall, elapsed,
):
    operator = synthetic_configuration()
    if profiled:
        operator["models"] = {"openai": "gpt-5-mini", "anthropic": "claude-opus-4-6", "google": "gemini-4-carbon"}
    operator_file = tmp_path / "operator.json"
    operator_file.write_text(json.dumps(operator))
    operator_file.chmod(0o600)
    artifacts, durability = tmp_path / "artifacts", tmp_path / "durability"
    settings = replace(Settings(), provider_config_file=operator_file, paid_access_enabled=True, execution_mode="live",
                       artifact_directory=artifacts, durability_control_directory=durability)
    monkeypatch.setattr(configuration, "settings", settings)
    monkeypatch.setenv("ROUND_ROBIN_DURABILITY_CONTROL_DIRECTORY", str(durability))
    factory.configure(info={"artifact_directory": artifacts, "durability_control_directory": durability})

    wall_start = models.utcnow()
    clock = SimpleNamespace(elapsed=0, wall_shift=0)

    def wall_time():
        return wall_start + timedelta(seconds=clock.elapsed + clock.wall_shift)

    for module in (models, services, admission, budget, configuration, controller, policies, tasks, dispatcher):
        monkeypatch.setattr(module, "utcnow", wall_time)
    monotonic_time = SimpleNamespace(monotonic=lambda: clock.elapsed, sleep=tasks.time.sleep)
    for module in (tasks, http, streaming):
        monkeypatch.setattr(module, "time", monotonic_time)

    config = run_configuration(settings, "live")
    assert config["funded"] and config.get("inference_policy") == (INFERENCE_POLICY if profiled else None)
    run_id = seed(factory, config=config)
    with factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked = False
            policy.limit_usd = "10"
            policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}
        controller.advance_run(session, admission.lock_work_run(session, run_id))
        step = session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "intake")).one()
        step_id, provider = step.id, step.provider

    attempts_for_step = select(Attempt).where(Attempt.step_id == step_id)

    def authority():
        with factory() as session:
            step = session.get(Step, step_id)
            attempt = session.scalars(attempts_for_step).one_or_none()
            operation = session.get(BudgetOperation, attempt.id) if attempt else None
            return (
                step.status,
                bool(step.lease_owner and step.lease_expires_at and budget.aware(step.lease_expires_at) > wall_time()),
                attempt.status if attempt else None,
                operation.status if operation else None,
            )

    reconciled = []
    posts = []

    def run_reconciler():
        before = authority()
        dispatcher.reconcile_once(session_factory=factory)
        reconciled.append((before, authority()))

    class OrdinaryEndpoint(SyntheticReasoningEndpoint):
        def conservative_bound(self, request):
            if stall == "quote" and clock.elapsed == 0:
                clock.elapsed = elapsed
            return super().conservative_bound(request)

        def generate(self, request):
            if stall == "wall":
                clock.wall_shift = elapsed
            if not reconciled:
                run_reconciler()
            return super().generate(request)

        def respond(self, request):
            posts.append((request.method, clock.elapsed, authority()))
            return super().respond(request)

    if stall == "postcommit":
        thread = tasks.threading.Thread

        class DelayedHeartbeat(thread):
            def start(self):
                # The heartbeat starts only after the authorization commits.
                # The ordinary request deadline elapses while its lease is live.
                clock.elapsed = elapsed
                run_reconciler()
                super().start()

        monkeypatch.setattr(tasks, "threading", SimpleNamespace(Event=tasks.threading.Event, Thread=DelayedHeartbeat))

    endpoint = OrdinaryEndpoint(provider, config, target=None, budgets=[])
    tasks.execute_step(step_id, session_factory=factory, adapter_registry={provider: endpoint})
    if not reconciled:
        run_reconciler()

    with factory() as session:
        step = session.get(Step, step_id)
        attempts = list(session.scalars(attempts_for_step))
        if stall == "quote":
            assert clock.elapsed == elapsed
            assert posts == [], reconciled
            assert step.calls == 0 and attempts == []
            assert session.scalars(select(BudgetOperation).where(
                BudgetOperation.run_id == run_id, BudgetOperation.kind == "model",
            )).all() == []
            return

        (attempt,) = attempts
        operation = session.get(BudgetOperation, attempt.id)
        authorized = ("authorized", True, "authorized", "reserved")
        assert step.calls == 1 and attempt.completed_at is not None
        assert Decimal(operation.reserved_usd) > 0 and operation.status == "settled"
        if stall == "wall":
            assert clock.elapsed == 0 and clock.wall_shift == elapsed
            assert reconciled == [(("authorized", False, "authorized", "reserved"),
                                   ("failed", False, "unknown", "unknown"))]
            assert posts == []
            assert attempt.usage_certainty == "proven_not_sent" and Decimal(operation.settled_usd) == 0
            assert step.error_code == "worker_lost_after_authorization"
            return
        assert reconciled == [(authorized, authorized)]
        if stall == "postcommit":
            assert posts == []
            assert attempt.status == "failed" and attempt.usage_certainty == "proven_not_sent"
            assert attempt.response_json == {
                "error_code": "timeout", "requested_model": operator["models"][provider],
                "reported_model": None, "reasoning_tokens": None,
                "provider_request_id": None, "provider_response_id": None,
                "provider_request_id_source": None,
            }
            assert Decimal(operation.settled_usd) == 0
        else:
            assert posts == [("POST", 0, authorized)]
            assert step.status == "succeeded" and attempt.status == "succeeded"
            assert attempt.usage_certainty == "reported" and Decimal(operation.settled_usd) > 0
