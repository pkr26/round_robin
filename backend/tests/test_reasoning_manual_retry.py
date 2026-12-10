"""A funded synthesis retry leaves the whole reasoning window and its audit slot."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from backend.tests.test_orchestration import drain
from backend.tests.test_provider_configuration import synthetic_configuration
from round_robin.api import events, preflight
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database import models, services
from round_robin.database.models import Attempt, BudgetOperation, Run, Step, utcnow
from round_robin.fixtures import sample_brief
from round_robin.orchestration import admission, budget, configuration, controller, policies
from round_robin.providers.base import ProviderFailure
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker import tasks


def _post(client, path, **fields):
    return client.post(path, json={"command_id": str(uuid4()), **fields})


@pytest.mark.parametrize(
    ("remaining", "expires_before_dispatch", "offered"),
    [(200, False, False), (330, False, False), (330.01, False, True), (330.01, True, True)],
)
def test_manual_synthesis_retry_protects_full_execution_window(
    tmp_path, monkeypatch, remaining, expires_before_dispatch, offered,
):
    operator = synthetic_configuration()
    operator["models"]["openai"] = "gpt-5-mini"
    operator["fallbacks"]["audit"] = ["anthropic", "google", "openai"]
    operator["pricing"]["openai"]["billable_output_bound_tokens"] = 24576
    provider_file = tmp_path / "operator.json"
    provider_file.write_text(json.dumps(operator))
    provider_file.chmod(0o600)
    settings = replace(Settings(), provider_config_file=provider_file, paid_access_enabled=True, execution_mode="live",
                       artifact_directory=tmp_path / "artifacts", durability_control_directory=tmp_path / "durability")
    monkeypatch.setattr(configuration, "settings", settings)
    app = create_app(f"sqlite:///{tmp_path / 'retry.db'}", settings=settings, initialize=True)
    factory = app.state.session_factory
    now = utcnow()
    synthesis_elapsed = 60
    synthetic_cost = Decimal("0.01")
    synthesis_calls = []

    def clock():
        return now

    for module in (models, services, admission, budget, configuration, controller, policies, tasks, events, preflight):
        monkeypatch.setattr(module, "utcnow", clock)

    class OfflineProvider(SimulatedProvider):
        def __init__(self, provider):
            super().__init__(provider)
            self.model = operator["models"][provider]

        def conservative_bound(self, request):
            request.packet()
            return synthetic_cost

        def generate(self, request):
            nonlocal now
            if request.stage == "synthesis":
                synthesis_calls.append((request.timeout_seconds, request.max_output_tokens, request.reasoning_effort))
                if len(synthesis_calls) == 1:
                    assert request.timeout_seconds >= synthesis_elapsed
                    now += timedelta(seconds=synthesis_elapsed)
                    raise ProviderFailure("truncated", retryable=True, token_limit=True, cost_usd=synthetic_cost,
                                          usage={"output_tokens": 100, "reasoning_tokens": 80})
            return replace(super().generate(request), simulated=False, cost_usd=synthetic_cost)

    adapters = {name: OfflineProvider(name) for name in operator["models"]}
    with TestClient(app) as client:
        response = _post(client, "/api/meetings", brief=sample_brief().model_dump(mode="json"))
        assert response.status_code == 201, response.text
        meeting_path = f"/api/meetings/{response.json()['id']}"
        with factory.begin() as session:
            for policy in services.lock_policies(session, "owner_local"):
                policy.spending_locked = False
                policy.limit_usd = "10"
                policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}
        response = _post(client, meeting_path + "/preflight", expected_draft_revision=1, mode="live")
        assert response.status_code == 200 and response.json()["blockers"] == [], response.text
        response = _post(client, meeting_path + "/runs", preflight_id=response.json()["id"], expected_draft_revision=1)
        assert response.status_code == 202, response.text
        run_id = response.json()["id"]
        run_path = f"/api/runs/{run_id}"

        with factory.begin() as session:
            controller.advance_run(session, admission.lock_work_run(session, run_id))
        for _ in range(12):
            with factory.begin() as session:
                run = admission.lock_work_run(session, run_id)
                if run.stage == "synthesis":
                    run.active_seconds = 600 - remaining - synthesis_elapsed
                    break
                pending = list(session.scalars(select(Step.id).where(Step.run_id == run_id, Step.status == "pending")))
            for step_id in pending:
                tasks.execute_step(step_id, session_factory=factory, adapter_registry=adapters)
        else:
            pytest.fail("Synthetic run did not reach synthesis")
        drain(factory, adapters)

        with factory() as session:
            run = session.get(Run, run_id)
            assert run.stop_reason == "synthesis_unavailable"
            assert budget.remaining_active(run) == pytest.approx(remaining)
            assert run.configuration["limits"]["active_seconds"] == 600
            assert run.configuration["limits"]["max_calls_per_step"] == 2
            synthesis = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "synthesis"))
            assert synthesis.calls == len(synthesis_calls) == 1
            synthesis_id = synthesis.id
            first = session.scalars(select(Attempt).where(Attempt.step_id == synthesis_id)).one()
            first_id = first.id
            first_receipt = session.get(BudgetOperation, first_id)
            assert first_receipt.status == "settled" and Decimal(first_receipt.settled_usd) == synthetic_cost
            if offered:
                hold = session.get(BudgetOperation, f"finish_{run_id}")
                assert hold.status == "held" and hold.metadata_json["roles_remaining"] == ["audit"]
            version = run.version

        snapshot = client.get(run_path + "/snapshot")
        assert snapshot.status_code == 200, snapshot.text
        assert snapshot.json()["retryable_stages"] == (["synthesis"] if offered else [])
        response = _post(client, run_path + "/retries", expected_run_version=version, stage="synthesis")
        assert response.status_code == (200 if offered else 409), response.text
        if expires_before_dispatch:
            with factory.begin() as session:
                controller.advance_run(session, admission.lock_work_run(session, run_id))
            now += timedelta(seconds=1)
        drain(factory, adapters)

    sends = 2 if offered and not expires_before_dispatch else 1
    with factory() as session:
        run = session.get(Run, run_id)
        assert session.get(Step, synthesis_id).calls == len(synthesis_calls) == sends
        attempts = list(session.scalars(select(Attempt).where(Attempt.step_id == synthesis_id)))
        assert len(attempts) == sends
        first_receipt = session.get(BudgetOperation, first_id)
        assert first_receipt.status == "settled" and Decimal(first_receipt.settled_usd) == synthetic_cost
        if sends == 2:
            assert run.status == "completed"
            assert 140 <= synthesis_calls[1][0] <= 150
            assert synthesis_calls[1][1:] == (synthesis_calls[0][1], "low")
            audit = session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "audit")).one()
            assert audit.calls == 1 and audit.status == "succeeded"
        if expires_before_dispatch:
            assert run.stop_reason == "finish_time_reserve"
    app.state.engine.dispose()
