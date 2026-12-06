from contextlib import nullcontext
from io import BytesIO
import signal
import sys
from types import SimpleNamespace

import pytest

from backend.tests.audit_register import AuditBehaviorFailure
from round_robin.dispatcher import service
from scripts import dev
from scripts.serve_prototype import PreviewHandler


@pytest.mark.audit_case("worker-dispatch-1")
def test_worker_dispatch_1(monkeypatch):
    """A worker that exits during a broker outage should not take the UI and API down."""
    handlers, launches, terminated = {}, [], []

    class Process:
        returncode = None

        def poll(self):
            return self.returncode

    def launch(command, **kwargs):
        assert kwargs["env"]["ROUND_ROBIN_PAID_ACCESS"] == "0"
        process = Process()
        launches.append((command, process))
        return process

    iterations = 0
    clock = 0.0

    def step_supervisor(_seconds):
        nonlocal iterations, clock
        clock += _seconds
        iterations += 1
        workers = [process for command, process in launches if "celery" in command]
        if iterations == 1:
            assert len(launches) == 4 and len(workers) == 1
            workers[0].returncode = 1
        elif len(workers) >= 2 or iterations >= 20:
            handlers[signal.SIGTERM]()

    monkeypatch.setattr(sys, "argv", ["dev.py", "--skip-services"])
    monkeypatch.setattr(dev, "validate_local_targets", lambda _env: None)
    monkeypatch.setattr(dev, "available", lambda _port: True)
    monkeypatch.setattr(dev, "urlopen", lambda *_args, **_kwargs: nullcontext(SimpleNamespace(status=200)))
    monkeypatch.setattr(dev.subprocess, "run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(dev.subprocess, "Popen", launch)
    monkeypatch.setattr(dev.signal, "signal", handlers.__setitem__)
    monkeypatch.setattr(dev, "time", SimpleNamespace(sleep=step_supervisor, monotonic=lambda: clock))
    monkeypatch.setattr(dev, "terminate_owned", lambda processes: terminated.extend(processes))

    status = dev.main()
    workers = [process for command, process in launches if "celery" in command]
    if status == 1 and len(workers) == 1:
        original_siblings = [process for command, process in launches if "celery" not in command]
        assert original_siblings and all(process in terminated for process in original_siblings)
        raise AuditBehaviorFailure("worker-dispatch-1", "One worker exit shuts down all otherwise healthy local processes")
    assert status == 0 and len(workers) == 2
    assert len(launches) == 5


@pytest.mark.audit_case("visual-image-worker-9")
def test_visual_image_worker_9(monkeypatch):
    """Text dispatch should stay online when the disabled visual worker is misconfigured."""
    ticks = []

    class TwoTicks:
        waits = 0

        def is_set(self):
            return self.waits >= 2

        def wait(self, _interval):
            self.waits += 1

    monkeypatch.setenv("ROUND_ROBIN_VISUAL_ENABLED", "0")
    monkeypatch.setenv("ROUND_ROBIN_BROKER_URL", "redis://127.0.0.1:56379/1")
    monkeypatch.delenv("ROUND_ROBIN_IMAGE_BROKER_URL", raising=False)
    monkeypatch.delitem(sys.modules, "round_robin.worker.image_tasks", raising=False)
    monkeypatch.setattr(service, "threading", SimpleNamespace(Event=TwoTicks))
    monkeypatch.setattr(service, "signal", SimpleNamespace(SIGTERM=signal.SIGTERM, SIGINT=signal.SIGINT, signal=lambda *_: None))
    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: 0.0))
    monkeypatch.setattr(service, "reconcile_once", lambda: ticks.append("reconcile"))
    monkeypatch.setattr(service, "dispatch_once", lambda: ticks.append("dispatch"))

    try:
        service.main()
    except ValueError as error:
        assert ticks == ["reconcile", "dispatch"]
        if str(error) != "Image and ordinary workers require separate broker namespaces/visibility policies":
            raise
        raise AuditBehaviorFailure("visual-image-worker-9", "The disabled image worker stops the text dispatcher after its first tick") from error
    assert ticks == ["reconcile", "dispatch"] * 2


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="security-5")
def test_security_5(tmp_path):
    """A static workspace response must include browser-enforced framing protection."""
    page = b"<!doctype html><title>Static workspace fixture</title>"
    (tmp_path / "live.html").write_bytes(page)
    handler = PreviewHandler.__new__(PreviewHandler)
    handler.directory = str(tmp_path)
    handler.path = "/live"
    handler.command = "GET"
    handler.request_version = "HTTP/1.1"
    handler.requestline = "GET /live HTTP/1.1"
    handler.headers = {}
    handler.wfile = BytesIO()

    handler.do_GET()
    header_bytes, body = handler.wfile.getvalue().split(b"\r\n\r\n", 1)
    assert header_bytes.startswith(b"HTTP/1.1 200 ") and body == page
    headers = dict(line.split(b": ", 1) for line in header_bytes.lower().split(b"\r\n")[1:])
    if b"content-security-policy" not in headers and b"x-frame-options" not in headers:
        raise AuditBehaviorFailure("security-5", "The served static workspace has no framing protection")
    assert b"frame-ancestors 'none'" in headers.get(b"content-security-policy", b"")
    assert headers.get(b"x-frame-options") == b"deny"
