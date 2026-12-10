"""Paid text work starts only while a useful, original deadline remains.

The workflow uses a private SQLite database and operator file. All upstream
traffic terminates in HTTPX's in-process transport; callbacks record evidence
and assertions run after the worker has returned.
"""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import importlib
import json
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from backend.tests.test_final_role_failover import Workflow
from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_providers import response_for
from round_robin.api.preflight import run_configuration
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, Base, BudgetOperation, PreflightRecord, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.fixtures import sample_brief
from round_robin.orchestration import admission, budget, configuration, policies
from round_robin.orchestration.budget import BudgetDenied
from round_robin.providers import http as provider_http
from round_robin.providers import streaming as provider_streaming
from round_robin.providers import transport as provider_transport
from round_robin.providers.base import PROVIDERS, ProviderFailure
from round_robin.providers.http import HTTPProvider
from round_robin.providers.inference import INFERENCE_POLICY
from round_robin.providers.simulated import SimulatedProvider
from round_robin.schemas.provider_configuration import ProviderConfiguration
from round_robin.worker import tasks


STAGES = ("intake", "proposal", "synthesis", "audit")
TAIL = {"intake": 190, "proposal": 190, "synthesis": 95, "audit": 0}
RUN_ID = "run_final_roles"


def latency(p50):
    return {
        "version": "stage-latency-v1", "basis": "uncalibrated_assumption",
        "stage_p50_seconds": {stage: float(p50) for stage in STAGES},
    }


class HTTPAdviser(HTTPProvider):
    """A production HTTP adapter with counted, locally generated responses."""

    def __init__(self, provider, frozen, factory):
        self.factory = factory
        self.sent = []
        self.authorizations = []
        self.faults = {}
        self.on_bound = None
        self.on_payload = None
        self.current_request = None
        self.simulator = SimulatedProvider(provider)
        super().__init__(provider, frozen, api_key="synthetic-deadline-key",
                         transport=httpx.MockTransport(self.respond))

    def conservative_bound(self, request):
        result = super().conservative_bound(request)
        if self.on_bound:
            self.on_bound(request)
        return result

    def _payload(self, request):
        result = super()._payload(request)
        if self.current_request is not None and self.on_payload:
            self.on_payload(request)
        return result

    def generate(self, request):
        self.current_request = request
        try:
            return super().generate(request)
        finally:
            self.current_request = None

    def respond(self, wire):
        request = self.current_request
        self.sent.append(request)
        with self.factory() as session:
            step = session.get(Step, request.step_id)
            attempt = session.scalars(select(Attempt).where(
                Attempt.step_id == request.step_id, Attempt.status == "authorized",
            )).one()
            operation = session.get(BudgetOperation, attempt.id)
            self.authorizations.append((attempt.status, operation.status, step.calls))
        fault = self.faults.get(request.stage)
        if fault:
            # The long, valid server wait leaves no automatic retry in 600 s.
            return httpx.Response(429, headers={"retry-after": str(fault)})
        content = self.simulator.generate(request).output.model_dump(mode="json")
        return httpx.Response(200, headers={"x-request-id": f"fixture-{request.step_id}"},
                              json=response_for(self.provider, content))


@pytest.fixture
def deadline_workflow(tmp_path, monkeypatch):
    monkeypatch.delenv("ROUND_ROBIN_REAL_MODEL_V0", raising=False)
    clock = SimpleNamespace(now=utcnow())
    for name in (
        "database.models", "database.services", "orchestration.admission", "orchestration.budget",
        "orchestration.configuration", "orchestration.controller", "orchestration.policies",
        "orchestration.circuits", "api.events", "api.preflight", "worker.tasks",
    ):
        monkeypatch.setattr(importlib.import_module("round_robin." + name), "utcnow", lambda: clock.now)
    engine = create_engine(f"sqlite:///{tmp_path / 'minimum-deadline.sqlite'}")
    Base.metadata.create_all(engine)
    artifacts, durability = tmp_path / "artifacts", tmp_path / "durability"
    factory = sessionmaker(engine, expire_on_commit=False, info={
        "artifact_directory": artifacts, "durability_control_directory": durability,
    })

    def build(*, p50=None, reserve=190, max_calls=2, max_requests=24):
        operator = synthetic_configuration()
        for capability in operator["capabilities"].values():
            capability["context_window_tokens"] = 131072
        operator["limits"].update(max_calls_per_step=max_calls, max_requests=max_requests)
        operator["finish_policy"].update(reserved_active_seconds=reserve, reserved_usd="0.40")
        if p50 is not None:
            operator["latency"] = latency(p50)
        path = tmp_path / "operator.json"
        path.write_text(json.dumps(operator))
        path.chmod(0o600)
        settings = replace(Settings(), database_url=str(engine.url), provider_config_file=path,
                           paid_access_enabled=True, execution_mode="live", real_model_v0=False,
                           artifact_directory=artifacts, durability_control_directory=durability)
        monkeypatch.setattr(configuration, "settings", settings)
        frozen = run_configuration(settings, "live")
        flow = Workflow(factory, settings, frozen)
        flow.registry = {name: HTTPAdviser(name, frozen, factory) for name in PROVIDERS}
        flow.clock = clock
        return flow

    try:
        yield build
    finally:
        engine.dispose()


