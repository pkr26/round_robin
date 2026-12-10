"""Adverse native receipts crossing storage-clear and funding-clear boundaries.

These tests deliberately import no candidate-only pause helper. Every callback
checkpoint is checked after execute_step returns: HTTPProvider may sanitize an
exception raised inside MockTransport into a provider failure.
"""

from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import errno
import importlib
import json
from pathlib import Path
import tempfile
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
from hypothesis import given, settings as hypothesis_settings, strategies as st
import pytest
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_providers import response_for
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Event, Outbox, PolicyBucket, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.dispatcher.service import reconcile_once
from round_robin.fixtures import sample_brief
from round_robin.operations import durability
from round_robin.ops import set_policy_flag
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import aware, remaining_active
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import ProviderFailure
from round_robin.providers.http import HTTPProvider
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker.tasks import execute_step


class Clock:
    def __init__(self):
        self.start, self.seconds = utcnow(), 0

    def __call__(self):
        return self.start + timedelta(seconds=self.seconds)


class Rig:
    def __init__(self, app, clock, run_id, step_id, provider, configuration):
        self.app, self.clock = app, clock
        self.factory, self.settings = app.state.session_factory, app.state.settings
        self.run_id, self.step_id, self.provider = run_id, step_id, provider
        self.configuration = configuration
        self.sent, self.outputs, self.packets, self.progress = [], [], [], []

    def mark(self, gate="both"):
        @contextmanager
        def unavailable_marker(_directory):
            raise OSError(errno.EMFILE, "synthetic independent marker outage")
            yield

        def unavailable_database(*_args):
            raise SQLAlchemyError("synthetic independent database outage")

        with pytest.MonkeyPatch.context() as patch:
            if gate == "database_only":
                patch.setattr(durability, "_marker_lock", unavailable_marker)
            elif gate == "marker_only":
                patch.setattr(durability, "lock_policies", unavailable_database)
            return durability.mark_failure(self.factory, "artifact_storage_failed", artifact_directory=self.settings.artifact_directory, control_directory=self.settings.durability_control_directory)

    def clear(self):
        return durability.storage_check(self.factory, self.settings.artifact_directory, clear=True, control_directory=self.settings.durability_control_directory)

    def gate_snapshot(self):
        marker = durability.marker_pending(self.settings.artifact_directory, control_directory=self.settings.durability_control_directory)
        with self.factory() as session:
            policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
            return marker, bool(policy.metadata_json.get("durability_compromised"))

    def owner_lock(self, value):
        with self.factory.begin() as session:
            _, owner = lock_policies(session, "owner_local")
            owner.spending_locked = value

    def deployment_unlock(self):
        return set_policy_flag(self.factory, name="spending_locked", value=False)

    def deliver(self, adapter):
        return execute_step(self.step_id, session_factory=self.factory, adapter_registry={self.provider: adapter})

    def native(self, callback):
        rig = self

        def respond(wire):
            rig.sent.append(str(wire.url))
            output = SimulatedProvider(rig.provider).generate(rig.packets[-1]).output.model_dump(mode="json")
            rig.outputs.append(output)
            callback()
            rig.progress.append("callback_finished")
            return httpx.Response(200, headers={"x-request-id": "adverse-crossing-native"}, json=response_for(rig.provider, output))

        class ObservedHTTP(HTTPProvider):
            def generate(self, request):
                rig.packets.append(request)
                return super().generate(request)

        return ObservedHTTP(self.provider, self.configuration, api_key="synthetic-offline", transport=httpx.MockTransport(respond))

    def receipt(self):
        with self.factory() as session:
            attempt = session.scalars(select(Attempt).where(Attempt.step_id == self.step_id)).one()
            ledger, step = session.get(BudgetOperation, attempt.id), session.get(Step, self.step_id)
            return {
                "identity": (attempt.id, attempt.lease_owner, attempt.authorization_epoch, attempt.recovery_generation, attempt.configuration, attempt.request_json),
                "attempt": (attempt.status, attempt.usage_certainty, attempt.provider_request_id, attempt.settled_usd, attempt.completed_at),
                "ledger": (ledger.status, ledger.settled_usd),
                "response": attempt.response_json,
                "step": (step.status, step.calls, step.infrastructure_claims, step.result_json),
            }

    def assert_saved_once(self, elapsed):
        saved = self.receipt()
        assert len(self.sent) == 1
        assert saved["attempt"][:3] == ("succeeded", "reported", "adverse-crossing-native")
        assert saved["attempt"][4] is not None
        assert saved["ledger"][0] == "settled"
        assert Decimal(saved["attempt"][3]) == Decimal(saved["ledger"][1]) == Decimal("0.0002")
        assert saved["step"][:3] == ("succeeded", 1, 1)
        assert saved["response"] == saved["step"][3]
        assert saved["response"]["output"] == self.outputs[0]
        with self.factory() as session:
            run = session.get(Run, self.run_id)
            assert run.status == "running" and run.stage == "intake" and run.stop_reason is None
            assert run.active_started_at is None and run.active_seconds == elapsed
            assert remaining_active(run) == 600 - elapsed
            commits = list(session.scalars(select(Event).where(Event.run_id == self.run_id, Event.event_type == "content.committed")))
            assert len(commits) == 1 and commits[0].payload["active_seconds"] == elapsed
        return saved


