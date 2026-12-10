"""Bounded worker readiness and resource cleanup without provider access."""
import json
from types import SimpleNamespace
import threading

import pytest

from backend.tests.test_api import application, client
from round_robin.operations import runtime_readiness as runtime


TOKEN = "a" * 32
QUEUE = "core-fixture"
NODE = "fixture@localhost"


def receipt(**changes):
    return json.dumps({"token": TOKEN, "task_queue": QUEUE, "hostname": NODE, **changes})


@pytest.mark.parametrize("value", [None, b"bytes", "not-json", "[]", "{}", "x" * 1025,
                                  receipt(token="b" * 32), receipt(task_queue="image-only"),
                                  receipt(hostname="other@localhost")])
def test_malformed_foreign_receipts_do_not_prove_readiness(value):
    assert not runtime._matches_receipt(value)


def test_receipt_is_a_fixed_nonprivate_value():
    assert runtime._matches_receipt(runtime.RECEIPT_VALUE)
    assert not runtime._matches_receipt(b"ready")


def consumer_state(*, app="round_robin", active=True, hostname=NODE, connected=True):
    sock = SimpleNamespace(getpeername=lambda: ("127.0.0.1", 56379)) if connected else None
    channel = SimpleNamespace(client=SimpleNamespace(connection=SimpleNamespace(_sock=sock)))
    task_consumer = SimpleNamespace(channel=channel, consuming_from=lambda queue: active and queue == QUEUE)
    return SimpleNamespace(app=SimpleNamespace(main=app, conf=SimpleNamespace(broker_url="redis://127.0.0.1/14")),
                           hostname=hostname, consumer=SimpleNamespace(task_consumer=task_consumer))


@pytest.mark.parametrize("change,arguments", [
    ({"app": "round_robin_images"}, {}), ({"active": False}, {}),
    ({"connected": False}, {}), ({"hostname": "foreign@localhost"}, {}),
    ({}, {"token": "../bad"}), ({}, {"task_queue": "image-only"}),
])
def test_no_active_matching_core_consumer_means_no_receipt(monkeypatch, change, arguments):
    monkeypatch.setattr(runtime, "_redis_client", lambda *a, **k: pytest.fail("must not access broker"))
    runtime.acknowledge_worker_readiness(consumer_state(**change), **{
        "token": TOKEN, "task_queue": QUEUE, "destination": NODE, **arguments,
    })


def test_active_core_acknowledges_with_atomic_ttl_and_known_peer(monkeypatch):
    calls, closed = [], []
    client = SimpleNamespace(set=lambda *a, **k: calls.append((a, k)), close=lambda: closed.append(True))
    def redis_client(url, *, peer):
        assert peer == ("127.0.0.1", 56379)
        return client
    monkeypatch.setattr(runtime, "_redis_client", redis_client)
    runtime.acknowledge_worker_readiness(consumer_state(), token=TOKEN, task_queue=QUEUE, destination=NODE)
    assert len(calls) == 1 and calls[0][0][0] == runtime.RECEIPT_PREFIX + TOKEN
    assert calls[0][0][1] == runtime.RECEIPT_VALUE
    assert calls[0][1] == {"ex": runtime.RECEIPT_TTL_SECONDS} and closed == [True]


@pytest.mark.parametrize("failure", ["connect", "publish", "no_receipt", "wrong_receipt", None])
def test_probe_is_nonretrying_deadlined_and_never_creates_reply_queue(monkeypatch, failure):
    import kombu
    clock, publications, cleanup = [0.0], [], []
    def now():
        clock[0] += .01
        return clock[0]
    class Connection:
        def __init__(self, url, **kwargs):
            assert kwargs["transport_options"]["max_retries"] == 0
        def ensure_connection(self, **kwargs):
            assert kwargs == {"max_retries": 0}
            if failure == "connect":
                raise OSError("synthetic broker failure")
        def channel(self):
            return object()
        def release(self):
            cleanup.append("connection")
    class Producer:
        def __init__(self, *args, **kwargs):
            pass
        def publish(self, body, **kwargs):
            publications.append((body, kwargs))
            if failure == "publish":
                raise OSError("synthetic lost broker")
    def get(key):
        assert key == runtime.RECEIPT_PREFIX + TOKEN
        return None if failure == "no_receipt" else "malformed" if failure == "wrong_receipt" else runtime.RECEIPT_VALUE
    client = SimpleNamespace(ping=lambda: True, get=get, close=lambda: cleanup.append("client"))
    monkeypatch.setattr(runtime, "_redis_client", lambda *a, **k: client)
    monkeypatch.setattr(runtime, "time", SimpleNamespace(
        monotonic=now, time=runtime.time.time,
        sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
    ))
    monkeypatch.setattr(kombu, "Connection", Connection)
    monkeypatch.setattr(kombu, "Producer", Producer)
    assert runtime._probe("redis://127.0.0.1/14", QUEUE, NODE, TOKEN) is (failure is None)
    assert clock[0] < .4 and "client" in cleanup and "connection" in cleanup
    for body, options in publications:
        assert body["method"] == runtime.CONTROL_COMMAND and "reply_to" not in body
        assert body["destination"] == [NODE] and options["retry"] is False
    if failure is None:
        assert clock[0] < .15, "healthy first match must return immediately"