def remaining(flow, seconds):
    """Move the saved active clock, without replacing deadline calculations."""
    with flow.factory.begin() as session:
        run = session.get(Run, RUN_ID)
        run.active_seconds = run.configuration["limits"]["active_seconds"] - seconds
        run.active_started_at = flow.clock.now if run.status == "running" else None


def model_operations(flow, step_id):
    with flow.factory() as session:
        return list(session.scalars(select(BudgetOperation).where(
            BudgetOperation.run_id == RUN_ID, BudgetOperation.kind == "model",
        ))), list(session.scalars(select(Attempt).where(Attempt.step_id == step_id)))


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("available", [0.5, 59.999], ids=["original-half-second", "below-default-minimum"])
def test_short_deadline_never_authorizes_or_sends_paid_work(deadline_workflow, stage, available):
    flow = deadline_workflow()
    step_id = flow.until(stage)
    before, _ = model_operations(flow, step_id)
    remaining(flow, TAIL[stage] + 25 + available)

    outcome = flow.execute(step_id)
    flow.execute(step_id)  # A duplicate delivery cannot reopen a skipped call.

    after, attempts = model_operations(flow, step_id)
    assert outcome["status"] in {"policy_skipped", "policy_blocked"}, outcome
    assert flow.sends(stage) == []
    assert {row.id for row in after} == {row.id for row in before}
    assert attempts == []
    with flow.factory() as session:
        assert session.get(Step, step_id).calls == 0


@pytest.mark.parametrize("stage", STAGES)
def test_model_authorization_itself_requires_the_useful_stage_window(deadline_workflow, stage):
    flow = deadline_workflow()
    step_id = flow.until(stage)
    remaining(flow, TAIL[stage] + 25 + 59.999)
    before, _ = model_operations(flow, step_id)
    with flow.factory.begin() as session:
        run, step = session.get(Run, RUN_ID), session.get(Step, step_id)
        with pytest.raises(BudgetDenied, match="finish_time_reserve"):
            budget.authorize_operation(session, run, "attempt_direct", "model", "0.01", step=step,
                                       finish_role=stage if stage in {"synthesis", "audit"} else None)
    after, attempts = model_operations(flow, step_id)
    assert {row.id for row in after} == {row.id for row in before}
    assert attempts == [] and flow.sends(stage) == []
    with flow.factory() as session:
        assert session.get(Step, step_id).calls == 0


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("p50,useful", [(None, 60), (20, 45), (60, 72)],
                         ids=["default-assumption", "minimum-floor", "larger-configured-latency"])
def test_useful_first_call_keeps_one_paid_receipt_and_never_resends(deadline_workflow, stage, p50, useful):
    flow = deadline_workflow(p50=p50)
    step_id = flow.until(stage)
    remaining(flow, TAIL[stage] + 25 + useful + 1)

    outcome = flow.execute(step_id)
    flow.execute(step_id)

    assert outcome["status"] == "persisted", outcome
    [(provider, request)] = flow.sends(stage)
    assert useful <= request.timeout_seconds <= useful + 1
    assert flow.registry[provider].authorizations[-1] == ("authorized", "reserved", 1)
    _, attempts = model_operations(flow, step_id)
    assert len(attempts) == 1
    with flow.factory() as session:
        step = session.get(Step, step_id)
        operation = session.get(BudgetOperation, attempts[0].id)
        assert step.calls == 1 and step.status == "succeeded"
        assert operation.status == "settled" and Decimal(operation.settled_usd) > 0
        assert Decimal(attempts[0].settled_usd) == Decimal(operation.settled_usd)
        assert attempts[0].provider_request_id == f"fixture-{step_id}"


def test_deadline_threshold_matrix_preserves_useful_window_and_full_retry_bound():
    from round_robin.orchestration.deadline_policy import request_timeout_seconds, useful_deadline_seconds

    for reserve in (50, 190, 240):
        for p50 in (20, 37.5, 50, 60, 75):
            configured = {"latency": latency(p50), "finish_policy": {"reserved_active_seconds": reserve}}
            useful = max(45.0, p50 * 1.2)
            for stage in STAGES:
                protected = (0 if stage == "audit" else max(190, reserve) / 2
                             if stage == "synthesis" else max(190, reserve)) + 25
                assert useful_deadline_seconds(configured, stage) == useful
                threshold = protected + useful
                for epsilon in (-0.000001, 0, 0.000001, 20):
                    value = threshold + epsilon
                    if epsilon < 0:
                        with pytest.raises(BudgetDenied, match="finish_time_reserve"):
                            request_timeout_seconds(configured, stage, "openai", value)
                    else:
                        timeout = request_timeout_seconds(configured, stage, "openai", value)
                        assert useful <= timeout <= 90
                        assert timeout <= value - protected
                retry_threshold = protected + 90 + 7 + 11
                for epsilon in (-0.000001, 0, 0.000001):
                    if epsilon <= 0:
                        with pytest.raises(BudgetDenied, match="finish_time_reserve"):
                            request_timeout_seconds(configured, stage, "openai", retry_threshold + epsilon,
                                                    retry=True, wait_seconds=7, capacity_delay_seconds=11)
                    else:
                        timeout = request_timeout_seconds(configured, stage, "openai", retry_threshold + epsilon,
                                                          retry=True, wait_seconds=7, capacity_delay_seconds=11)
                        assert useful <= timeout <= 90