@contextmanager
def native_rig(tmp_path, monkeypatch):
    clock = Clock()
    for name in ("orchestration.admission", "orchestration.budget", "orchestration.controller", "orchestration.configuration", "database.services", "dispatcher.service", "operations.durability", "worker.tasks", "orchestration.circuits", "api.events"):
        monkeypatch.setattr(importlib.import_module("round_robin." + name), "utcnow", clock)
    # Accepted baselines need not contain the candidate pause helper.
    try:
        pauses = importlib.import_module("round_robin.orchestration.pauses")
    except ModuleNotFoundError as error:
        if error.name != "round_robin.orchestration.pauses":
            raise
    else:
        monkeypatch.setattr(pauses, "utcnow", clock)
    config_path = tmp_path / "native-funded.json"
    config_path.write_text(json.dumps(synthetic_configuration()))
    settings = replace(Settings(), paid_access_enabled=True, execution_mode="live", provider_config_file=config_path, artifact_directory=tmp_path / "artifacts", durability_control_directory=tmp_path / "control")
    import round_robin.orchestration.configuration as configuration
    monkeypatch.setattr(configuration, "settings", settings)
    app = create_app(f"sqlite:///{tmp_path / 'ordering.sqlite'}", settings=settings, initialize=True)
    factory = app.state.session_factory
    try:
        with TestClient(app) as client:
            meeting = client.post("/api/meetings", json={"command_id": str(uuid4()), "brief": sample_brief().model_dump(mode="json")})
            assert meeting.status_code == 201, meeting.text
            with factory.begin() as session:
                for policy in lock_policies(session, "owner_local"):
                    policy.spending_locked, policy.limit_usd = False, "10"
                    policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}
            preflight = client.post(f"/api/meetings/{meeting.json()['id']}/preflight", json={"command_id": str(uuid4()), "expected_draft_revision": 1, "mode": "live"})
            assert preflight.status_code == 200 and preflight.json()["blockers"] == [], preflight.text
            accepted = client.post(f"/api/meetings/{meeting.json()['id']}/runs", json={"command_id": str(uuid4()), "expected_draft_revision": 1, "preflight_id": preflight.json()["id"]})
            assert accepted.status_code == 202, accepted.text
            run_id = accepted.json()["id"]
            with factory.begin() as session:
                advance_run(session, lock_work_run(session, run_id))
            with factory() as session:
                step = session.scalars(select(Step).where(Step.run_id == run_id)).one()
                value = Rig(app, clock, run_id, step.id, step.provider, session.get(Run, run_id).configuration)
            yield value
    finally:
        app.state.engine.dispose()


@pytest.fixture
def rig(tmp_path, monkeypatch):
    with native_rig(tmp_path, monkeypatch) as value:
        yield value


