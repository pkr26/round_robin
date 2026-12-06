"""Independent readiness ownership, replay, and validation invariants."""

from types import SimpleNamespace
import subprocess
import pytest
from round_robin.operations import runtime_readiness as runtime


def test_deferred_reap_never_opens_a_second_probe(monkeypatch):
    events = []

    class Unreaped:
        pid = 987654321
        stdin = None

        def poll(self):
            return 0

        def wait(self, timeout):
            events.append(("wait", timeout))
            raise subprocess.TimeoutExpired("already exited but not reapable", timeout)

    old = Unreaped()
    monkeypatch.setattr(runtime, "_unfinished_probe", old)
    monkeypatch.setattr(
        runtime.subprocess,
        "Popen",
        lambda *a, **k: pytest.fail("second child while deferred reap remains"),
    )
    assert (
        runtime.runtime_readiness("redis://127.0.0.1:1/14", "q", "node")
        == runtime.UNAVAILABLE_REASON
    )
    assert runtime._unfinished_probe is old and len(events) == 1
    assert runtime._PROBE_LOCK.acquire(blocking=False)
    runtime._PROBE_LOCK.release()


@pytest.mark.parametrize("field", ["task_queue", "destination"])
def test_overlong_scope_is_rejected_before_process_creation(monkeypatch, field):
    monkeypatch.setattr(
        runtime.subprocess,
        "Popen",
        lambda *a, **k: pytest.fail("invalid scope must not spawn"),
    )
    args = {"task_queue": "q", "destination": "n"}
    args[field] = "界" * 256
    assert (
        runtime.runtime_readiness("redis://127.0.0.1:1/14", **args)
        == runtime.UNAVAILABLE_REASON
    )


def test_stale_token_receipt_cannot_satisfy_the_next_request(monkeypatch):
    import kombu

    previous = "e" * 32
    current = "f" * 32
    stored = {runtime.RECEIPT_PREFIX + previous: runtime.RECEIPT_VALUE}
    now = [0.0]
    reads = []
    releases = []

    class Connection:
        def __init__(self, *a, **k):
            pass

        def ensure_connection(self, **k):
            pass

        def channel(self):
            return object()

        def release(self):
            releases.append("connection")

    class Producer:
        def __init__(self, *a, **k):
            pass

        def publish(self, *a, **k):
            pass

    def get(key):
        reads.append(key)
        return stored.get(key)

    client = SimpleNamespace(
        ping=lambda: True, get=get, close=lambda: releases.append("client")
    )
    monkeypatch.setattr(runtime, "_redis_client", lambda *a, **k: client)
    monkeypatch.setattr(
        runtime,
        "time",
        SimpleNamespace(
            monotonic=lambda: now[0],
            time=lambda: 100.0,
            sleep=lambda s: now.__setitem__(0, now[0] + max(0.01, s)),
        ),
    )
    monkeypatch.setattr(kombu, "Connection", Connection)
    monkeypatch.setattr(kombu, "Producer", Producer)
    assert runtime._probe("redis://127.0.0.1:1/14", "q", None, current) is False
    assert reads and set(reads) == {runtime.RECEIPT_PREFIX + current}
    assert sorted(releases) == ["client", "connection"]
    now[0] = 0.0
    stored[runtime.RECEIPT_PREFIX + current] = runtime.RECEIPT_VALUE
    assert runtime._probe("redis://127.0.0.1:1/14", "q", None, current) is True