def terminal_retry(flow, stage):
    step_id = flow.until(stage)
    source = flow.step(stage).provider
    flow.registry[source].faults[stage] = 600
    flow.execute(step_id)
    flow.finish()
    assert flow.step(stage).status == "failed"
    assert len(flow.sends(stage)) == 1
    return step_id, source


@pytest.mark.parametrize("stage", ["synthesis", "audit"])
@pytest.mark.parametrize("available,eligible", [(1, False), (60, False), (90, False), (90.001, True)])
def test_manual_retry_uses_same_clamped_reserve_and_full_window(deadline_workflow, stage, available, eligible):
    flow = deadline_workflow(reserve=50)
    step_id, source = terminal_retry(flow, stage)
    remaining(flow, TAIL[stage] + 25 + available)
    with flow.factory() as session:
        run = session.get(Run, RUN_ID)
        step = session.get(Step, step_id)
        shown = policies.retryable_steps(session, run)
        recovery = policies.plan_recovery(run, step, ProviderFailure("timeout", retryable=True, retry_after=0))
        assert [item.id for item in shown] == ([step_id] if eligible else [])
        assert recovery.retry is eligible

    app = create_app(flow.settings.database_url, settings=flow.settings)
    app.state.identity_provider = lambda request: "owner_final_roles"
    try:
        with TestClient(app) as client:
            with flow.factory() as session:
                version = session.get(Run, RUN_ID).version
            result = client.post(f"/api/runs/{RUN_ID}/retries", json={
                "command_id": str(uuid4()), "expected_run_version": version, "stage": stage,
            })
        assert result.status_code == (200 if eligible else 409), result.text
        if eligible:
            flow.advance()
            flow.registry[source].faults.clear()
            outcome = flow.execute(step_id)
            assert outcome["status"] == "persisted", outcome
            flow.execute(step_id)
            assert len(flow.sends(stage)) == 2
            with flow.factory() as session:
                assert session.get(Step, step_id).calls == 2
        else:
            assert len(flow.sends(stage)) == 1
            with flow.factory() as session:
                assert session.get(Step, step_id).calls == 1
    finally:
        app.state.engine.dispose()


def external_capacity(flow, *, own_run=False):
    with flow.factory.begin() as session:
        current = session.get(Run, RUN_ID)
        run_id = RUN_ID if own_run else "run_external"
        if not own_run:
            session.add(PreflightRecord(
                id="preflight_external", meeting_id=current.meeting_id, owner_id=current.owner_id,
                draft_revision=1, draft_hash="a" * 64, configuration_hash="b" * 64,
                payload={}, expires_at=flow.clock.now + timedelta(minutes=10),
            ))
            session.flush()
            session.add(Run(
                id=run_id, meeting_id=current.meeting_id, owner_id=current.owner_id,
                preflight_id="preflight_external", status="failed", input_snapshot=current.input_snapshot,
                configuration=current.configuration,
                initial_admission_expires_at=flow.clock.now + timedelta(minutes=30),
            ))
            session.flush()
        session.add(Step(id="capacity_step", run_id=run_id, stage="proposal", role_slot_id="capacity",
                         provider="google", status="authorized", calls=1, infrastructure_claims=1,
                         lease_owner="capacity_owner", lease_expires_at=flow.clock.now + timedelta(seconds=150)))
        session.flush()
        session.add(Attempt(id="capacity_attempt", run_id=run_id, step_id="capacity_step", provider="google",
                            status="authorized", authorized_at=flow.clock.now, lease_owner="capacity_owner",
                            reserved_usd="0.01", configuration={}))


@pytest.mark.parametrize("own_run", [False, True], ids=["external-paid-slot", "own-sibling-slot"])
def test_retry_accounts_for_actual_external_capacity_without_charging_own_sibling(deadline_workflow, own_run):
    flow = deadline_workflow()
    step_id, _ = terminal_retry(flow, "synthesis")
    remaining(flow, 300)
    external_capacity(flow, own_run=own_run)
    with flow.factory() as session:
        delay = admission.capacity_delay_seconds(session, exclude_run_id=RUN_ID)
        assert delay == (0 if own_run else 150)
        run, step = session.get(Run, RUN_ID), session.get(Step, step_id)
        shown = policies.retryable_steps(session, run)
        assert (step in shown) is own_run
        recovery = policies.plan_recovery(run, step, ProviderFailure("timeout", retryable=True, retry_after=0),
                                          capacity_delay_seconds=delay)
        assert recovery.retry is own_run
        if not own_run:
            attempt = session.get(Attempt, "capacity_attempt")
            assert admission.attempt_occupies_capacity(session, attempt)
            assert admission.provider_capacity_available(session, "google", mandatory=True)
    assert len(flow.sends("synthesis")) == 1