def test_concurrent_readiness_does_not_spawn_another_child(monkeypatch):
    lock = threading.Lock()
    monkeypatch.setattr(runtime, "_PROBE_LOCK", lock)
    monkeypatch.setattr(runtime.subprocess, "Popen", lambda *a, **k: pytest.fail("must not spawn"))
    with lock:
        assert runtime.runtime_readiness("redis://127.0.0.1/14", QUEUE, NODE) == runtime.UNAVAILABLE_REASON


@pytest.mark.parametrize("timeout", [False, True])
def test_owned_probe_has_private_input_fixed_exit_and_hard_reap(monkeypatch, timeout):
    calls, signals, waits = [], [], []
    class Process:
        pid, returncode, stdin = 1729, None, None
        def poll(self):
            return self.returncode
        def communicate(self, *, input, timeout):
            payload = json.loads(input)
            assert payload["broker_url"] == "redis://user:PRIVATE_SENTINEL@127.0.0.1/14"
            assert 0 < timeout <= runtime.PROBE_TIMEOUT_SECONDS
            if test_timeout:
                raise runtime.subprocess.TimeoutExpired("safe argv", timeout)
            self.returncode = 0
        def wait(self, *, timeout):
            waits.append(timeout)
            self.returncode = -9 if test_timeout else 0
            return self.returncode
    test_timeout = timeout
    def launch(command, **kwargs):
        assert all("PRIVATE_SENTINEL" not in item for item in command)
        assert kwargs["stdout"] == kwargs["stderr"] == runtime.subprocess.DEVNULL
        assert kwargs["start_new_session"] is True and kwargs["stdin"] == runtime.subprocess.PIPE
        assert "ROUND_ROBIN_BROKER_URL" not in kwargs["env"]
        calls.append(command)
        return Process()
    monkeypatch.setattr(runtime, "_PROBE_LOCK", threading.Lock())
    monkeypatch.setattr(runtime, "_unfinished_probe", None)
    monkeypatch.setattr(runtime.subprocess, "Popen", launch)
    monkeypatch.setattr(runtime.os, "killpg", lambda *args: signals.append(args))
    assert runtime.runtime_readiness("redis://user:PRIVATE_SENTINEL@127.0.0.1/14", QUEUE, NODE) == (
        runtime.UNAVAILABLE_REASON if timeout else None)
    assert len(calls) == 1 and waits == [runtime.PROBE_CLEANUP_SECONDS]
    assert bool(signals) is timeout and runtime._unfinished_probe is None


def test_sqlite_offline_readiness_does_not_probe(application, client, monkeypatch):
    monkeypatch.setattr(runtime, "runtime_readiness", lambda *a, **k: pytest.fail("SQLite must remain offline"))
    assert client.get("/ready").status_code == 200


def test_postgres_readiness_keeps_gate_priority_and_releases_connection(application, client, monkeypatch):
    from sqlalchemy import select, text
    from round_robin.database.models import PolicyBucket
    from round_robin.operations.recovery import schema_head
    with application.state.engine.begin() as connection:
        connection.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(64))"))
        connection.execute(text("INSERT INTO alembic_version VALUES (:head)"), {"head": schema_head()})
    monkeypatch.setattr(application.state.engine.dialect, "name", "postgresql")
    calls = []
    def probe(*args):
        assert application.state.engine.pool.checkedout() == 0
        calls.append(args)
        return runtime.UNAVAILABLE_REASON
    monkeypatch.setattr(runtime, "runtime_readiness", probe)
    with application.state.session_factory.begin() as session:
        session.add(PolicyBucket(id="runtime_gate", key="deployment", metadata_json={"dispatch_locked": True}))
    assert client.get("/ready").json()["reason"] == "restoration_or_dispatch_quarantine" and not calls
    with application.state.session_factory.begin() as session:
        session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment")).metadata_json = {}
    response = client.get("/ready")
    assert response.status_code == 503 and response.json()["reason"] == runtime.UNAVAILABLE_REASON
    assert len(calls) == 1
    # A storage fault recorded during the slower worker proof still takes
    # precedence, including when that proof would otherwise return healthy.
    from round_robin.operations import durability
    pending = [False]
    monkeypatch.setattr(durability, "marker_pending", lambda *a, **k: pending[0])
    def worker_proof_during_storage_failure(*args):
        pending[0] = True
        return None
    monkeypatch.setattr(runtime, "runtime_readiness", worker_proof_during_storage_failure)
    response = client.get("/ready")
    assert response.status_code == 503 and response.json()["reason"] == "durability_compromised"