@pytest.mark.parametrize("first_reopened", ["deployment", "owner"])
def test_paid_receipt_after_storage_clear_waits_for_both_funding_gates(rig, first_reopened):
    """Storage clears before the HTTP response; reopening either funder is insufficient."""
    def callback():
        rig.clock.seconds = 10
        rig.progress.append(("marked", rig.mark()))
        rig.owner_lock(True)
        rig.clock.seconds = 30
        checked = rig.clear()
        rig.progress.append(("cleared", checked["durability_gate_cleared"], checked["spending_unlocked"]))
        rig.clock.seconds = 40

    adapter = rig.native(callback)
    outcome = rig.deliver(adapter)
    assert rig.progress == [("marked", True), ("cleared", True, False), "callback_finished"]
    assert outcome["status"] == "persisted", outcome
    saved = rig.assert_saved_once(10)
    assert not durability.marker_pending(rig.settings.artifact_directory, control_directory=rig.settings.durability_control_directory)

    rig.clock.seconds = 900
    if first_reopened == "deployment":
        assert rig.deployment_unlock()["provider_requests"] == 0
    else:
        rig.owner_lock(False)
    reconcile_once(session_factory=rig.factory)
    rig.deliver(adapter)
    assert rig.receipt() == saved and len(rig.sent) == 1
    rig.assert_saved_once(10)

    rig.clock.seconds = 1200
    if first_reopened == "deployment":
        rig.owner_lock(False)
    else:
        assert rig.deployment_unlock()["provider_requests"] == 0
    reconcile_once(session_factory=rig.factory)
    with rig.factory() as session:
        run = session.get(Run, rig.run_id)
        assert run.status == "running" and run.stage == "proposals"
        assert run.active_seconds == 10 and aware(run.active_started_at) == rig.clock()
        assert remaining_active(run) == 590
    rig.deliver(adapter)
    assert rig.receipt() == saved and len(rig.sent) == 1


