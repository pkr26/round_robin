from contextlib import contextmanager

from copy import deepcopy

from dataclasses import replace

from datetime import timedelta

from decimal import Decimal

import errno

import importlib

import json

from uuid import uuid4

from fastapi.testclient import TestClient

import httpx

import pytest

from sqlalchemy import select

from sqlalchemy.exc import SQLAlchemyError

from backend.tests.test_provider_configuration import synthetic_configuration

from backend.tests.test_providers import response_for

from round_robin.app import create_app

from round_robin.configuration import Settings

from round_robin.database.models import Attempt, BudgetOperation, Event, PolicyBucket, Run, Step, utcnow

from round_robin.database.services import lock_policies

from round_robin.dispatcher.service import reconcile_once

from round_robin.fixtures import sample_brief

from round_robin.operations import durability

from round_robin.ops import set_policy_flag

from round_robin.orchestration.admission import lock_work_run

from round_robin.orchestration.budget import aware

from round_robin.orchestration.controller import advance_run

from round_robin.providers.http import HTTPProvider

from round_robin.providers.simulated import SimulatedProvider

from round_robin.worker.tasks import execute_step

EXACT_COST = Decimal("0.0002065")  # 137 * .75/M + 83 * 1.25/M.

class _Clock:
    def __init__(self):
        self.origin = utcnow()
        self.offset = timedelta()

    def __call__(self):
        return self.origin + self.offset

    def seconds(self, value):
        self.offset = timedelta(seconds=value)

    def instant(self, value):
        self.offset = aware(value) - self.origin

class _Meeting:
    def __init__(self, app, client, clock, run_id):
        self.app, self.client, self.clock, self.run_id = app, client, clock, run_id
        self.factory = app.state.session_factory
        self.settings = app.state.settings

    def step(self, stage, provider=None):
        with self.factory() as session:
            query = select(Step).where(Step.run_id == self.run_id, Step.stage == stage)
            if provider is not None:
                query = query.where(Step.provider == provider)
            step = session.scalars(query).one()
            return step.id, step.provider

    def deliver(self, adapter):
        return execute_step(adapter.step_id, session_factory=self.factory, adapter_registry={adapter.provider: adapter})

    def proposals(self):
        first = _Reply(self, *self.step("intake"))
        outcome = self.deliver(first)
        assert outcome["status"] == "persisted", outcome
        assert first.checkpoints == ["response_started", "response_completed"]
        saved = self.receipt(first.step_id)
        assert saved["result"]["output"] == first.output
        with self.factory() as session:
            assert session.get(Run, self.run_id).stage == "proposals"
        return first, saved

    def failure(self, medium="both"):
        @contextmanager
        def no_marker_storage(_directory):
            raise OSError(errno.ENFILE, "synthetic marker descriptor exhaustion")
            yield

        def no_policy_database(*args, **kwargs):
            raise SQLAlchemyError("synthetic marker-only observation")

        with pytest.MonkeyPatch.context() as patch:
            if medium == "database_only":
                patch.setattr(durability, "_marker_lock", no_marker_storage)
            elif medium == "marker_only":
                patch.setattr(durability, "lock_policies", no_policy_database)
            return durability.mark_failure(self.factory, "artifact_storage_failed", artifact_directory=self.settings.artifact_directory, control_directory=self.settings.durability_control_directory)

    def gates(self):
        marker = durability.marker_pending(self.settings.artifact_directory, control_directory=self.settings.durability_control_directory)
        with self.factory() as session:
            policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
            return marker, bool(policy.metadata_json.get("durability_compromised"))

    def clear(self):
        return durability.storage_check(self.factory, self.settings.artifact_directory, clear=True, control_directory=self.settings.durability_control_directory)

    def unlock(self):
        return set_policy_flag(self.factory, name="spending_locked", value=False)

    def poll(self):
        reconcile_once(session_factory=self.factory)

    def receipt(self, step_id):
        with self.factory() as session:
            attempt = session.scalars(select(Attempt).where(Attempt.step_id == step_id)).one()
            ledger = session.get(BudgetOperation, attempt.id)
            step = session.get(Step, step_id)
            return deepcopy({
                "identity": (attempt.id, attempt.run_id, attempt.step_id, attempt.provider, attempt.lease_owner, attempt.authorization_epoch, attempt.recovery_generation, attempt.request_json, attempt.configuration),
                "attempt": (attempt.status, attempt.usage_certainty, attempt.provider_request_id, attempt.settled_usd, attempt.completed_at),
                "ledger": (ledger.status, ledger.settled_usd),
                "response": attempt.response_json,
                "result": step.result_json,
                "step": (step.status, step.calls, step.infrastructure_claims),
            })

