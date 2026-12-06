"""Opt-in native Redis restart under a real PostgreSQL/Celery product stack.

Use the existing explicit loopback integration database profile and set
ROUND_ROBIN_TEST_REDIS_SERVER to a vetted redis-server executable, or place
redis-server on PATH. This test starts and stops only its own native Redis.
The ordinary offline backend run skips before starting a service.
"""

import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import time

import pytest
import redis
from sqlalchemy import select

from backend.tests.integration.test_worker_processes import process_stack, seed, wait_for
from round_robin.database.models import Attempt, ReportVersion, Step
from round_robin.database.safety import require_disposable_postgres, require_disposable_redis
from round_robin.operations.processes import terminate_owned
from round_robin.operations.runtime_readiness import runtime_readiness


@pytest.fixture
def owned_runtime_broker(tmp_path, monkeypatch):
    database = os.environ.get("ROUND_ROBIN_TEST_DATABASE_URL")
    if os.environ.get("ROUND_ROBIN_TEST_ALLOW_LOOPBACK") != "1" or not database:
        pytest.skip("requires the explicit disposable loopback PostgreSQL integration profile")
    try:
        require_disposable_postgres(database)
    except ValueError:
        pytest.fail("refusing a non-disposable integration database")
    executable = os.environ.get("ROUND_ROBIN_TEST_REDIS_SERVER") or shutil.which("redis-server")
    if not executable or not Path(executable).is_file() or not os.access(executable, os.X_OK):
        pytest.skip("requires an installed native redis-server or ROUND_ROBIN_TEST_REDIS_SERVER")
    with socket.socket() as allocation:
        allocation.bind(("127.0.0.1", 0))
        port = allocation.getsockname()[1]
    broker = f"redis://127.0.0.1:{port}/14"
    require_disposable_redis(broker)
    monkeypatch.setenv("ROUND_ROBIN_TEST_BROKER_URL", broker)
    monkeypatch.setenv("ROUND_ROBIN_PAID_ACCESS", "0")
    monkeypatch.setenv("ROUND_ROBIN_EXECUTION_MODE", "simulated")
    client = redis.Redis.from_url(broker, socket_timeout=.2, socket_connect_timeout=.2)
    children = []
    current = None

    def start():
        nonlocal current
        log_path = tmp_path / f"owned-redis-{len(children)}.log"
        with log_path.open("wb") as log:
            current = subprocess.Popen([
                executable, "--bind", "127.0.0.1", "--protected-mode", "yes", "--port", str(port),
                "--dir", str(tmp_path), "--save", "", "--appendonly", "no", "--daemonize", "no",
            ], stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        children.append(current)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            assert current.poll() is None, log_path.read_text(errors="replace")
            try:
                if client.ping():
                    return
            except redis.RedisError:
                pass
            time.sleep(.05)
        pytest.fail("the test-owned native Redis did not become ready")

    def stop():
        assert current is not None and current.poll() is None
        os.killpg(current.pid, signal.SIGKILL)
        current.wait(timeout=5)

    try:
        start()
        yield {"broker": broker, "start": start, "stop": stop, "client": client}
    finally:
        client.close()
        terminate_owned(children, grace_seconds=2)
        assert all(child.returncode is not None for child in children)
        with socket.socket() as probe:
            probe.settimeout(.2)
            assert probe.connect_ex(("127.0.0.1", port)) != 0


@pytest.fixture
def runtime_stack(owned_runtime_broker, request):
    # Resolve process_stack only after the owned Redis URL is installed. Its
    # real worker/dispatcher and private PostgreSQL schema clean up first.
    return owned_runtime_broker, request.getfixturevalue("process_stack")


def test_running_worker_recovers_and_readiness_tracks_consumption(runtime_stack):
    owned, stack = runtime_stack
    from round_robin.orchestration.admission import lock_work_run
    from round_robin.orchestration.controller import advance_run

    factory = stack["factory"]

    def comparison(suffix):
        run_id = seed(factory, suffix=suffix)
        with factory.begin() as session:
            advance_run(session, lock_work_run(session, run_id))
        return run_id

    def ready():
        return runtime_readiness(owned["broker"], stack["queue"])

    worker = stack["worker"]()
    stack["dispatcher"]()
    first = comparison("before_owned_redis_restart")
    assert wait_for(factory, first, {"completed", "failed", "completed_with_limitations"}, stack["logs"]) == "completed"
    assert worker.poll() is None
    assert ready() is None

    owned["stop"]()
    try:
        assert ready() == "worker_or_broker_unavailable"
        # Refused connections exhaust the old consumer retry policy at ~12s.
        # This is bounded below the separate 600s active meeting allowance.
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            time.sleep(min(.1, max(0, deadline - time.monotonic())))
    finally:
        owned["start"]()

    assert worker.poll() is None, "the running worker exited during the owned broker outage"
    second = comparison("after_owned_redis_restart")
    assert wait_for(factory, second, {"completed", "failed", "completed_with_limitations"}, stack["logs"]) == "completed"
    assert worker.poll() is None
    assert ready() is None
    assert runtime_readiness(owned["broker"], stack["queue"] + "_absent") == "worker_or_broker_unavailable"
    with factory() as session:
        attempts = list(session.scalars(select(Attempt).where(Attempt.run_id == second)))
        assert len(attempts) == 6 and all(attempt.status == "succeeded" for attempt in attempts)
        steps = list(session.scalars(select(Step).where(Step.run_id == second)))
        assert steps and all(step.calls == 1 for step in steps)
        assert len(list(session.scalars(select(ReportVersion).where(ReportVersion.run_id == second)))) == 1

    # These proofs use SET+expiry, so requests leave neither receipt keys nor
    # dynamically declared pidbox reply queues behind.
    expiry_deadline = time.monotonic() + 3
    while list(owned["client"].scan_iter(match="round_robin:runtime-ready:*")) and time.monotonic() < expiry_deadline:
        time.sleep(.05)
    assert not list(owned["client"].scan_iter(match="round_robin:runtime-ready:*"))
    assert not [key for key in owned["client"].scan_iter() if b"reply" in key and b"pidbox" in key]
