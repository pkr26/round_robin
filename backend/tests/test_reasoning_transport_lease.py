"""A worker's initial send window extends through TLS to each request write."""

from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import Decimal
import json
from types import SimpleNamespace

import httpcore
import httpx
import pytest
from sqlalchemy import select

from backend.tests.test_orchestration import factory as factory, seed
from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_providers import response_for
from backend.tests.test_reasoning_truncation_retry import SyntheticReasoningEndpoint, _wire_result
from backend.tests.test_reasoning_wire_deadline import _synthesis_step
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database import models, services
from round_robin.database.models import Attempt, BudgetOperation, Step
from round_robin.database.services import lock_policies
from round_robin.dispatcher import service as dispatcher
from round_robin.orchestration import admission, budget, configuration, controller, policies
from round_robin.providers import http, streaming, transport
from round_robin.providers.inference import FINAL_LEASE_SECONDS, INFERENCE_POLICY, ORDINARY_LEASE_SECONDS, PERSISTENCE_MARGIN_SECONDS
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker import tasks


@dataclass(frozen=True)
class _History:
    boundary: str
    offset_us: int
    after_header: bool = False
    fail_body: bool = False


_HISTORIES = [
    pytest.param(_History(boundary, offset), id=f"tls-{boundary}-{position}")
    for boundary in ("send-cutoff", "lease-expiry")
    for position, offset in (("just-before", -1), ("at", 0), ("just-after", 1))
] + [
    pytest.param(_History("send-cutoff", -1, after_header=True), id="live-between-writes"),
    pytest.param(_History("send-cutoff", 0, after_header=True), id="cutoff-between-writes"),
    pytest.param(_History("lease-expiry", 0, after_header=True), id="expiry-between-writes"),
    pytest.param(_History("send-cutoff", -1, fail_body=True), id="second-socket-write-fails"),
] + [
    pytest.param(_History("useful-window", offset), id=f"tls-useful-window-{position}")
    for position, offset in (("just-before", -1), ("at", 0), ("just-after", 1))
] + [
    pytest.param(_History("useful-window", -1, after_header=True), id="useful-window-between-writes"),
    pytest.param(_History("useful-window", -1, fail_body=True), id="useful-window-second-socket-write-fails"),
]


class _SyntheticConnection:
    """In-process TCP, TLS, and socket boundary for the real HTTP/1.1 transport."""

    def __init__(self, history, advance_wall):
        self.history = history
        self.advance_wall = advance_wall
        self.connects = []
        self.handshakes = []
        self.writes = []
        self.reads = 0
        self.closed = False
        self.write_failed = False
        self.response = b""

    def connect_tcp(self, host, port, timeout=None, **options):
        self.connects.append((host, port, timeout))
        return self

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self.handshakes.append((server_hostname, timeout))
        if not self.history.after_header:
            self.advance_wall()
        return self

    def get_extra_info(self, info):
        return self if info == "socket" else None

    def settimeout(self, timeout):
        pass

    def sendall(self, data):
        if not data:
            return
        self.writes.append(data)
        if len(self.writes) == 1 and self.history.after_header:
            self.advance_wall()
        if len(self.writes) == 2 and self.history.fail_body:
            self.write_failed = True
            raise OSError("Synthetic failed request body write")

    def read(self, max_bytes, timeout=None):
        self.reads += 1
        if self.write_failed:
            raise httpcore.ReadError("Synthetic connection closed after failed write")
        chunk, self.response = self.response[:max_bytes], self.response[max_bytes:]
        return chunk

    def close(self):
        self.closed = True


class _SocketEndpoint(http.HTTPProvider):
    def __init__(self, config, connection):
        super().__init__("openai", config, api_key="synthetic")
        self.connection = connection
        self.simulator = SimulatedProvider("openai")
        self.requests = []

    def generate(self, request):
        self.requests.append(request)
        answer = self.simulator.generate(request).output.model_dump(mode="json")
        wire_request = httpx.Request("POST", "https://provider.invalid", json={"stream": request.stream})
        response = _wire_result(self.provider, wire_request, response_for(self.provider, answer))
        headers = b"".join(name + b": " + value + b"\r\n" for name, value in response.headers.raw)
        self.connection.response = b"HTTP/1.1 200 OK\r\n" + headers + b"connection: close\r\n\r\n" + response.content
        return super().generate(request)


