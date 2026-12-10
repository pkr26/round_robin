"""Bounded, unpaid proof that a core worker is consuming its configured queue.

The short probe process contains synchronous DNS, broker setup and cleanup. A
single flight per API process prevents overlapping readiness requests from
creating additional children. No result is cached. A fresh control request is
acknowledged with atomic SET+expiry, without creating a pidbox reply queue.
"""
from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit


CONTROL_COMMAND = "round_robin_runtime_ready"
RECEIPT_PREFIX = "round_robin:runtime-ready:"
RECEIPT_VALUE = "ready"
RECEIPT_TTL_SECONDS = 2
PROBE_TIMEOUT_SECONDS = 0.70
PROBE_NETWORK_SECONDS = 0.30
PROBE_CLEANUP_SECONDS = 0.10
SOCKET_TIMEOUT_SECONDS = 0.05
UNAVAILABLE_REASON = "worker_or_broker_unavailable"
_TOKEN = re.compile(r"[0-9a-f]{32}\Z")
_PROBE_LOCK = threading.Lock()
_unfinished_probe: subprocess.Popen | None = None


def _valid_request(token, task_queue, destination):
    return (isinstance(token, str) and _TOKEN.fullmatch(token) is not None
            and isinstance(task_queue, str) and 0 < len(task_queue) <= 255
            and (destination is None or isinstance(destination, str) and 0 < len(destination) <= 255))


def _valid_broker_url(broker_url):
    try:
        return (isinstance(broker_url, str) and len(broker_url) <= 4096
                and urlsplit(broker_url).scheme in {"redis", "rediss"})
    except ValueError:
        return False


def _stop_probe(process):
    """Kill only a still-owned group, and retain an unreaped child for retry."""
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=PROBE_CLEANUP_SECONDS)
    except subprocess.TimeoutExpired:
        return False
    if process.stdin is not None:
        try:
            process.stdin.close()
        except OSError:
            pass
    return True


def runtime_readiness(broker_url: str, task_queue: str, destination: str | None = None) -> str | None:
    """Return a fixed failure reason, or None after a fresh worker receipt."""
    global _unfinished_probe
    token = secrets.token_hex(16)
    if not _valid_request(token, task_queue, destination) or not _valid_broker_url(broker_url):
        return UNAVAILABLE_REASON
    if not _PROBE_LOCK.acquire(blocking=False):
        return UNAVAILABLE_REASON
    try:
        # A killed child that the OS has not reaped yet must never permit a
        # second child. Later readiness requests retry only its bounded reap.
        if _unfinished_probe is not None:
            if not _stop_probe(_unfinished_probe):
                return UNAVAILABLE_REASON
            _unfinished_probe = None
        deadline = time.monotonic() + PROBE_TIMEOUT_SECONDS
        payload = json.dumps({"broker_url": broker_url, "task_queue": task_queue,
                              "destination": destination, "token": token}).encode("utf-8")
        # Broker credentials travel over the private input pipe. Isolated
        # Python and this whitelist exclude inherited provider configuration.
        environment = {key: os.environ[key] for key in
                       ("LANG", "LC_ALL", "LC_CTYPE", "SSL_CERT_FILE", "SSL_CERT_DIR")
                       if key in os.environ}
        environment.update(PYTHONNOUSERSITE="1", PYTHONUTF8="1")
        process = None
        ready = False
        try:
            process = subprocess.Popen(
                [sys.executable, "-I", str(Path(__file__).resolve()), "--probe"],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env=environment, start_new_session=True,
            )
            _unfinished_probe = process
            process.communicate(input=payload, timeout=max(0, deadline - time.monotonic()))
            ready = process.returncode == 0 and time.monotonic() <= deadline
        except (OSError, subprocess.TimeoutExpired):
            pass
        finally:
            if process is not None and _stop_probe(process):
                _unfinished_probe = None
        return None if ready else UNAVAILABLE_REASON
    finally:
        _PROBE_LOCK.release()


