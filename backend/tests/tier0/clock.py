"""Scoped reproduction of the audit's virtual meeting clock."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from functools import wraps
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from round_robin.database import models
from round_robin.orchestration import configuration


START = datetime(2026, 11, 29, 17, tzinfo=timezone.utc)
REAL_UTCNOW = models.utcnow


class SimClock:
    offset = 0.0

    def __init__(self):
        self._worker = threading.local()

    def now(self):
        return START + timedelta(seconds=self.offset)

    def to_offset(self, value):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return (value - START).total_seconds()

    def advance(self, seconds):
        """Wait for a mock response, or advance an unscheduled fixture clock."""
        scheduler = getattr(self._worker, "scheduler", None)
        if scheduler is None:
            self.offset += seconds
        else:
            scheduler.wait_for_response(self._worker.task, seconds)


@dataclass
class _Worker:
    step_id: str
    state: str = "running"
    due: float | None = None
    error: BaseException | None = None
    thread: threading.Thread | None = None


class TransportScheduler:
    """Run real workers cooperatively between committed I/O boundaries.

    Only one worker executes Python/SQL at a time. A worker yields after its
    HTTP mock has prepared a response and before the adapter receives it. This
    lets every ready worker commit its real authorization at the dispatch time,
    retaining all outstanding holds, without racing SQLite transactions. The
    event loop resumes one due receipt through persistence before moving time.
    """

    def __init__(self, clock):
        self.clock = clock
        self.workers = {}
        self.condition = threading.Condition()
        self.stopping = False

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        with self.condition:
            self.stopping = True
            self.condition.notify_all()
        for worker in self.workers.values():
            worker.thread.join(timeout=5)
            if worker.thread.is_alive():
                raise RuntimeError("Synthetic worker did not exit its transport wait")

    def _checkpoint(self, worker):
        if not self.condition.wait_for(lambda: worker.state != "running", timeout=10):
            raise RuntimeError(f"Synthetic worker stalled before transport boundary: {worker.step_id}")
        if worker.error is not None:
            raise worker.error

    def start(self, step_id, execute):
        previous = self.workers.get(step_id)
        if previous is not None:
            if previous.state != "done":
                raise RuntimeError("Synthetic step already has an outstanding worker")
            previous.thread.join(timeout=5)
        worker = _Worker(step_id)
        self.workers[step_id] = worker

        def run():
            self.clock._worker.scheduler, self.clock._worker.task = self, worker
            try:
                execute()
            except BaseException as exc:
                worker.error = exc
            finally:
                del self.clock._worker.scheduler, self.clock._worker.task
                with self.condition:
                    worker.state = "done"
                    self.condition.notify_all()

        worker.thread = threading.Thread(target=run, name=f"tier0-{step_id}", daemon=True)
        with self.condition:
            worker.thread.start()
            self._checkpoint(worker)

    def wait_for_response(self, worker, seconds):
        if seconds < 0:
            raise ValueError("Synthetic transport duration must be nonnegative")
        with self.condition:
            worker.due = self.clock.offset + seconds
            worker.state = "waiting"
            self.condition.notify_all()
            self.condition.wait_for(lambda: worker.state == "running" or self.stopping)
            if self.stopping:
                raise SystemExit("Synthetic transport scheduler stopped")

    @property
    def next_due(self):
        return min((worker.due for worker in self.workers.values() if worker.state == "waiting"), default=None)

    @property
    def active_steps(self):
        return {step_id for step_id, worker in self.workers.items() if worker.state != "done"}

    def resume_next(self):
        with self.condition:
            worker = min((worker for worker in self.workers.values() if worker.state == "waiting"),
                         key=lambda worker: worker.due)
            self.clock.offset = max(self.clock.offset, worker.due)
            worker.state = "running"
            self.condition.notify_all()
            self._checkpoint(worker)


CLOCK = SimClock()


def _runtime_modules():
    return [module for name, module in list(sys.modules.items()) if name.startswith("round_robin.") and module]


@contextmanager
def simulated_runtime():
    """Advance virtual time and allow the isolated synthetic funded policy."""
    from round_robin.providers import http
    from round_robin.worker import tasks

    verify = configuration.verify_frozen_configuration
    active = True

    @wraps(REAL_UTCNOW)
    def virtual_now():
        return CLOCK.now() if active else REAL_UTCNOW()

    def verify_configuration(run, **kwargs):
        if active and run.configuration.get("operator_configuration_hash") == "0" * 64:
            return
        return verify(run, **kwargs)

    clock = SimpleNamespace(monotonic=lambda: CLOCK.offset if active else time.monotonic(),
                            sleep=lambda seconds: CLOCK.advance(seconds) if active else time.sleep(seconds))

    try:
        with ExitStack() as stack:
            # The benchmark's live-shaped runs use only MockTransport. Opt this
            # scoped synthetic runtime into the real new-work mode gate.
            stack.enter_context(patch.object(configuration, "settings",
                replace(configuration.settings, execution_mode="live")))
            for module in _runtime_modules():
                if getattr(module, "utcnow", None) is REAL_UTCNOW:
                    stack.enter_context(patch.object(module, "utcnow", virtual_now))
            timed_modules = (tasks, http, sys.modules.get("round_robin.providers.streaming"))
            for module in filter(None, timed_modules):
                stack.enter_context(patch.object(module, "time", clock))
            stack.enter_context(patch.object(configuration, "verify_frozen_configuration", verify_configuration))
            yield
    finally:
        active = False
        # A lazy import may bind an alias while the runtime is patched.
        # Those references were not on the exit stack.
        for module in _runtime_modules():
            for name, value in list(vars(module).items()):
                if value is virtual_now:
                    setattr(module, name, REAL_UTCNOW)
                elif value is verify_configuration:
                    setattr(module, name, verify)