class _Reply(HTTPProvider):
    def __init__(self, meeting, step_id, provider, callback=None):
        self.meeting, self.step_id, self.provider = meeting, step_id, provider
        self.checkpoints, self.wires = [], []
        self.output, self.packet = None, None
        self.request_id = "round5-" + provider + "-" + step_id
        with meeting.factory() as session:
            frozen = deepcopy(session.get(Run, meeting.run_id).configuration)

        def respond(wire):
            self.wires.append((wire.method, str(wire.url)))
            self.output = SimulatedProvider(provider).generate(self.packet).output.model_dump(mode="json")
            self.output["summary"] += " Independent round-five receipt content."
            self.checkpoints.append("response_started")
            if callback is not None:
                callback()
            self.checkpoints.append("response_completed")
            raw = response_for(provider, self.output)
            if provider == "google":
                raw["usageMetadata"] = {"promptTokenCount": 137, "totalTokenCount": 220}
            else:
                raw["usage"] = {"input_tokens": 137, "output_tokens": 83}
            return httpx.Response(200, headers={"x-request-id": self.request_id}, json=raw)

        super().__init__(provider, frozen, api_key="synthetic-round5-offline", transport=httpx.MockTransport(respond))

    def generate(self, request):
        self.packet = request
        return super().generate(request)

@contextmanager
def _native(directory, patch, *, live=True):
    clock = _Clock()
    for name in ("orchestration.admission", "orchestration.budget", "orchestration.controller", "orchestration.configuration", "database.services", "dispatcher.service", "operations.durability", "worker.tasks", "orchestration.circuits", "api.events"):
        module = importlib.import_module("round_robin." + name)
        patch.setattr(module, "utcnow", clock)
    try:
        module = importlib.import_module("round_robin.orchestration.pauses")
    except ModuleNotFoundError as error:
        if error.name != "round_robin.orchestration.pauses":
            raise
    else:
        patch.setattr(module, "utcnow", clock)
    config = synthetic_configuration()
    config["capabilities"]["anthropic"]["context_window_tokens"] = 131072
    for prices in config["pricing"].values():
        prices.update(input_usd_per_million="0.75", output_usd_per_million="1.25")
    config["expires_at"] = (clock() + timedelta(hours=2)).isoformat()
    config_path = directory / "round5-provider.json"
    config_path.write_text(json.dumps(config))
    settings = replace(Settings(), paid_access_enabled=live, provider_config_file=config_path, artifact_directory=directory / "private", durability_control_directory=directory / "control", execution_mode="live" if live else "simulated")
    patch.setattr(importlib.import_module("round_robin.orchestration.configuration"), "settings", settings)
    app = create_app(f"sqlite:///{directory / 'native-round5.sqlite'}", settings=settings, initialize=True)
    try:
        with TestClient(app, base_url="http://127.0.0.1:8000") as client:
            meeting = client.post("/api/meetings", json={"command_id": str(uuid4()), "brief": sample_brief().model_dump(mode="json")})
            assert meeting.status_code == 201, meeting.text
            if live:
                with app.state.session_factory.begin() as session:
                    for policy in lock_policies(session, "owner_local"):
                        policy.spending_locked, policy.limit_usd = False, "10"
                        policy.metadata_json = {**policy.metadata_json, "daily_usd": "10", "monthly_usd": "50"}
            prefix = f"/api/meetings/{meeting.json()['id']}"
            quote = client.post(prefix + "/preflight", json={"command_id": str(uuid4()), "expected_draft_revision": 1, "mode": "live" if live else "simulated"})
            assert quote.status_code == 200 and quote.json()["blockers"] == [], quote.text
            accepted = client.post(prefix + "/runs", json={"command_id": str(uuid4()), "expected_draft_revision": 1, "preflight_id": quote.json()["id"]})
            assert accepted.status_code == 202, accepted.text
            run_id = accepted.json()["id"]
            with app.state.session_factory.begin() as session:
                advance_run(session, lock_work_run(session, run_id))
            yield _Meeting(app, client, clock, run_id)
    finally:
        app.state.engine.dispose()