def test_queued_retry_rechecks_saved_clock_before_authorizing_second_call(deadline_workflow):
    flow = deadline_workflow()
    step_id = flow.until("synthesis")
    source = flow.step("synthesis").provider
    flow.registry[source].faults["synthesis"] = 2
    flow.execute(step_id)
    with flow.factory() as session:
        assert session.get(Step, step_id).status == "pending"
    before, attempts = model_operations(flow, step_id)
    assert len(attempts) == 1
    remaining(flow, 211)
    flow.clock.now += timedelta(seconds=2)
    flow.registry[source].faults.clear()

    outcome = flow.execute(step_id)

    after, attempts = model_operations(flow, step_id)
    assert outcome["status"] == "policy_blocked", outcome
    assert len(flow.sends("synthesis")) == 1 and len(attempts) == 1
    assert {row.id for row in after} == {row.id for row in before}
    with flow.factory() as session:
        assert session.get(Step, step_id).calls == 1


def test_fallback_time_budget_uses_selected_targets_request_bound():
    from round_robin.orchestration.deadline_policy import request_timeout_seconds

    configured = {
        "mode": "live", "funded": True, "inference_policy": INFERENCE_POLICY,
        "models": {"openai": "fixture-ordinary", "anthropic": "claude-sonnet-4-6", "google": "fixture-google"},
        "limits": {"max_calls_per_step": 2}, "fallbacks": {"synthesis": ["anthropic"]},
    }
    run = SimpleNamespace(configuration=configured, active_seconds=250, active_started_at=None)
    step = SimpleNamespace(stage="synthesis", provider="openai", calls=1, infrastructure_claims=1)
    # The clamped reasoning tail is 155+25; only 170 s remains for a request.
    assert request_timeout_seconds(configured, "synthesis", "anthropic", 350, retry=True) == 150
    result = policies.plan_recovery(run, step, ProviderFailure("authentication"))
    assert result.retry and result.fallback_provider == "anthropic"
    run.active_seconds = 270  # 330 remaining: exact 150 s retry boundary is closed.
    assert not policies.plan_recovery(run, step, ProviderFailure("authentication")).retry


@pytest.mark.parametrize("barrier", ["logical-call-cap", "global-call-cap", "spending-cap"])
def test_useful_deadline_cannot_expand_original_ledger_authority(deadline_workflow, barrier):
    flow = deadline_workflow(max_calls=1 if barrier == "logical-call-cap" else 2,
                             max_requests=6 if barrier == "global-call-cap" else 24)
    step_id = flow.until("synthesis")
    source = flow.step("synthesis").provider
    flow.registry[source].faults["synthesis"] = 2
    flow.execute(step_id)
    flow.clock.now += timedelta(seconds=2)
    if barrier == "spending-cap":
        with flow.factory.begin() as session:
            run = session.get(Run, RUN_ID)
            for bucket in lock_policies(session, run.owner_id):
                bucket.spending_locked = True
    flow.registry[source].faults.clear()
    flow.execute(step_id)
    assert len(flow.sends("synthesis")) == 1
    with flow.factory() as session:
        assert session.get(Step, step_id).calls == 1
        assert len(list(session.scalars(select(Attempt).where(Attempt.step_id == step_id)))) == 1


@pytest.mark.parametrize("when", ["before-authorization", "after-authorization", "adapter-preparation"])
def test_preparation_cannot_erode_useful_wire_window_into_a_paid_send(deadline_workflow, monkeypatch, when):
    flow = deadline_workflow()
    step_id = flow.until("intake")
    adapter = flow.registry["openai"]
    mono = SimpleNamespace(now=1000.0)
    time_source = SimpleNamespace(monotonic=lambda: mono.now, sleep=tasks.time.sleep)
    for module in (tasks, provider_http):
        monkeypatch.setattr(module, "time", time_source)
    remaining(flow, 190 + 25 + 61)
    advanced = []

    def elapse(request):
        if not advanced:
            advanced.append(True)
            mono.now += 2

    if when == "before-authorization":
        adapter.on_bound = elapse
    elif when == "adapter-preparation":
        adapter.on_payload = elapse
    else:
        original_start = tasks.threading.Thread.start

        def start_after_commit(thread):
            mono.now += 2
            return original_start(thread)

        monkeypatch.setattr(tasks.threading.Thread, "start", start_after_commit)

    outcome = flow.execute(step_id)

    assert adapter.sent == [], outcome
    _, attempts = model_operations(flow, step_id)
    with flow.factory() as session:
        step = session.get(Step, step_id)
        if when == "before-authorization":
            assert attempts == [] and step.calls == 0
        else:
            assert len(attempts) == 1 and step.calls == 1
            operation = session.get(BudgetOperation, attempts[0].id)
            assert attempts[0].usage_certainty == "proven_not_sent"
            assert operation.status == "settled" and Decimal(operation.settled_usd) == 0
    flow.execute(step_id)
    assert adapter.sent == []