@pytest.mark.parametrize(("receipt_gate", "first_reopened", "retry_outcome"), [
    ("healthy", None, "succeeded"),
    ("marked", "deployment", "succeeded"),
    ("cleared", "owner", "succeeded"),
    ("marked", "owner", "calls_exhausted"),
    ("cleared", "deployment", "owner_cap"),
])
def test_transient_receipt_retains_one_bounded_retry(rig, monkeypatch, receipt_gate, first_reopened, retry_outcome):
    adapter = rig.native(lambda: None)
    generate_native = adapter.generate
    authorizations = []

    def generate(packet):
        with rig.factory() as session:
            step = session.get(Step, rig.step_id)
            attempt = session.scalars(select(Attempt).where(
                Attempt.step_id == rig.step_id, Attempt.status == "authorized",
            )).one()
            ledger = session.get(BudgetOperation, attempt.id)
            assert ledger.status == "reserved"
            assert attempt.lease_owner == step.lease_owner
            authorizations.append((attempt.id, attempt.lease_owner, aware(step.lease_expires_at),
                                   attempt.recovery_generation, attempt.authorization_epoch))
        if len(authorizations) == 1:
            rig.clock.seconds = 10
            if receipt_gate != "healthy":
                assert rig.mark()
                rig.owner_lock(True)
                if receipt_gate == "cleared":
                    assert rig.clear()["durability_gate_cleared"] and rig.gate_snapshot() == (False, False)
        elif retry_outcome == "calls_exhausted":
            assert rig.mark()
        else:
            return generate_native(packet)
        raise ProviderFailure("transient", retryable=True, retry_after=5, may_have_sent=False)

    monkeypatch.setattr(adapter, "generate", generate)

    def deliver(generation):
        return execute_step(rig.step_id, session_factory=rig.factory,
                            adapter_registry={rig.provider: adapter}, dispatch_generation=generation)

    initial = deliver(0)
    assert initial["status"] == "persisted"
    original = rig.receipt()
    assert len(authorizations) == 1 and rig.sent == []
    assert original["identity"][:2] == authorizations[0][:2]
    assert original["attempt"][:2] == ("failed", "proven_not_sent")
    assert original["attempt"][3] == "0"
    assert original["ledger"] == ("settled", "0")
    assert original["response"] == {
        "error_code": "transient", "requested_model": rig.configuration["models"][rig.provider],
        "reported_model": None, "reasoning_tokens": None,
        "provider_request_id": None, "provider_response_id": None,
        "provider_request_id_source": None,
    }
    assert original["step"] == ("pending", 1, 1, None)
    with rig.factory() as session:
        step, run = session.get(Step, rig.step_id), session.get(Run, rig.run_id)
        assert (step.lease_owner, step.lease_expires_at) == (None, None)
        control = run.configuration["step_dispatch"][step.id]
        retry = session.scalars(select(Outbox).where(
            Outbox.step_id == step.id, Outbox.kind == "execute", Outbox.payload["dispatch_generation"].as_integer() == 1,
        )).one()
        due = rig.clock() + timedelta(seconds=5)
        assert control["generation"] == 1 and control["not_before"] == due.isoformat()
        assert retry.status == "pending" and aware(retry.due_at) == due
    assert deliver(0) == {"status": "stale_dispatch_generation"}
    assert deliver(1) == {"status": "retry_wait", "not_before": due.isoformat()}

    rig.clock.seconds = 30
    if receipt_gate != "healthy":
        assert deliver(1) == {"status": "dispatch_paused"}
        if receipt_gate == "marked":
            assert rig.clear()["durability_gate_cleared"]
        if first_reopened == "deployment":
            assert rig.deployment_unlock()["provider_requests"] == 0
        else:
            rig.owner_lock(False)
        assert deliver(1) == {"status": "dispatch_paused"}
        assert rig.receipt() == original and len(authorizations) == 1 and rig.sent == []
        if first_reopened == "deployment":
            rig.owner_lock(False)
        else:
            assert rig.deployment_unlock()["provider_requests"] == 0
    if retry_outcome == "owner_cap":
        with rig.factory.begin() as session:
            _, owner = lock_policies(session, "owner_local")
            owner.metadata_json = {**owner.metadata_json, "daily_usd": "0"}

    retry_result = deliver(1)
    if retry_outcome == "owner_cap":
        assert retry_result == {"status": "policy_blocked", "code": "owner_daily_budget_exhausted"}
        assert len(authorizations) == 1 and rig.sent == []
    else:
        assert retry_result["status"] == "persisted" and retry_result["attempt_id"] != initial["attempt_id"]
        first, second = authorizations
        assert first[:2] == (initial["attempt_id"], original["identity"][1])
        assert second[0] == retry_result["attempt_id"] and second[1] != first[1]
        assert first[2] == rig.clock.start + timedelta(seconds=150)
        assert second[2] == rig.clock() + timedelta(seconds=150) and second[3:] == first[3:]
        assert len(rig.sent) == int(retry_outcome == "succeeded")
    assert deliver(0) == deliver(1) == {"status": "settled"}
    with rig.factory() as session:
        attempt = session.get(Attempt, initial["attempt_id"])
        ledger = session.get(BudgetOperation, attempt.id)
        assert (attempt.status, attempt.usage_certainty, attempt.completed_at) == (
            "failed", "proven_not_sent", original["attempt"][4])
        assert attempt.response_json == original["response"]
        assert (ledger.status, ledger.settled_usd) == original["ledger"]
        step = session.get(Step, rig.step_id)
        expected_calls = 1 if retry_outcome == "owner_cap" else 2
        assert step.calls == expected_calls
        assert step.status == ("succeeded" if retry_outcome == "succeeded" else "failed")
        assert len(session.scalars(select(Attempt).where(Attempt.step_id == step.id)).all()) == expected_calls
        retries = session.scalars(select(Event).where(
            Event.run_id == rig.run_id, Event.event_type == "step.retry_scheduled",
        )).all()
        assert len(retries) == 1 and retries[0].payload["calls_used"] == 1