@pytest.fixture
def funded_transport_run(factory, tmp_path, monkeypatch):
    def start(profiled):
        operator = synthetic_configuration()
        if profiled:
            operator["models"] = {"openai": "gpt-5-mini", "anthropic": "claude-sonnet-4-6", "google": "gemini-3-flash-preview"}
        operator["finish_policy"]["reserved_usd"] = "0.8"
        operator["limits"]["per_run_usd"] = "3"
        for provider, pricing in operator["pricing"].items():
            pricing.update(input_usd_per_million="1", output_usd_per_million="10",
                           billable_output_bound_tokens=24_576)
            operator["capabilities"][provider]["context_window_tokens"] = 400_000
        operator_file = tmp_path / "operator.json"
        operator_file.write_text(json.dumps(operator))
        operator_file.chmod(0o600)
        artifacts, durability = tmp_path / "artifacts", tmp_path / "durability"
        settings = replace(Settings(), provider_config_file=operator_file, paid_access_enabled=True, execution_mode="live",
                           artifact_directory=artifacts, durability_control_directory=durability)
        monkeypatch.setattr(configuration, "settings", settings)
        monkeypatch.setenv("ROUND_ROBIN_DURABILITY_CONTROL_DIRECTORY", str(durability))
        factory.configure(info={"artifact_directory": artifacts, "durability_control_directory": durability})
        config = run_configuration(settings, "live")
        assert config["funded"] and config.get("inference_policy") == (INFERENCE_POLICY if profiled else None)
        run_id = seed(factory, config=config)
        with factory.begin() as session:
            for policy in lock_policies(session, "owner_test"):
                policy.spending_locked = False
                policy.limit_usd = "10"
                policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}
        return config, run_id

    return start