@pytest.fixture
def meeting(tmp_path, monkeypatch):
    with _native(tmp_path, monkeypatch) as value:
        yield value

def _assert_reported_once(meeting, reply, saved):
    assert reply.checkpoints == ["response_started", "response_completed"]
    assert len(reply.wires) == 1
    assert saved["attempt"][:3] == ("succeeded", "reported", reply.request_id)
    assert saved["attempt"][4] is not None
    assert saved["ledger"][0] == "settled"
    assert Decimal(saved["attempt"][3]) == Decimal(saved["ledger"][1]) == EXACT_COST
    with meeting.factory() as session:
        assert len(session.scalars(select(Attempt).where(Attempt.step_id == reply.step_id)).all()) == 1
        assert len(session.scalars(select(BudgetOperation).where(BudgetOperation.id == saved["identity"][0])).all()) == 1

@pytest.mark.parametrize("microseconds_before_expiry", [1, 0], ids=["last-valid-microsecond", "exact-expiry"])
def test_recurrent_pause_cannot_blur_original_paid_executor_lease_boundary(meeting, microseconds_before_expiry):
    meeting.proposals()
    step_id, provider = meeting.step("proposal", "google")
    observations, authorized = [], {}

    def during_response():
        authorized.update(meeting.receipt(step_id))
        with meeting.factory() as session:
            original_expiry = aware(session.get(Step, step_id).lease_expires_at)
        meeting.clock.seconds(2)
        first = meeting.failure()
        meeting.clock.seconds(6)
        checked = meeting.clear()
        meeting.unlock()
        meeting.poll()
        meeting.clock.seconds(9)
        second = meeting.failure("marker_only")
        meeting.poll()
        meeting.clock.instant(original_expiry - timedelta(microseconds=microseconds_before_expiry))
        with meeting.factory() as session:
            current_expiry = aware(session.get(Step, step_id).lease_expires_at)
            run = session.get(Run, meeting.run_id)
            observations.append((first, checked["durability_gate_cleared"], second, original_expiry, current_expiry, meeting.clock(), run.active_seconds, run.active_started_at))

    reply = _Reply(meeting, step_id, provider, during_response)
    meeting.deliver(reply)
    assert len(observations) == 1
    first, cleared, second, original_expiry, current_expiry, returned_at, elapsed, active_start = observations[0]
    assert first and cleared and second
    assert current_expiry == original_expiry
    assert returned_at == original_expiry - timedelta(microseconds=microseconds_before_expiry)
    assert elapsed == 5 and active_start is None
    saved = meeting.receipt(step_id)
    _assert_reported_once(meeting, reply, saved)
    assert saved["identity"] == authorized["identity"]
    if microseconds_before_expiry:
        assert saved["step"] == ("succeeded", 1, 1)
        assert saved["result"]["output"] == reply.output
        assert saved["response"] == saved["result"]
    else:
        assert saved["result"] is None
        assert saved["response"]["content_discarded"] is True
    meeting.clock.seconds(200)
    assert meeting.clear()["durability_gate_cleared"]
    meeting.unlock()
    meeting.poll()
    meeting.deliver(reply)
    assert meeting.receipt(step_id) == saved and len(reply.wires) == 1
