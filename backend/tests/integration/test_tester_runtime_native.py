"""Adapted original running-worker probe, plus a non-Redis peer fault.

No product database or provider is contacted. Opt in with loopback and a vetted
native Redis binary. All child sessions, sockets and threads are owned here.
"""

import hashlib, json, os, signal, socket, subprocess, sys, threading, time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
import pytest
import redis
from celery import Celery
from round_robin.operations import runtime_readiness as runtime
from round_robin.operations.processes import terminate_owned


def wait_for(check, seconds=30):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.08)
    raise AssertionError("owned native condition did not settle")


def group_absent(pid):
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        rows = subprocess.check_output(["/bin/ps", "-axo", "pgid="], text=True).split()
        return str(pid) not in rows
    return False


@pytest.fixture
def custody(tmp_path, monkeypatch, request):
    if os.environ.get("ROUND_ROBIN_TEST_ALLOW_LOOPBACK") != "1":
        pytest.skip("explicit owned loopback profile required")
    out = Path(os.environ.get("TESTER_OUTPUT", str(tmp_path))) / request.node.name
    out.mkdir()
    children = []
    ports = []
    result = {}

    def launch(command, env=None, log_name=None, **kwargs):
        if log_name:
            with (out / log_name).open("wb") as log:
                child = subprocess.Popen(
                    command,
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    **kwargs,
                )
        else:
            child = subprocess.Popen(command, env=env, **kwargs)
        children.append(child)
        result.setdefault("launches", []).append(
            {
                "pid": child.pid,
                "pgid": child.pid,
                "command": list(command),
                "start_new_session": True,
            }
        )
        return child

    monkeypatch.setattr(
        runtime,
        "subprocess",
        SimpleNamespace(
            Popen=launch,
            PIPE=subprocess.PIPE,
            DEVNULL=subprocess.DEVNULL,
            TimeoutExpired=subprocess.TimeoutExpired,
        ),
    )
    try:
        yield {
            "launch": launch,
            "children": children,
            "ports": ports,
            "result": result,
            "out": out,
            "work": tmp_path,
        }
    finally:
        terminate_owned(children, grace_seconds=2)
        result["children"] = [
            {
                "pid": p.pid,
                "returncode": p.poll(),
                "reaped": p.returncode is not None,
                "group_absent": group_absent(p.pid),
            }
            for p in children
        ]
        result["ports"] = {str(port): port_closed(port) for port in ports}
        (out / "result.json").write_text(json.dumps(result, indent=2) + "\n")
        assert all(row["reaped"] and row["group_absent"] for row in result["children"])
        assert all(result["ports"].values())


def port_closed(port):
    with socket.socket() as sock:
        sock.settimeout(0.2)
        return sock.connect_ex(("127.0.0.1", port)) != 0