@pytest.mark.parametrize("delay,after_headers,certainty", [
    (0.5, False, "reported"), (2, False, "proven_not_sent"), (2, True, "unknown"),
], ids=["tls-leaves-useful-time", "tls-leaves-too-little-time", "header-already-written"])
def test_transport_rechecks_useful_window_after_tls_and_retains_partial_send_exposure(
    deadline_workflow, monkeypatch, delay, after_headers, certainty,
):
    flow = deadline_workflow()
    step_id = flow.until("intake")
    remaining(flow, 190 + 25 + 61)
    adapter = flow.registry["openai"]
    mono = SimpleNamespace(now=1000.0)
    time_source = SimpleNamespace(monotonic=lambda: mono.now, sleep=tasks.time.sleep)
    for module in (tasks, provider_http, provider_streaming, provider_transport):
        monkeypatch.setattr(module, "time", time_source)

    class LocalConnection:
        def __init__(self):
            self.writes = []
            self.handshakes = []
            self.response = None

        def connect_tcp(self, host, port, **options):
            return self

        def start_tls(self, ssl_context, server_hostname=None, timeout=None):
            self.handshakes.append(server_hostname)
            if not after_headers:
                mono.now += delay
            return self

        def get_extra_info(self, info):
            return self if info == "socket" else None

        def settimeout(self, timeout):
            pass

        def sendall(self, data):
            self.writes.append(data)
            if len(self.writes) == 1 and after_headers:
                mono.now += delay

        def read(self, max_bytes, timeout=None):
            if self.response is None:
                content = adapter.simulator.generate(adapter.current_request).output.model_dump(mode="json")
                body = json.dumps(response_for("openai", content)).encode()
                self.response = (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                                 + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
            chunk, self.response = self.response[:max_bytes], self.response[max_bytes:]
            return chunk

        def close(self):
            pass

    connection = LocalConnection()
    monkeypatch.setattr(provider_transport, "_addresses", lambda host, port, deadline: ["192.0.2.1"])
    monkeypatch.setattr(provider_transport.httpcore, "SyncBackend", lambda: connection)
    adapter.transport = provider_transport.DeadlineHTTPTransport(1061)

    outcome = flow.execute(step_id)

    assert outcome["status"] == "persisted", outcome
    assert connection.handshakes == ["api.openai.com"]
    _, attempts = model_operations(flow, step_id)
    assert len(attempts) == 1
    with flow.factory() as session:
        operation = session.get(BudgetOperation, attempts[0].id)
        assert attempts[0].usage_certainty == certainty
        assert session.get(Step, step_id).calls == 1
        if certainty == "proven_not_sent":
            assert connection.writes == []
            assert operation.status == "settled" and Decimal(operation.settled_usd) == 0
        elif certainty == "unknown":
            assert len(connection.writes) == 1
            assert operation.status == "unknown" and Decimal(operation.reserved_usd) > 0
        else:
            assert b"\r\n\r\n" in b"".join(connection.writes)
            assert operation.status == "settled" and Decimal(operation.settled_usd) > 0
    writes = list(connection.writes)
    flow.execute(step_id)
    assert connection.writes == writes


@pytest.mark.parametrize("value", [0, -1, float("inf"), float("nan")])
def test_operator_latency_requires_finite_positive_stage_p50(value):
    operator = synthetic_configuration()
    operator["latency"] = latency(50)
    operator["latency"]["stage_p50_seconds"]["proposal"] = value
    with pytest.raises(ValidationError):
        ProviderConfiguration.model_validate(operator)


@pytest.mark.parametrize("change", ["missing-stage", "extra-stage", "unknown-basis", "unknown-version"])
def test_operator_latency_rejects_incomplete_or_unknown_scope(change):
    operator = synthetic_configuration()
    operator["latency"] = latency(50)
    if change == "missing-stage":
        del operator["latency"]["stage_p50_seconds"]["audit"]
    elif change == "extra-stage":
        operator["latency"]["stage_p50_seconds"]["unknown"] = 50.0
    elif change == "unknown-basis":
        operator["latency"]["basis"] = "guaranteed"
    else:
        operator["latency"]["version"] = "unknown"
    with pytest.raises(ValidationError):
        ProviderConfiguration.model_validate(operator)


@pytest.mark.parametrize("active,p50,blocked", [(359, None, True), (360, None, False), (383, 60, True),
                                               (384, 60, False), (600, 75, True), (600, 76, True)])
def test_new_preflight_refuses_infeasible_active_or_request_time_without_start(tmp_path, monkeypatch, active, p50, blocked):
    operator = synthetic_configuration()
    operator["limits"]["active_seconds"] = active
    if p50 is not None:
        operator["latency"] = latency(p50)
    path = tmp_path / "operator.json"
    path.write_text(json.dumps(operator))
    path.chmod(0o600)
    settings = replace(Settings(), provider_config_file=path, paid_access_enabled=True, execution_mode="live", real_model_v0=False,
                       artifact_directory=tmp_path / "artifacts", durability_control_directory=tmp_path / "durability")
    monkeypatch.setattr(configuration, "settings", settings)
    # Structural parsing remains available for previously authorized receipts.
    frozen = run_configuration(settings, "live")
    assert frozen["limits"]["active_seconds"] == active
    app = create_app(f"sqlite:///{tmp_path / 'preflight.sqlite'}", settings=settings, initialize=True)
    try:
        with TestClient(app) as client:
            meeting = client.post("/api/meetings", json={
                "command_id": str(uuid4()), "brief": sample_brief().model_dump(mode="json"),
            }).json()
            with app.state.session_factory.begin() as session:
                for bucket in lock_policies(session, "owner_local"):
                    bucket.spending_locked, bucket.limit_usd = False, "10"
                    bucket.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}
            quote_response = client.post(f"/api/meetings/{meeting['id']}/preflight", json={
                "command_id": str(uuid4()), "expected_draft_revision": 1, "mode": "live",
            })
            assert quote_response.status_code == 200, quote_response.text
            quote = quote_response.json()
            assert bool(quote["blockers"]) is blocked, quote["blockers"]
            if blocked:
                result = client.post(f"/api/meetings/{meeting['id']}/runs", json={
                    "command_id": str(uuid4()), "preflight_id": quote["id"], "expected_draft_revision": 1,
                })
                assert result.status_code == 409, result.text
                with app.state.session_factory() as session:
                    assert session.scalar(select(Run)) is None
                    assert session.scalar(select(Attempt)) is None
                    assert session.scalar(select(BudgetOperation).where(BudgetOperation.kind == "model")) is None
    finally:
        app.state.engine.dispose()


