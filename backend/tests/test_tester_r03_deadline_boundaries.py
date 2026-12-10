"""Independent late-success and per-stage deadline challenges; no network I/O."""

import json
import threading
from types import SimpleNamespace

import pytest

from round_robin.operations import runtime_readiness as runtime


@pytest.mark.parametrize(
    "late_stage", ["ping", "connect", "channel", "publish", "receipt"]
)
def test_expired_network_stage_cannot_prove_a_worker(monkeypatch, late_stage):
    import kombu

    clock = [17.0]
    events = []

    def stage(name, result=None):
        events.append(name)
        if name == late_stage:
            clock[0] += 0.301
        return result

    class Connection:
        def __init__(self, *_args, **_kwargs):
            events.append("connection")

        def ensure_connection(self, **kwargs):
            assert kwargs == {"max_retries": 0}
            stage("connect")

        def channel(self):
            return stage("channel", object())

        def release(self):
            events.append("release")

    class Producer:
        def __init__(self, *_args, **_kwargs):
            pass

        def publish(self, body, **kwargs):
            assert kwargs["retry"] is False
            assert body["arguments"]["token"] == "93" * 16
            stage("publish")

    client = SimpleNamespace(
        ping=lambda: stage("ping", True),
        get=lambda _key: stage("receipt", runtime.RECEIPT_VALUE),
        close=lambda: events.append("close"),
    )
    monkeypatch.setattr(runtime, "_redis_client", lambda *_a, **_k: client)
    monkeypatch.setattr(
        runtime,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock[0],
            time=lambda: 1234.5,
            sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
        ),
    )
    monkeypatch.setattr(kombu, "Connection", Connection)
    monkeypatch.setattr(kombu, "Producer", Producer)

    assert (
        runtime._probe("redis://127.0.0.29:6437/12", "deadline-queue", None, "93" * 16)
        is False
    )
    assert events.count("close") == 1
    if late_stage == "ping":
        assert "connection" not in events
    else:
        assert events.count("release") == 1
    if late_stage in {"ping", "connect", "channel"}:
        assert "publish" not in events
    if late_stage == "publish":
        assert "receipt" not in events


def test_late_child_success_is_unavailable_and_next_request_is_fresh(monkeypatch):
    clock = [30.0]
    launches = []
    payloads = []
    waits = []
    tokens = iter(["12" * 16, "34" * 16])

    class Process:
        stdin = None
        returncode = None

        def __init__(self, index):
            self.index = index
            self.pid = 900000 + index

        def communicate(self, *, input, timeout):
            payloads.append(json.loads(input))
            assert 0 <= timeout <= 0.70
            # First child reports success just outside the parent's allowance.
            if self.index == 0:
                clock[0] += 0.701
            self.returncode = 0

        def poll(self):
            return self.returncode

        def wait(self, *, timeout):
            waits.append(self.index)
            return self.returncode

    def launch(command, **kwargs):
        assert kwargs["start_new_session"] is True
        assert set(kwargs["env"]) <= {
            "LANG",
            "LC_ALL",
            "LC_CTYPE",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "PYTHONNOUSERSITE",
            "PYTHONUTF8",
        }
        assert "PRIVATE_R03_SENTINEL" not in str(command) + str(kwargs["env"])
        process = Process(len(launches))
        launches.append(process)
        return process

    monkeypatch.setenv("ROUND_ROBIN_BROKER_URL", "PRIVATE_R03_SENTINEL")
    monkeypatch.setenv("R03_UNRELATED_PROVIDER_SETTING", "PRIVATE_R03_SENTINEL")
    monkeypatch.setattr(runtime, "_PROBE_LOCK", threading.Lock())
    monkeypatch.setattr(runtime, "_unfinished_probe", None)
    monkeypatch.setattr(
        runtime,
        "time",
        SimpleNamespace(
            monotonic=lambda: clock[0], time=runtime.time.time, sleep=runtime.time.sleep
        ),
    )
    monkeypatch.setattr(runtime.secrets, "token_hex", lambda _n: next(tokens))
    monkeypatch.setattr(runtime.subprocess, "Popen", launch)

    args = (
        "redis://user:PRIVATE_R03_SENTINEL@127.0.0.29:6437/12",
        "q" * 255,
        "n" * 255,
    )
    assert runtime.runtime_readiness(*args) == runtime.UNAVAILABLE_REASON
    assert runtime._unfinished_probe is None
    assert runtime.runtime_readiness(*args) is None
    assert runtime._unfinished_probe is None
    assert len(launches) == 2 and waits == [0, 1]
    assert payloads[0]["token"] != payloads[1]["token"]
    assert all(payload["broker_url"] == args[0] for payload in payloads)