def test_adapted_original_same_worker_survives_two_broker_windows(custody):
    c = custody
    binary = Path(
        os.environ.get(
            "TESTER_REDIS",
            os.environ.get("ROUND_ROBIN_TEST_REDIS_SERVER", "/not-installed"),
        )
    )
    if not binary.is_file():
        pytest.skip("vetted native redis-server required")
    with socket.socket() as allocation:
        allocation.bind(("127.0.0.1", 0))
        port = allocation.getsockname()[1]
    c["ports"].append(port)
    broker = f"redis://127.0.0.1:{port}/14"
    nonce = uuid4().hex
    queue = "tester20_" + nonce
    hostname = "tester20-" + nonce + "@localhost"
    client = redis.Redis.from_url(
        broker, socket_timeout=0.2, socket_connect_timeout=0.2
    )
    producer = Celery("tester-synthetic-publisher", broker=broker)
    producer.conf.update(
        task_publish_retry=False,
        broker_connection_timeout=0.2,
        broker_transport_options={"socket_connect_timeout": 0.2, "socket_timeout": 0.2},
    )
    markers = c["work"] / "witnesses"
    markers.mkdir()
    env = {
        **os.environ,
        "ROUND_ROBIN_BROKER_URL": broker,
        "ROUND_ROBIN_TASK_QUEUE": queue,
        "ROUND_ROBIN_DATABASE_URL": "sqlite:///" + str(c["work"] / "unused.sqlite"),
        "TESTER_WITNESSES": str(markers),
        "ROUND_ROBIN_PAID_ACCESS": "0",
        "ROUND_ROBIN_EXECUTION_MODE": "simulated",
    }
    generations = []

    def start_broker():
        command = [
            str(binary),
            "--bind",
            "127.0.0.1",
            "--protected-mode",
            "yes",
            "--port",
            str(port),
            "--dir",
            str(c["work"]),
            "--save",
            "",
            "--appendonly",
            "no",
            "--daemonize",
            "no",
        ]
        child = c["launch"](command, env, "redis-" + str(len(generations)) + ".log")
        generations.append(child)

        def ready():
            assert child.poll() is None
            try:
                return client.ping()
            except redis.RedisError:
                return False

        wait_for(ready, 10)
        listeners = subprocess.check_output(
            [
                "/usr/sbin/lsof",
                "-nP",
                "-a",
                "-p",
                str(child.pid),
                f"-iTCP:{port}",
                "-sTCP:LISTEN",
                "-Fn",
            ],
            text=True,
        )
        assert f"n127.0.0.1:{port}" in listeners.splitlines()
        return child

    def deliver(value, worker):
        producer.send_task(
            "tester.fix20.witness", args=[value], queue=queue, retry=False
        )
        wait_for(lambda: (markers / (value + ".json")).exists())
        record = json.loads((markers / (value + ".json")).read_text())
        assert record["parent_pid"] == worker.pid
        c["result"].setdefault("deliveries", []).append(record)

    try:
        redis_process = start_broker()
        command = [
            sys.executable,
            "-m",
            "celery",
            "-A",
            "backend.tests.integration.tester_worker_probe_app:celery_app",
            "worker",
            "--pool=prefork",
            "--concurrency=3",
            "--loglevel=WARNING",
            "--hostname",
            hostname,
        ]
        worker = c["launch"](command, env, "worker.log")

        def consuming():
            assert worker.poll() is None
            return [
                r
                for r in client.client_list()
                if r.get("cmd") == "brpop" and r.get("db") == "14"
            ]

        wait_for(consuming)
        deliver("initial", worker)
        wait_for(lambda: runtime.runtime_readiness(broker, queue, hostname) is None)
        for index, duration in enumerate((24.0, 0.2)):
            os.killpg(redis_process.pid, signal.SIGKILL)
            redis_process.wait(timeout=3)
            start = time.monotonic()
            assert (
                runtime.runtime_readiness(broker, queue, hostname)
                == runtime.UNAVAILABLE_REASON
            )
            while time.monotonic() - start < duration:
                assert worker.poll() is None, (
                    "original failure: running consumer exited during outage"
                )
                time.sleep(min(0.1, max(0, duration - (time.monotonic() - start))))
            redis_process = start_broker()
            elapsed = time.monotonic() - start
            assert worker.poll() is None
            wait_for(consuming)
            deliver("recovery_" + str(index), worker)
            wait_for(lambda: runtime.runtime_readiness(broker, queue, hostname) is None)
            c["result"].setdefault("outages", []).append(
                {
                    "seconds": elapsed,
                    "worker_pid": worker.pid,
                    "same_worker_alive": worker.poll() is None,
                }
            )
        assert (
            runtime.runtime_readiness(broker, queue + "_other", hostname)
            == runtime.UNAVAILABLE_REASON
        )
        assert (
            runtime.runtime_readiness(broker, queue, hostname + "_other")
            == runtime.UNAVAILABLE_REASON
        )
        wait_for(
            lambda: not list(client.scan_iter(match="round_robin:runtime-ready:*")), 4
        )
        assert not [k for k in client.scan_iter() if b"reply" in k and b"pidbox" in k]
        assert not (c["work"] / "unused.sqlite").exists()
        c["result"].update(
            redis_binary=str(binary),
            redis_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
            queue=queue,
            hostname=hostname,
            worker_pid=worker.pid,
            all_assertions_passed=True,
        )
    finally:
        producer.close()
        client.close()


def test_blackhole_broker_is_bounded_reaped_and_next_request_runs(custody):
    c = custody
    stop = threading.Event()
    accepted = []
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(0.05)
    port = listener.getsockname()[1]
    c["ports"].append(port)

    def blackhole():
        while not stop.is_set():
            try:
                connection, _ = listener.accept()
                accepted.append(connection)
            except socket.timeout:
                pass
            except OSError:
                break

    thread = threading.Thread(target=blackhole, name="tester-blackhole")
    thread.start()
    try:
        durations = []
        for _ in range(2):
            before = len(c["children"])
            start = time.monotonic()
            assert (
                runtime.runtime_readiness(f"redis://127.0.0.1:{port}/14", "q", "n")
                == runtime.UNAVAILABLE_REASON
            )
            durations.append(time.monotonic() - start)
            assert (
                len(c["children"]) == before + 1
                and c["children"][-1].poll() is not None
            )
            assert (
                group_absent(c["children"][-1].pid)
                and runtime._unfinished_probe is None
            )
        assert all(t < 1.0 for t in durations) and accepted
        c["result"].update(
            durations=durations,
            accepted_connections=len(accepted),
            all_assertions_passed=True,
        )
    finally:
        stop.set()
        listener.close()
        for connection in accepted:
            connection.close()
        thread.join(timeout=2)
        c["result"]["thread_closed"] = not thread.is_alive()
        assert not thread.is_alive()