@pytest.mark.parametrize(
    "openai_model,anthropic_model,synthesis_p50,audit_p50,audit_route,blocked",
    [
        ("synthetic-openai-model", "claude-sonnet-4-6", 100, 50, ("anthropic", "google"), True),
        ("synthetic-openai-model", "claude-sonnet-4-6", 75, 50, ("anthropic", "google"), True),
        ("gpt-5-mini", "claude-sonnet-4-6", 100, 50, ("anthropic", "google"), False),
        ("gpt-5-mini", "synthetic-anthropic-model", 100, 50, ("google",), True),
        ("synthetic-openai-model", "claude-sonnet-4-6", 50, 50, ("anthropic", "google"), False),
        ("gpt-5-mini", "claude-sonnet-4-6", 100, 100, ("anthropic", "openai"), False),
    ],
    ids=[
        "ordinary-initial-excluded-from-supported-fallback",
        "initial-useful-minimum-equals-ordinary-ceiling",
        "supported-initial-with-ordinary-proposal-only-vendor",
        "ordinary-recovery-target-cannot-fit",
        "ordinary-initial-fits-lower-stage-estimate",
        "supported-final-routes-with-ordinary-proposal-only-vendor",
    ],
)
def test_mixed_model_preflight_checks_initial_and_recovery_stage_targets_before_start(
    tmp_path, monkeypatch, openai_model, anthropic_model, synthesis_p50, audit_p50, audit_route, blocked,
):
    operator = synthetic_configuration()
    operator["models"].update(openai=openai_model, anthropic=anthropic_model)
    operator["limits"]["active_seconds"] = 600
    operator["finish_policy"]["reserved_active_seconds"] = 310
    operator["fallbacks"] = {
        "intake": ["openai"], "synthesis": ["anthropic"], "audit": list(audit_route),
    }
    operator["latency"] = latency(50)
    operator["latency"]["stage_p50_seconds"].update(synthesis=float(synthesis_p50), audit=float(audit_p50))
    for capability in operator["capabilities"].values():
        capability["context_window_tokens"] = 131072
    assert ProviderConfiguration.model_validate(operator)
    path = tmp_path / "mixed-model-operator.json"
    path.write_text(json.dumps(operator))
    path.chmod(0o600)
    settings = replace(Settings(), provider_config_file=path, paid_access_enabled=True, execution_mode="live", real_model_v0=False,
                       artifact_directory=tmp_path / "artifacts", durability_control_directory=tmp_path / "durability")
    monkeypatch.setattr(configuration, "settings", settings)
    frozen = run_configuration(settings, "live")
    assert frozen["inference_policy"] == INFERENCE_POLICY
    assert frozen["models"]["google"] == "synthetic-google-model"
    app = create_app(f"sqlite:///{tmp_path / 'mixed-target-preflight.sqlite'}", settings=settings, initialize=True)
    try:
        with TestClient(app) as client:
            meeting_response = client.post("/api/meetings", json={
                "command_id": str(uuid4()), "brief": sample_brief().model_dump(mode="json"),
            })
            assert meeting_response.status_code == 201, meeting_response.text
            meeting = meeting_response.json()
            with app.state.session_factory.begin() as session:
                for bucket in lock_policies(session, "owner_local"):
                    bucket.spending_locked, bucket.limit_usd = False, "10"
                    bucket.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}
            quote_response = client.post(f"/api/meetings/{meeting['id']}/preflight", json={
                "command_id": str(uuid4()), "expected_draft_revision": 1, "mode": "live",
            })
            assert quote_response.status_code == 200, quote_response.text
            quote = quote_response.json()
            result = client.post(f"/api/meetings/{meeting['id']}/runs", json={
                "command_id": str(uuid4()), "preflight_id": quote["id"], "expected_draft_revision": 1,
            })
            assert result.status_code == (409 if blocked else 202), result.text
            assert bool(quote["blockers"]) is blocked, quote["blockers"]
            with app.state.session_factory() as session:
                assert session.scalar(select(Attempt)) is None
                assert session.scalar(select(BudgetOperation).where(BudgetOperation.kind == "model")) is None
                if blocked:
                    assert session.scalar(select(Run)) is None
                    assert session.scalar(select(Step)) is None
                else:
                    assert session.scalar(select(Run.id)) == result.json()["id"]
    finally:
        app.state.engine.dispose()