def _redis_client(broker_url, *, peer=None):
    from redis import Redis
    from redis.backoff import NoBackoff
    from redis.connection import ConnectionPool, parse_url
    from redis.retry import Retry

    options = parse_url(broker_url)
    if peer is not None:
        from redis.connection import Connection as RedisConnection, SSLConnection

        class PeerConnection(RedisConnection):
            def _connect(self):
                # Reuse the authenticated consumer's known endpoint. Keep
                # self.host unchanged for TLS SNI/certificate verification.
                address = ipaddress.ip_address(peer[0])
                sock = socket.socket(socket.AF_INET6 if address.version == 6 else socket.AF_INET,
                                     socket.SOCK_STREAM)
                try:
                    sock.settimeout(SOCKET_TIMEOUT_SECONDS)
                    sock.connect(peer)
                    return sock
                except BaseException:
                    sock.close()
                    raise

        class PeerSSLConnection(SSLConnection, PeerConnection):
            pass

        options["connection_class"] = (PeerSSLConnection if urlsplit(broker_url).scheme == "rediss"
                                       else PeerConnection)
        if options.get("ssl_validate_ocsp") or options.get("ssl_validate_ocsp_stapled"):
            # Optional remote OCSP requests cannot run on the consumer loop.
            raise ValueError("Readiness requires bounded certificate verification")
    # URL query options must not replace finite I/O or retry settings.
    options.update(
        socket_connect_timeout=SOCKET_TIMEOUT_SECONDS, socket_timeout=SOCKET_TIMEOUT_SECONDS,
        retry=Retry(NoBackoff(), 0), retry_on_timeout=False, retry_on_error=[],
        health_check_interval=0, decode_responses=True, protocol=2,
        driver_info=None,
    )
    # Pool protocol/parser/maintenance state must be initialized together.
    # Mutating an already initialized RESP3 pool to RESP2 leaves incompatible
    # maintenance handlers in redis-py 8 and fails before the first command.
    return Redis.from_pool(ConnectionPool(**options))


def acknowledge_worker_readiness(state, *, token=None, task_queue=None, destination=None):
    """Acknowledge only an active core consumer; never authorize paid work."""
    if not _valid_request(token, task_queue, destination):
        return
    if state.app.main != "round_robin" or destination is not None and state.hostname != destination:
        return
    consumer = state.consumer.task_consumer
    if consumer is None or not consumer.consuming_from(task_queue):
        return
    client = None
    try:
        # Do not resolve the broker hostname from the worker's event loop.
        # A missing live task socket cannot prove an active consumer.
        transport_client = consumer.channel.__dict__.get("client")
        connection = getattr(transport_client, "connection", None)
        transport_socket = getattr(connection, "_sock", None)
        if transport_socket is None:
            return
        client = _redis_client(state.app.conf.broker_url, peer=transport_socket.getpeername())
        client.set(RECEIPT_PREFIX + token, RECEIPT_VALUE, ex=RECEIPT_TTL_SECONDS)
    except Exception:
        # Broker loss is an unavailable proof, not a task/worker failure.
        pass
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def _matches_receipt(value):
    return isinstance(value, str) and value == RECEIPT_VALUE


def _probe(broker_url, task_queue, destination, token):
    from kombu import Connection, Exchange, Producer

    deadline = time.monotonic() + PROBE_NETWORK_SECONDS
    client = connection = None
    try:
        client = _redis_client(broker_url)
        if not client.ping() or time.monotonic() >= deadline:
            return False
        connection = Connection(broker_url, connect_timeout=SOCKET_TIMEOUT_SECONDS,
                                transport_options={"socket_connect_timeout": SOCKET_TIMEOUT_SECONDS,
                                                   "socket_timeout": SOCKET_TIMEOUT_SECONDS,
                                                   "max_retries": 0, "retry_on_timeout": False})
        connection.ensure_connection(max_retries=0)
        channel = connection.channel()
        exchange = Exchange("celery.pidbox", type="fanout", durable=False, delivery_mode="transient")
        producer = Producer(channel, serializer="json", auto_declare=False)
        if time.monotonic() >= deadline:
            return False
        producer.publish({
            "method": CONTROL_COMMAND,
            "arguments": {"token": token, "task_queue": task_queue, "destination": destination},
            "destination": [destination] if destination is not None else None,
            "pattern": None, "matcher": None,
        }, exchange=exchange, declare=[exchange], retry=False,
            headers={"clock": 0, "expires": time.time() + max(0, deadline - time.monotonic())})
        while time.monotonic() < deadline:
            receipt = client.get(RECEIPT_PREFIX + token)
            if time.monotonic() <= deadline and _matches_receipt(receipt):
                return True
            time.sleep(min(0.01, max(0, deadline - time.monotonic())))
        return False
    except Exception:
        return False
    finally:
        # The owning API process also bounds setup, DNS and these cleanups.
        if client is not None:
            client.close()
        if connection is not None:
            connection.release()


def _main():
    try:
        value = json.loads(sys.stdin.buffer.read(8193))
        broker_url = value["broker_url"]
        task_queue, destination, token = value["task_queue"], value["destination"], value["token"]
        if not _valid_request(token, task_queue, destination) or not _valid_broker_url(broker_url):
            return 2
        return 0 if _probe(broker_url, task_queue, destination, token) else 1
    except Exception:
        return 2


if __name__ == "__main__":
    raise SystemExit(_main() if sys.argv[1:] == ["--probe"] else 2)