@pytest.mark.parametrize("mode", ("ordinary-profiled", "ordinary-legacy", "final-streamed"))
@pytest.mark.parametrize("history", _HISTORIES)
def test_lease_window_at_socket_write_controls_usage_certainty(factory, funded_transport_run, monkeypatch, mode, history):
    profiled = mode != "ordinary-legacy"
    final = mode == "final-streamed"
    config, run_id = funded_transport_run(profiled)
    if final:
        preparation_adapters = {
            provider: SyntheticReasoningEndpoint(provider, config, target=None, budgets=[])
            for provider in config["models"]
        }
        step_id = _synthesis_step(factory, run_id, preparation_adapters)
    else:
        with factory.begin() as session:
            controller.advance_run(session, admission.lock_work_run(session, run_id))
            step_id = session.scalars(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake")).one()

    initial_wall = models.utcnow()
    clock = SimpleNamespace(wall=initial_wall, monotonic=1_000.0)
    for module in (models, services, admission, budget, configuration, controller, policies, tasks, dispatcher):
        monkeypatch.setattr(module, "utcnow", lambda: clock.wall)
    monotonic_time = SimpleNamespace(monotonic=lambda: clock.monotonic, sleep=tasks.time.sleep)
    for module in (tasks, http, streaming, transport):
        monkeypatch.setattr(module, "time", monotonic_time)

    attempts = select(Attempt).where(Attempt.step_id == step_id)
    observations = []

    def move_wall_clock():
        with factory() as session:
            step = session.get(Step, step_id)
            attempt = session.scalars(attempts).one()
            operation = session.get(BudgetOperation, attempt.id)
            expiry = budget.aware(step.lease_expires_at)
            before = step.status, attempt.status, operation.status
        boundary = expiry
        if history.boundary in {"send-cutoff", "useful-window"}:
            boundary -= timedelta(seconds=PERSISTENCE_MARGIN_SECONDS)
        if history.boundary == "useful-window":
            boundary -= timedelta(seconds=60)
        clock.wall = boundary + timedelta(microseconds=history.offset_us)
        clock.monotonic += 1
        dispatcher.reconcile_once(session_factory=factory)
        with factory() as session:
            step = session.get(Step, step_id)
            attempt = session.scalars(attempts).one()
            operation = session.get(BudgetOperation, attempt.id)
            after = step.status, attempt.status, operation.status
        observations.append((expiry, before, after))

    connection = _SyntheticConnection(history, move_wall_clock)
    monkeypatch.setattr(transport, "_addresses", lambda host, port, deadline: ["192.0.2.1"])
    monkeypatch.setattr(transport.httpcore, "SyncBackend", lambda: connection)
    endpoint = _SocketEndpoint(config, connection)
    outcome = tasks.execute_step(step_id, session_factory=factory, adapter_registry={"openai": endpoint})

    (request,) = endpoint.requests
    assert request.stream is final
    assert (request.reasoning_effort is not None) is profiled
    assert clock.monotonic == 1_001.0 < request.deadline_monotonic
    assert request.deadline_monotonic == 1_000.0 + request.timeout_seconds
    assert connection.connects == [("192.0.2.1", 443, request.timeout_seconds)]
    assert connection.handshakes == [("api.openai.com", request.timeout_seconds)]
    assert connection.closed
    (expiry, before, after), = observations
    assert expiry == initial_wall + timedelta(seconds=FINAL_LEASE_SECONDS if final else ORDINARY_LEASE_SECONDS)
    original_cutoff = expiry - timedelta(seconds=PERSISTENCE_MARGIN_SECONDS)
    authorized = ("authorized", "authorized", "reserved")
    assert before == authorized
    assert after == (("failed", "unknown", "unknown") if clock.wall >= expiry else authorized)

    # Default stage p50=50 requires at least 60 seconds at each write. The
    # original cutoff histories remain present and now prove no tiny send.
    may_write_body = (original_cutoff - clock.wall).total_seconds() >= 60
    expected_writes = 2 if may_write_body else int(history.after_header)
    assert len(connection.writes) == expected_writes
    if expected_writes:
        assert connection.writes[0].startswith(b"POST /v1/responses HTTP/1.1\r\n")
    if expected_writes == 2:
        payload = json.loads(connection.writes[1])
        assert payload.get("stream", False) is final
        assert "deadline_monotonic" not in payload and "send_window_open" not in payload

    with factory() as session:
        step = session.get(Step, step_id)
        attempt = session.scalars(attempts).one()
        operation = session.get(BudgetOperation, attempt.id)
        assert step.calls == 1 and attempt.completed_at is not None
        assert Decimal(attempt.reserved_usd) == Decimal(operation.reserved_usd) > 0
        assert "deadline_monotonic" not in attempt.request_json and "send_window_open" not in attempt.request_json
        if expected_writes == 0:
            assert not connection.write_failed
            assert connection.reads == 0 and step.result_json is None
            assert attempt.usage_certainty == "proven_not_sent" and operation.status == "settled"
            assert Decimal(attempt.settled_usd) == Decimal(operation.settled_usd) == budget.operations_exposure([operation]) == 0
            if clock.wall >= expiry:
                assert outcome["status"] == "late_usage_reconciled"
                assert step.error_code == "worker_lost_after_authorization"
            else:
                assert outcome["status"] == "persisted"
                assert attempt.status == "failed" and attempt.response_json == {
                    "error_code": "timeout", "requested_model": config["models"]["openai"],
                    "reported_model": None, "reasoning_tokens": None,
                    "provider_request_id": None, "provider_response_id": None,
                    "provider_request_id_source": None,
                }
        elif not may_write_body or history.fail_body:
            assert connection.write_failed is history.fail_body
            assert step.result_json is None and attempt.status == attempt.usage_certainty == operation.status == "unknown"
            assert attempt.settled_usd is None and operation.settled_usd is None
            assert budget.operations_exposure([operation]) == Decimal(operation.reserved_usd)
        else:
            assert outcome["status"] == "persisted" and connection.reads > 0
            assert step.status == attempt.status == "succeeded"
            assert attempt.usage_certainty == "reported" and operation.status == "settled"
            assert Decimal(attempt.settled_usd) == Decimal(operation.settled_usd) == budget.operations_exposure([operation]) == Decimal("0.0006")