@pytest.mark.parametrize("moderator,blocked", [("anthropic", True), ("openai", False)],
                         ids=["ordinary-saved-moderator", "supported-saved-moderator"])
def test_mixed_model_time_feasibility_honors_saved_initial_moderator(moderator, blocked):
    from round_robin.orchestration.deadline_policy import minimum_active_seconds, request_timeout_seconds

    # The saved runtime supports this existing override independently of the
    # operator schema; feasibility must follow the same initial target lookup.
    configured = {
        "mode": "live", "funded": True, "inference_policy": INFERENCE_POLICY,
        "models": {"openai": "gpt-5-mini", "anthropic": "synthetic-anthropic-model",
                   "google": "synthetic-google-model"},
        "limits": {"active_seconds": 600}, "finish_policy": {"reserved_active_seconds": 310},
        "moderators": {"synthesis": moderator},
        "fallbacks": {"intake": ["openai"], "synthesis": ["openai"], "audit": ["google"]},
        "latency": latency(50),
    }
    configured["latency"]["stage_p50_seconds"]["synthesis"] = 100.0
    initial = configured["moderators"]["synthesis"]
    if blocked:
        with pytest.raises(BudgetDenied, match="finish_time_reserve"):
            request_timeout_seconds(configured, "synthesis", initial, 600)
        with pytest.raises(BudgetDenied, match="finish_time_reserve"):
            minimum_active_seconds(configured)
    else:
        assert request_timeout_seconds(configured, "synthesis", initial, 600) == 150
        assert minimum_active_seconds(configured) == 480


from hypothesis import HealthCheck, example, given, settings as hypothesis_settings, strategies as st
from sqlalchemy import event
import shutil