@hypothesis_settings(max_examples=8, deadline=None, derandomize=True)
@given(schedule=st.lists(st.tuples(
    st.integers(min_value=2, max_value=7),
    st.integers(min_value=2, max_value=7),
    st.sampled_from(["both", "database_only", "marker_only"]),
    st.booleans(),
    st.booleans(),
), min_size=2, max_size=3))
def test_original_native_receipt_spans_recurrent_gate_classes_without_renewed_lease(schedule):
    """Exact active time and one receipt survive recurrent gates and funding order."""
    with tempfile.TemporaryDirectory(prefix="rr-adverse-native-") as directory, pytest.MonkeyPatch.context() as patch:
        with native_rig(Path(directory), patch) as rig:
            original, expected_progress = {}, []
            expected_active = sum(item[0] for item in schedule)

            def callback():
                with rig.factory() as session:
                    run, step = session.get(Run, rig.run_id), session.get(Step, rig.step_id)
                    original.update(lease=aware(step.lease_expires_at), fence=run.execution_fence, epoch=run.deployment_epoch, expiry=run.configuration["expires_at"], ticket=run.initial_admission_expires_at)
                for index, (active, outage, gate, observe, owner_first) in enumerate(schedule):
                    rig.clock.seconds += active
                    marked = rig.mark(gate)
                    signature = rig.gate_snapshot()
                    expected_signature = (gate != "database_only", gate != "marker_only")
                    rig.owner_lock(True)
                    if observe:
                        reconcile_once(session_factory=rig.factory)
                    rig.clock.seconds += outage
                    # The final HTTP return is during a fresh gate. All earlier
                    # episodes fully reopen inside the same original send.
                    if index == len(schedule) - 1:
                        rig.progress.append((index, "final_gate", marked, gate, signature))
                        expected_progress.append((index, "final_gate", True, gate, expected_signature))
                        break
                    checked = rig.clear()
                    if owner_first:
                        rig.owner_lock(False)
                    else:
                        rig.deployment_unlock()
                    reconcile_once(session_factory=rig.factory)
                    with rig.factory() as session:
                        run = session.get(Run, rig.run_id)
                        waiting = (run.status, run.active_seconds, run.active_started_at)
                    rig.clock.seconds += 3
                    if owner_first:
                        rig.deployment_unlock()
                    else:
                        rig.owner_lock(False)
                    reconcile_once(session_factory=rig.factory)
                    with rig.factory() as session:
                        run = session.get(Run, rig.run_id)
                        resumed = (run.status, run.active_seconds, aware(run.active_started_at))
                    counted = sum(item[0] for item in schedule[:index + 1])
                    rig.progress.append((index, "recovered", marked, signature, checked["durability_gate_cleared"], waiting, resumed))
                    expected_progress.append((index, "recovered", True, expected_signature, True, ("running", counted, None), ("running", counted, rig.clock())))
                with rig.factory() as session:
                    rig.progress.append(("original_lease", aware(session.get(Step, rig.step_id).lease_expires_at)))

            adapter = rig.native(callback)
            outcome = rig.deliver(adapter)
            assert rig.progress == [*expected_progress, ("original_lease", original["lease"]), "callback_finished"]
            assert len(expected_progress) == len(schedule)
            assert original["lease"] == rig.clock.start + timedelta(seconds=150)
            assert rig.clock() < original["lease"]
            assert outcome["status"] == "persisted", outcome
            saved = rig.assert_saved_once(expected_active)
            rig.clock.seconds = 900
            assert rig.clear()["durability_gate_cleared"]
            assert rig.deployment_unlock()["provider_requests"] == 0
            reconcile_once(session_factory=rig.factory)
            rig.deliver(adapter)
            assert rig.receipt() == saved and len(rig.sent) == 1
            rig.assert_saved_once(expected_active)
            rig.clock.seconds = 1200
            rig.owner_lock(False)
            reconcile_once(session_factory=rig.factory)
            with rig.factory() as session:
                run = session.get(Run, rig.run_id)
                assert run.status == "running" and run.stage == "proposals"
                assert run.active_seconds == expected_active and remaining_active(run) == 600 - expected_active
                assert aware(run.active_started_at) == rig.clock()
                assert (run.execution_fence, run.deployment_epoch, run.configuration["expires_at"], run.initial_admission_expires_at) == (original["fence"], original["epoch"], original["expiry"], original["ticket"])
                policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
                assert not policy.spending_locked and not policy.metadata_json["durability_compromised"]
            rig.deliver(adapter)
            assert rig.receipt() == saved and len(rig.sent) == 1
