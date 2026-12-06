"""Launch the local durable product with explicitly simulated execution."""

import argparse
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
from urllib.request import urlopen
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend/src"))
from round_robin.operations.processes import terminate_owned

STARTUP_TIMEOUT_SECONDS = 15.0
WORKER_RESTART_DELAYS = (1.0, 2.0, 4.0, 8.0, 16.0, 30.0)
WORKER_STABLE_SECONDS = 60.0


def validate_local_targets(environment):
    """Never migrate or start a development worker against inherited remote data."""
    from round_robin.database.safety import require_disposable_postgres, require_disposable_redis
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import ArgumentError
    try:
        database = require_disposable_postgres(environment.get("ROUND_ROBIN_DATABASE_URL", "postgresql+psycopg://round_robin:round_robin_local@127.0.0.1:55432/round_robin"), suffix="", environment=environment)
        broker = make_url(environment.get("ROUND_ROBIN_BROKER_URL", "redis://127.0.0.1:56379/0"))
        if not database.database or not (broker.database or "").isdigit():
            raise ValueError
        require_disposable_redis(broker, database=int(broker.database))
    except (ArgumentError, ValueError, TypeError):
        raise SystemExit("Local development requires explicit loopback PostgreSQL and Redis without routing overrides; no services or migrations were started") from None


def available(port):
    with socket.socket() as probe:
        # Match Uvicorn's listener behavior after a graceful stop: recently
        # closed connections in TIME_WAIT must not look like a live server.
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-services", action="store_true", help="Use existing configured PostgreSQL/Redis rather than starting Compose services")
    parser.add_argument("--check", action="store_true", help="Check local services and migrations without launching processes")
    args = parser.parse_args()
    worker_name = f"rr-text-dev-{uuid4().hex}@localhost"
    app_env = {**os.environ, "PYTHONPATH": str(ROOT / "backend/src"), "ROUND_ROBIN_ENV": "development", "ROUND_ROBIN_EXECUTION_MODE": "simulated", "ROUND_ROBIN_PAID_ACCESS": "0", "ROUND_ROBIN_BROKER_URL": os.environ.get("ROUND_ROBIN_BROKER_URL", "redis://127.0.0.1:56379/0"), "ROUND_ROBIN_WORKER_READY_DESTINATION": worker_name, "NEXT_TELEMETRY_DISABLED": "1"}
    validate_local_targets(app_env)
    if not args.check:
        for port in (8000, 3000):
            if not available(port):
                raise SystemExit(f"Local port {port} is already in use. Stop its existing app or run the web/API commands separately.")
    if not args.skip_services:
        subprocess.run(["docker", "compose", "up", "-d", "--wait", "postgres", "redis"], cwd=ROOT, check=True, env=app_env)
    subprocess.run(["uv", "run", "alembic", "upgrade", "head"], cwd=ROOT, check=True, env=app_env)
    subprocess.run(["uv", "run", "python", "-m", "round_robin.ops", "config-check"], cwd=ROOT, check=True, env=app_env)
    if args.check:
        return 0
    processes = []
    stopped = False

    def stop(*_):
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    commands = [
        ["uv", "run", "uvicorn", "round_robin.app:app", "--host", "127.0.0.1", "--port", "8000"],
        ["uv", "run", "celery", "-A", "round_robin.worker.app:celery_app", "worker", "--pool=prefork", "--concurrency=3", "--loglevel=WARNING", "--hostname", worker_name],
        ["uv", "run", "python", "-m", "round_robin.dispatcher.service"],
        ["pnpm", "--filter", "@round-robin/web", "dev"],
    ]
    try:
        for command in commands:
            processes.append(subprocess.Popen(command, cwd=ROOT, env=app_env, start_new_session=True))
        ready = False
        startup_deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
        for _ in range(60):
            if stopped or any(process.poll() is not None for process in processes):
                break
            remaining = startup_deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                with urlopen("http://127.0.0.1:8000/ready", timeout=min(1.0, remaining)) as response:
                    ready = response.status == 200
                if ready:
                    ready = not stopped and time.monotonic() < startup_deadline and not any(process.poll() is not None for process in processes)
                    break
            except OSError:
                pass
            remaining = startup_deadline - time.monotonic()
            if stopped or remaining <= 0:
                break
            time.sleep(min(.25, remaining))
        if not stopped and not ready:
            print("The local workspace did not become ready before its startup deadline; stopping its processes.", file=sys.stderr)
            return next((process.returncode for process in processes if process.returncode), 1)
        if ready:
            print("\nRound Robin local workspace: http://127.0.0.1:3000/live\nFictional sample: http://127.0.0.1:3000\nExecution is simulated. Stop with Ctrl+C.\n", flush=True)
        worker_started_at = time.monotonic()
        worker_failures = 0
        worker_restart_at = None
        while not stopped:
            exited = [process for index, process in enumerate(processes) if index != 1 and process.poll() is not None]
            if exited:
                print("A local process exited; stopping its sibling processes. Saved comparisons remain in PostgreSQL.", file=sys.stderr)
                return next((process.returncode for process in exited if process.returncode), 1)
            worker = processes[1]
            if worker is not None and time.monotonic() - worker_started_at >= WORKER_STABLE_SECONDS:
                worker_failures = 0
            if worker is not None and worker.poll() is not None:
                # An exited launcher can leave prefork children in its group.
                # Finish that group's bounded shutdown before replacing it.
                terminate_owned([worker])
                processes[1] = None
                if stopped:
                    break
                worker_failures = min(worker_failures + 1, len(WORKER_RESTART_DELAYS))
                delay = WORKER_RESTART_DELAYS[worker_failures - 1]
                worker_restart_at = time.monotonic() + delay
                print(f"The local text worker exited; restarting it in {delay:g} seconds. Other workspace processes remain running.", file=sys.stderr)
            elif worker is None and time.monotonic() >= worker_restart_at:
                if stopped:
                    break
                try:
                    processes[1] = subprocess.Popen(commands[1], cwd=ROOT, env=app_env, start_new_session=True)
                except OSError:
                    print("The local text worker could not restart; stopping the workspace. Saved comparisons remain in PostgreSQL.", file=sys.stderr)
                    return 1
                worker_started_at = time.monotonic()
                worker_restart_at = None
            time.sleep(.3)
        return 0
    finally:
        terminate_owned([process for process in processes if process is not None])


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except subprocess.CalledProcessError:
        raise SystemExit("Local setup failed. Start Docker (for example colima start), then retry; existing data was not reset.")