def _exercise_original_deadline_history(deadline_workflow, monkeypatch, stage, delays, *, body_us=0):
    """Exercise persisted authorization and HTTP with one original active window."""
    construction_us, authorization_us, commit_us, send_us = delays
    flow = deadline_workflow()
    initial_wall = flow.clock.now
    attached = False
    phases = {name: [] for name in ("construction", "authorization", "commit", "send")}
    payload_requests, wire_observations = [], []
    try:
        step_id = flow.until(stage)
        remaining(flow, TAIL[stage] + 25 + 85)
        before_operations, _ = model_operations(flow, step_id)
        origin = flow.clock.now
        mono = SimpleNamespace(now=1000.0)
        original_deadline = mono.now + 85
        with flow.factory() as session:
            adapter = flow.registry[session.get(Step, step_id).provider]

        def advance(microseconds):
            mono.now += microseconds / 1_000_000
            flow.clock.now += timedelta(microseconds=microseconds)

        def committed(session):
            authorized = any(isinstance(row, Attempt) and row.step_id == step_id and row.status == "authorized"
                             for row in session.identity_map.values())
            if authorized and not phases["commit"]:
                phases["commit"].append(commit_us)
                advance(commit_us)

        def quote(request):
            if adapter.current_request is None and not phases["authorization"]:
                phases["authorization"].append(authorization_us)
                advance(authorization_us)

        def payload(request):
            if not phases["send"]:
                payload_requests.append(request)
                phases["send"].append(send_us)
                advance(send_us)

        native_response = adapter.respond

        def response(wire):
            elapsed = (flow.clock.now - origin).total_seconds()
            wire_observations.append({"monotonic": mono.now, "protected_available": 85 - elapsed,
                                      "deadline": adapter.current_request.deadline_monotonic})
            result = native_response(wire)
            advance(body_us)
            return result

        with monkeypatch.context() as phase_patch:
            time_source = SimpleNamespace(monotonic=lambda: mono.now, sleep=tasks.time.sleep)
            for module in (tasks, provider_http, provider_streaming, provider_transport):
                phase_patch.setattr(module, "time", time_source)
            native_advisory_policy = tasks.configured_advisory_policy

            def policy(configuration):
                result = native_advisory_policy(configuration)
                if not phases["construction"]:
                    phases["construction"].append(construction_us)
                    advance(construction_us)
                return result

            phase_patch.setattr(tasks, "configured_advisory_policy", policy)
            adapter.on_bound, adapter.on_payload = quote, payload
            adapter.transport = httpx.MockTransport(response)
            event.listen(flow.factory.class_, "after_commit", committed)
            attached = True
            outcome = flow.execute(step_id)
            event.remove(flow.factory.class_, "after_commit", committed)
            attached = False
            flow.execute(step_id)

        before_authorization = 85 - (construction_us + authorization_us) / 1_000_000
        at_send = before_authorization - (commit_us + send_us) / 1_000_000
        should_authorize = before_authorization >= 60
        should_send = should_authorize and at_send >= 60
        details = {"stage": stage, "delays_us": delays, "phases": phases, "body_us": body_us,
                   "original_deadline": original_deadline, "payload_deadlines":
                   [request.deadline_monotonic for request in payload_requests],
                   "wire": wire_observations, "outcome": outcome}
        assert phases["construction"] == [construction_us], details
        target_sent = [request for request in adapter.sent if request.step_id == step_id]
        assert len(target_sent) == len(wire_observations) == int(should_send), details
        if should_authorize:
            assert phases["authorization"] == [authorization_us], details
            if before_authorization - commit_us / 1_000_000 >= 60:
                assert phases["send"] == [send_us], details
        for request in payload_requests:
            assert request.deadline_monotonic <= original_deadline + 1e-9, details
        after_operations, attempts = model_operations(flow, step_id)
        with flow.factory() as session:
            step = session.get(Step, step_id)
            assert step.calls == len(attempts) == int(should_authorize), details
            if not should_authorize:
                assert {row.id for row in after_operations} == {row.id for row in before_operations}, details
                assert phases["commit"] == [], details
            else:
                [attempt] = attempts
                operation = session.get(BudgetOperation, attempt.id)
                assert phases["commit"] == [commit_us], details
                assert attempt.completed_at is not None, details
                assert Decimal(operation.reserved_usd) == Decimal(attempt.reserved_usd) > 0, details
                if not should_send:
                    assert attempt.usage_certainty == "proven_not_sent", details
                    assert operation.status == "settled" and Decimal(operation.settled_usd) == 0, details
                    assert budget.operations_exposure([operation]) == 0, details
                elif body_us > at_send * 1_000_000:
                    assert attempt.status == attempt.usage_certainty == operation.status == "unknown", details
                    assert attempt.settled_usd is None and operation.settled_usd is None, details
                    assert budget.operations_exposure([operation]) == Decimal(operation.reserved_usd), details
                else:
                    assert step.status == attempt.status == "succeeded", details
                    assert attempt.usage_certainty == "reported" and operation.status == "settled", details
                    assert Decimal(attempt.settled_usd) == Decimal(operation.settled_usd) > 0, details
        for observed in wire_observations:
            assert observed["protected_available"] >= 60, details
            assert observed["deadline"] - observed["monotonic"] >= 60, details
            if sum(delays) == 25_000_000:
                assert observed["deadline"] - observed["monotonic"] == pytest.approx(60, abs=1e-9), details
    finally:
        if attached:
            event.remove(flow.factory.class_, "after_commit", committed)
        # The existing fixture has fixed run IDs. Each generated history gets
        # fresh native rows and private artifacts before the next example.
        with flow.factory.begin() as session:
            for table in reversed(Base.metadata.sorted_tables):
                session.execute(table.delete())
        for directory in (flow.settings.artifact_directory, flow.settings.durability_control_directory):
            if directory is not None and directory.exists():
                shutil.rmtree(directory)
        flow.clock.now = initial_wall


def test_request_construction_and_commit_delay_cannot_renew_original_active_deadline(deadline_workflow, monkeypatch):
    _exercise_original_deadline_history(deadline_workflow, monkeypatch, "intake", (20_000_000, 0, 6_000_000, 0))


@hypothesis_settings(max_examples=12, deadline=None, database=None, derandomize=True,
                     suppress_health_check=[HealthCheck.function_scoped_fixture])
@example(stage="intake", delays=(20_000_000, 0, 5_000_000, 0))
@example(stage="proposal", delays=(0, 20_000_000, 0, 5_000_000))
@example(stage="synthesis", delays=(10_000_000, 10_000_000, 5_000_001, 0))
@example(stage="audit", delays=(25_000_001, 0, 0, 0))
@given(stage=st.sampled_from(STAGES), delays=st.sampled_from([
    (20_000_000, 0, 5_000_000, 0), (20_000_000, 0, 5_000_001, 0),
    (0, 20_000_000, 0, 5_000_000), (10_000_000, 10_000_000, 5_000_001, 0),
    (10_000_000, 10_000_000, 5_000_000, 0), (0, 0, 25_000_000, 0),
    (25_000_001, 0, 0, 0), (0, 25_000_001, 0, 0),
    (0, 0, 0, 25_000_001), (1_000_000, 22_999_999, 0, 1_000_000),
]))
def test_original_active_deadline_is_preserved_across_preparation_phases(
    deadline_workflow, monkeypatch, stage, delays,
):
    _exercise_original_deadline_history(deadline_workflow, monkeypatch, stage, delays)


def test_response_after_original_deadline_retains_sent_unknown_exposure(deadline_workflow, monkeypatch):
    _exercise_original_deadline_history(deadline_workflow, monkeypatch, "intake",
                                        (20_000_000, 0, 5_000_000, 0), body_us=60_000_001)
