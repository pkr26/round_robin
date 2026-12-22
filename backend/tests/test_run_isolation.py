"""One run's failure stops only that run (complexity-metrics-1, claims-discussion-6; IMPROVEMENT_PLAN 3.4; docs/adr/0003).

The registered checks (backend/tests/register/test_register_runtime.py) run the audit's failure scenarios end to end.
These tests pin each boundary on its own: how isolate_transition classifies every error (exhaustively over the
product's own ValueError subclasses and the standard errors, and the Python errors SQLAlchemy wraps), what a
quarantine keeps and changes, and that neither a quarantine nor a fence ever raises on the saved state that caused it
(a configuration that is not a mapping among them), the receipt that commits before its advance, the advance and
finalize tasks, the authorization path, every phase of dispatcher.main(), every loop of reconcile_once and
dispatch_once (each run and each outbox item isolated, over every kind of poisoned saved value, and waiting for another
SQLite writer as before), the plain-column reads of other runs in admission and capacity, and the limited report for
unreadable evidence.
"""

import ast
from datetime import timedelta
from decimal import Decimal, InvalidOperation
import errno
import importlib
import json
import logging
from pathlib import Path
import sqlite3
import threading
import time
from types import SimpleNamespace

from celery.exceptions import SoftTimeLimitExceeded
from pydantic import BaseModel, ValidationError
import pytest
from sqlalchemy import delete, event, select, text, update
from sqlalchemy.exc import IntegrityError, InvalidRequestError, OperationalError, SQLAlchemyError, StatementError

import round_robin
from round_robin import errors
from round_robin.database.models import (Attempt, BudgetOperation, Event, EvidenceRecord, Meeting, Outbox, Owner, PreflightRecord, ReportVersion, Run,
                                         Step, utcnow)
from round_robin.dispatcher import service
from round_robin.orchestration import controller
from round_robin.orchestration.admission import TERMINAL, lock_work_run
from round_robin.orchestration.budget import BudgetDenied, aware
from round_robin.orchestration.controller import (PUBLICATION_BLOCKED, UNEXPECTED_CONFIGURATION, advance_run, fence_unreadable_saved_state, finalize_run,
                                                  isolate_transition, quarantine_run)
from round_robin.orchestration.policies import retryable_steps
from round_robin.orchestration.saved_state import SavedStateUnreadable
from round_robin.fixtures import sample_brief
from round_robin.providers.simulated import SimulatedProvider
from round_robin.schemas.briefs import DraftBrief
from round_robin.worker import tasks
from round_robin.worker.tasks import execute_step

from backend.tests.hang_guard import HANG_GUARD_SECONDS
from backend.tests.test_orchestration import factory as factory  # noqa: PLC0414
from backend.tests.test_orchestration import seed
from backend.tests.test_proposal_cutoff import assert_within_lease

PRIVATE = "PRIVATE_SAVED_TEXT_7f3a"


class _Strict(BaseModel):
    value: int


def _validation_error():
    try:
        _Strict.model_validate({"value": PRIVATE})
    except ValidationError as error:
        return error
    raise AssertionError("the model accepted a string")


def _product_value_errors():
    """Every ValueError subclass the product's source defines: none may be relabelled or stop more than its own run.

    The modules are found by reading the source, so the catalogue does not depend on what a run happened to import.
    """
    root = Path(round_robin.__file__).parent
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if any(isinstance(node, ast.ClassDef) and any(isinstance(base, ast.Name) and base.id == "ValueError" for base in node.bases)
               for node in tree.body):
            importlib.import_module(".".join(("round_robin", *path.relative_to(root).with_suffix("").parts)))
    found, pending = set(), list(ValueError.__subclasses__())
    while pending:
        candidate = pending.pop()
        pending.extend(candidate.__subclasses__())
        if candidate.__module__.startswith("round_robin."):
            found.add(candidate)
    return sorted(found, key=lambda candidate: (candidate.__module__, candidate.__qualname__))


PRODUCT_VALUE_ERRORS = _product_value_errors()

#: Everything a transition may raise that says something is wrong with this run's saved state or the code: quarantine.
QUARANTINED = {
    "ValueError": lambda: ValueError(PRIVATE),
    "ValidationError": _validation_error,
    "KeyError": lambda: KeyError(PRIVATE),
    "TypeError": lambda: TypeError(PRIVATE),
    "AttributeError": lambda: AttributeError(PRIVATE),
    "IndexError": lambda: IndexError(PRIVATE),
    "ZeroDivisionError": lambda: ZeroDivisionError(PRIVATE),
    "InvalidOperation": lambda: InvalidOperation(PRIVATE),
    "RecursionError": lambda: RecursionError(PRIVATE),
    "AssertionError": lambda: AssertionError(PRIVATE),
    "NotImplementedError": lambda: NotImplementedError(PRIVATE),
    "JSONDecodeError": lambda: json.JSONDecodeError(PRIVATE, PRIVATE, 0),
    "RuntimeError": lambda: RuntimeError(PRIVATE),
    "UnknownException": lambda: type("UnknownException", (Exception,), {})(PRIVATE),
    **{f"{error.__module__}.{error.__qualname__}": (lambda error=error: error(PRIVATE)) for error in PRODUCT_VALUE_ERRORS},
}

#: Errors that can pass when the same work is tried again: they propagate unchanged and the caller retries the run.
#: SQLAlchemy's StatementError for an error raised while it builds a statement is judged by the error it wraps.
RETRIED = {
    "OperationalError": lambda: OperationalError(PRIVATE, {}, Exception(PRIVATE)),
    "IntegrityError": lambda: IntegrityError(PRIVATE, {}, Exception(PRIVATE)),
    "BudgetDenied": lambda: BudgetDenied("unrelated_invariant"),
    "OSError": lambda: OSError(errno.EMFILE, PRIVATE),
    "TimeoutError": lambda: TimeoutError(PRIVATE),
    "ConnectionResetError": lambda: ConnectionResetError(PRIVATE),
    "MemoryError": lambda: MemoryError(PRIVATE),
    "StatementError(OSError)": lambda: StatementError(PRIVATE, "UPDATE runs", {}, OSError(errno.EMFILE, PRIVATE)),
    "StatementError(MemoryError)": lambda: StatementError(PRIVATE, "UPDATE runs", {}, MemoryError(PRIVATE)),
    "StatementError(InvalidRequestError)": lambda: StatementError(PRIVATE, "UPDATE runs", {}, InvalidRequestError(PRIVATE)),
    "StatementError(nothing wrapped)": lambda: StatementError(PRIVATE, "UPDATE runs", {}, None),
}


def _seed(factory, suffix):
    """A queued run of the suite's sample brief, with a deadline that never passes."""
    return seed(factory, suffix=suffix, brief=DraftBrief.model_validate({**sample_brief().model_dump(mode="json"), "deadline": "2099-12-15"}))


def _running(factory, suffix="one"):
    """A run that has been admitted, with its intake step pending."""
    run_id = _seed(factory, suffix)
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
    return run_id


def _blocked_events(session, run_id):
    return [event.payload for event in session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "run.report_publication_blocked"))]


def test_domain_errors_are_never_value_errors():
    assert not issubclass(errors.RoundRobinError, ValueError)
    assert issubclass(BudgetDenied, errors.RoundRobinError) and issubclass(BudgetDenied, RuntimeError)
    domain, pending = [], list(errors.RoundRobinError.__subclasses__())
    while pending:
        domain.append(pending.pop())
        pending.extend(domain[-1].__subclasses__())
    assert BudgetDenied in domain and not [error for error in domain if issubclass(error, ValueError)]
    assert errors.ENVIRONMENT_ERRORS == (OSError, MemoryError)
    # The catalogue below covers every ValueError the product's source defines.
    assert {"ClaimRejected", "CalculationError", "UnreadableReport", "StorageFailure"} <= {error.__name__ for error in PRODUCT_VALUE_ERRORS}


@pytest.mark.parametrize("make_error", list(QUARANTINED.values()), ids=list(QUARANTINED))
def test_any_other_error_in_a_transition_quarantines_only_its_run(factory, caplog, make_error):
    run_id, other = _running(factory, "one"), _seed(factory, "two")
    with factory() as session:
        before = session.get(Run, run_id)
        version, fence, intake = before.version, before.execution_fence, session.scalar(select(Step.id).where(Step.run_id == run_id))
        other_before = (session.get(Run, other).status, session.get(Run, other).version)
    error = make_error()

    def transition(session, run):
        # Partial work inside the savepoint is rolled back with it.
        run.stage = "synthesis"
        session.add(Event(id="event_partial", run_id=run.id, sequence=run.event_sequence + 1, event_type="partial", payload={}))
        raise error

    with caplog.at_level(logging.ERROR), factory.begin() as session:
        run = lock_work_run(session, run_id)
        assert isolate_transition(session, run, transition, where="test transition") == "quarantined"
    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stop_reason, run.stage) == ("failed", PUBLICATION_BLOCKED, "finished")
        assert (run.version, run.execution_fence) == (version + 1, fence + 1) and run.configuration[PUBLICATION_BLOCKED] is True
        assert session.get(Event, "event_partial") is None
        step = session.get(Step, intake)
        assert (step.status, step.error_code, step.lease_owner) == ("skipped", PUBLICATION_BLOCKED, None)
        assert session.get(BudgetOperation, f"finish_{run_id}").status == "released"
        assert session.scalar(select(ReportVersion.id).where(ReportVersion.run_id == run_id)) is None
        payloads = _blocked_events(session, run_id)
        assert [(payload["error_type"], payload["where"], payload["stage"]) for payload in payloads] == [(type(error).__name__, "test transition", "intake")]
        assert PRIVATE not in json.dumps([event.payload for event in session.scalars(select(Event).where(Event.run_id == run_id))])
        assert PRIVATE not in json.dumps(run.configuration)
        assert (session.get(Run, other).status, session.get(Run, other).version) == other_before
    assert PRIVATE not in caplog.text
    assert f"Run {run_id} stopped with {PUBLICATION_BLOCKED}: the test transition raised {type(error).__name__}" in caplog.text


@pytest.mark.parametrize("make_error", list(RETRIED.values()), ids=list(RETRIED))
def test_errors_that_can_pass_on_retry_propagate_unchanged(factory, make_error):
    run_id = _running(factory)
    error = make_error()

    def transition(session, run):
        raise error

    with pytest.raises(type(error)) as raised, factory.begin() as session:
        isolate_transition(session, lock_work_run(session, run_id), transition, where="test")
    assert raised.value is error
    with factory() as session:
        run = session.get(Run, run_id)
        assert run.status == "running" and not run.configuration.get(PUBLICATION_BLOCKED) and not _blocked_events(session, run_id)


def test_a_worker_soft_time_limit_is_retried_only_where_the_worker_says_so(factory):
    run_id = _running(factory)

    def transition(session, run):
        raise SoftTimeLimitExceeded()

    with pytest.raises(SoftTimeLimitExceeded), factory.begin() as session:
        isolate_transition(session, lock_work_run(session, run_id), transition, where="test", retried=tasks.WORKER_RETRIED)
    with factory.begin() as session:
        # Without the worker's rule it is just another error of this run.
        assert isolate_transition(session, lock_work_run(session, run_id), transition, where="test") == "quarantined"


def test_unreadable_saved_state_still_fences_and_base_exceptions_propagate(factory):
    fenced, interrupted = _running(factory, "one"), _seed(factory, "two")

    def unreadable(session, run):
        raise SavedStateUnreadable("Saved step data could not be decoded")

    with factory.begin() as session:
        assert isolate_transition(session, lock_work_run(session, fenced), unreadable, where="test") == "fenced"
    with factory() as session:
        run = session.get(Run, fenced)
        assert (run.status, run.stop_reason) == ("failed", "saved_state_integrity_failed") and not _blocked_events(session, fenced)

    def interrupt(session, run):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt), factory.begin() as session:
        isolate_transition(session, lock_work_run(session, interrupted), interrupt, where="test")


def test_a_quarantined_cancellation_stays_cancelled_and_is_never_finalized_or_retried_again(factory):
    run_id = _running(factory)
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        run.status = "cancel_requested"
        quarantine_run(session, run, ValueError(PRIVATE), where="test")
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        assert (run.status, run.stop_reason) == ("cancelled", PUBLICATION_BLOCKED)
        finalize_run(session, run, reason="active_deadline_exceeded")
        assert run.report_version == 0 and run.stop_reason == PUBLICATION_BLOCKED
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        run.status = "failed"
        assert retryable_steps(session, run) == []


def test_a_quarantine_survives_a_regressed_clock_and_an_unreadable_step_and_finish_hold(factory):
    """quarantine_run itself never raises on the saved state that may have caused the error."""
    run_id = _running(factory)
    raw = '{"' + PRIVATE + '":'
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        intake = session.scalar(select(Step.id).where(Step.run_id == run_id))
        run.active_started_at = utcnow() + timedelta(minutes=5)
        session.flush()
        session.execute(text("UPDATE steps SET result_json=:raw WHERE id=:id"), {"raw": raw, "id": intake})
        # Raw corruption of the run's own finish hold (SQLite only) once made the quarantine raise, so the run kept the
        # admission slot for ever and every pass only logged it.
        session.execute(text("UPDATE budget_operations SET metadata_json=:raw WHERE id=:id"), {"raw": raw, "id": f"finish_{run_id}"})
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        quarantine_run(session, run, RecursionError(PRIVATE), where="test")
        assert (run.status, run.stop_reason, run.active_started_at) == ("failed", PUBLICATION_BLOCKED, None)
        assert run.configuration["active_clock_invalid"] is True
    with factory() as session:
        # The unreadable step and finish hold are left exactly as they were (the hold's money is still counted as
        # reserved); the run is still stopped and recorded.
        assert session.execute(text("SELECT status, result_json FROM steps WHERE id=:id"), {"id": intake}).one() == ("pending", raw)
        assert session.execute(text("SELECT status, metadata_json FROM budget_operations WHERE id=:id"), {"id": f"finish_{run_id}"}).one() == ("held", raw)
        assert [payload["error_type"] for payload in _blocked_events(session, run_id)] == ["RecursionError"]


#: Saved configurations that are valid JSON but not a mapping. PostgreSQL stores them as readily as SQLite.
CONFIGURATION_SHAPES = {"list": [], "string": "corrupt " + PRIVATE, "number": 5, "null": None}


def save_configuration(session, run_id, value):
    """Store ``value`` as the run's saved configuration, as raw JSON, the way corruption or a bad write would."""
    cast = "CAST(:raw AS JSON)" if session.bind.dialect.name == "postgresql" else ":raw"
    session.execute(text(f"UPDATE runs SET configuration={cast} WHERE id=:id"), {"raw": json.dumps(value), "id": run_id})


@pytest.mark.parametrize("stop", ["quarantine", "fence"])
@pytest.mark.parametrize("shape", list(CONFIGURATION_SHAPES))
def test_a_fence_and_a_quarantine_never_raise_on_the_saved_configurations_shape(factory, caplog, shape, stop):
    """complexity-metrics-1 (round-2 review): both merged their flags into the saved configuration, so one that is valid
    JSON but not a mapping made them raise TypeError on the very value that broke the run's transition. The run was then
    never stopped: it kept the one admission slot and every other meeting expired in the queue."""
    run_id = _running(factory)
    value = CONFIGURATION_SHAPES[shape]
    with factory.begin() as session:
        lock_work_run(session, run_id).active_started_at = utcnow() + timedelta(minutes=5)  # and the clock has regressed
        session.flush()
        save_configuration(session, run_id, value)

    def broken(session, run):
        if stop == "fence":
            raise SavedStateUnreadable("Saved step data could not be decoded")
        return run.configuration.get("limits")  # as every transition does early on: AttributeError on this value

    with caplog.at_level(logging.WARNING), factory.begin() as session:
        assert isolate_transition(session, lock_work_run(session, run_id), broken, where="test") == ("fenced" if stop == "fence" else "quarantined")
    flag, reason = ("saved_state_unavailable", "saved_state_integrity_failed") if stop == "fence" else (PUBLICATION_BLOCKED, PUBLICATION_BLOCKED)
    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stop_reason, run.stage, run.active_started_at) == ("failed", reason, "finished", None)
        # The saved value is kept unchanged for repair, and every later reader finds a mapping.
        assert run.configuration == {UNEXPECTED_CONFIGURATION: value, "active_clock_invalid": True, flag: True}
        assert len(_blocked_events(session, run_id)) == (stop == "quarantine")
        # Nothing reopens or finalizes it again.
        assert retryable_steps(session, run) == []
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        finalize_run(session, run, reason="active_deadline_exceeded")
        assert run.report_version == 0 and run.stop_reason == reason
    assert PRIVATE not in caplog.text


def test_advance_run_maps_only_domain_denials_to_stop_reasons(factory, monkeypatch):
    denied, broken = _running(factory, "one"), _seed(factory, "two")

    def deny(session, run):
        raise BudgetDenied("invalid_frozen_inputs")

    monkeypatch.setattr(controller, "_ensure_steps", deny)
    with factory.begin() as session:
        run = lock_work_run(session, denied)
        advance_run(session, run)
        assert (run.status, run.stop_reason) == ("failed", "invalid_frozen_inputs")
    monkeypatch.setattr(controller, "_ensure_steps", lambda session, run: (_ for _ in ()).throw(_validation_error()))
    with pytest.raises(ValidationError), factory.begin() as session:
        advance_run(session, lock_work_run(session, broken))
    with factory() as session:
        assert session.get(Run, broken).stop_reason is None and session.scalar(select(ReportVersion.id).where(ReportVersion.run_id == broken)) is None


def _registry():
    return {provider: SimulatedProvider(provider) for provider in ("openai", "anthropic", "google")}


@pytest.mark.parametrize("deferred", [OperationalError("advance", {}, Exception("synthetic")), SoftTimeLimitExceeded(), OSError(errno.ENOSPC, "full")],
                         ids=["database", "soft-time-limit", "environment"])
def test_the_receipt_commits_before_its_advance_and_a_retryable_advance_failure_defers_it(factory, monkeypatch, deferred):
    run_id = _running(factory)
    with factory() as session:
        intake = session.scalar(select(Step.id).where(Step.run_id == run_id))
    real = tasks.advance_run
    monkeypatch.setattr(tasks, "advance_run", lambda session, run: (_ for _ in ()).throw(deferred))
    outcome = execute_step(intake, session_factory=factory, adapter_registry=_registry())
    assert outcome["status"] == "persisted"
    with factory() as session:
        run = session.get(Run, run_id)
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == intake))
        assert session.get(Step, intake).status == "succeeded" and attempt.status == "succeeded"
        assert session.get(BudgetOperation, attempt.id).status == "settled"
        assert run.status == "running" and run.stage == "intake" and not run.configuration.get(PUBLICATION_BLOCKED)
        assert session.scalar(select(Outbox.status).where(Outbox.run_id == run_id, Outbox.kind == "advance")) == "pending"
    # The committed intention is what the advance task (or the reconciler) runs later.
    monkeypatch.setattr(tasks, "advance_run", real)
    monkeypatch.setattr(tasks, "SessionLocal", factory)
    assert tasks.advance_task(run_id) == {"status": "advanced"}
    with factory() as session:
        assert session.get(Run, run_id).stage == "proposals"
        assert len(list(session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal")))) == 3


def test_unreadable_saved_state_after_the_receipt_fences_the_run_and_keeps_the_contribution(factory, monkeypatch):
    run_id = _running(factory)
    with factory() as session:
        intake = session.scalar(select(Step.id).where(Step.run_id == run_id))

    def unreadable(session, run):
        raise SavedStateUnreadable("Saved step data could not be decoded")

    monkeypatch.setattr(tasks, "advance_run", unreadable)
    outcome = execute_step(intake, session_factory=factory, adapter_registry=_registry())
    assert outcome["status"] == "receipt_persisted_state_unavailable" and outcome["attempt_id"]
    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stop_reason) == ("failed", "saved_state_integrity_failed")
        assert session.get(Step, intake).status == "succeeded" and session.get(Attempt, outcome["attempt_id"]).status == "succeeded"
    # A transition for a run that no longer exists does nothing.
    assert tasks._after_commit(factory, "run_missing", ("advance", None), where="test") is None


def test_the_advance_and_finalize_tasks_quarantine_only_their_run(factory, monkeypatch):
    advanced, finalized, cancelled = _running(factory, "one"), _seed(factory, "two"), _seed(factory, "three")
    monkeypatch.setattr(tasks, "SessionLocal", factory)
    monkeypatch.setattr(tasks, "advance_run", lambda session, run: (_ for _ in ()).throw(ValueError(PRIVATE)))
    assert tasks.advance_task(advanced) == {"status": "advanced"}
    monkeypatch.setattr(tasks, "finalize_run", lambda session, run: (_ for _ in ()).throw(KeyError(PRIVATE)))
    assert tasks.finalize_task(finalized) == {"status": "finalized"}
    with factory.begin() as session:
        lock_work_run(session, cancelled).status = "cancel_requested"
    monkeypatch.setattr(tasks, "finalize_cancelled_safely", lambda session, run: (_ for _ in ()).throw(TypeError(PRIVATE)))
    assert tasks.finalize_task(cancelled) == {"status": "finalized"}
    with factory() as session:
        states = {run_id: (session.get(Run, run_id).status, session.get(Run, run_id).stop_reason) for run_id in (advanced, finalized, cancelled)}
        where = {run_id: [payload["where"] for payload in _blocked_events(session, run_id)] for run_id in (advanced, finalized, cancelled)}
    assert states == {advanced: ("failed", PUBLICATION_BLOCKED), finalized: ("failed", PUBLICATION_BLOCKED), cancelled: ("cancelled", PUBLICATION_BLOCKED)}
    assert where == {advanced: ["advance task"], finalized: ["finalize task"], cancelled: ["finalize task"]}
    monkeypatch.setattr(tasks, "advance_run", lambda session, run: (_ for _ in ()).throw(OperationalError("advance", {}, Exception("synthetic"))))
    retried = _seed(factory, "four")
    assert tasks.advance_task(retried) == {"status": "database_outcome_unconfirmed"}
    with factory() as session:
        assert session.get(Run, retried).status == "queued"


def test_a_report_error_while_authorization_finalizes_stops_only_that_run_without_a_call(factory, monkeypatch):
    run_id = _running(factory)
    with factory() as session:
        intake = session.scalar(select(Step.id).where(Step.run_id == run_id))
    monkeypatch.setattr(tasks, "build_request", lambda session, run, step, **options: (_ for _ in ()).throw(BudgetDenied("finish_time_reserve")))
    monkeypatch.setattr(controller, "build_report", lambda run, steps, **options: (_ for _ in ()).throw(ValueError(PRIVATE)))
    registry = _registry()
    assert execute_step(intake, session_factory=factory, adapter_registry=registry) == {"status": "policy_blocked", "code": "finish_time_reserve"}
    assert all(provider.calls == 0 for provider in registry.values())
    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stop_reason) == ("failed", PUBLICATION_BLOCKED)
        assert session.get(Step, intake).status == "failed" and session.get(Step, intake).error_code == "finish_time_reserve"
        assert [payload["where"] for payload in _blocked_events(session, run_id)] == ["worker authorization"]


class _Stop:
    def __init__(self, iterations):
        self.left = iterations

    def is_set(self):
        return self.left <= 0

    def set(self):
        self.left = 0

    def wait(self, seconds):
        self.left -= 1


PHASES = ("reconcile", "dispatch", "image reconcile", "image dispatch")
LOOP_ERRORS = {
    "SQLAlchemyError": lambda: SQLAlchemyError(PRIVATE),
    "ValidationError": _validation_error,
    "BudgetDenied": lambda: BudgetDenied("discussion_integrity_failed"),
    "ValueError": lambda: ValueError(PRIVATE),
    "KeyError": lambda: KeyError(PRIVATE),
    "RuntimeError": lambda: RuntimeError(PRIVATE),
    "OSError": lambda: OSError(errno.EMFILE, PRIVATE),
}


@pytest.mark.parametrize("phase", PHASES)
@pytest.mark.parametrize("make_error", list(LOOP_ERRORS.values()), ids=list(LOOP_ERRORS))
def test_dispatcher_main_outlives_every_error_of_every_phase(monkeypatch, caplog, phase, make_error):
    """tests-slice-2-5: the loop's resilience test raised only SQLAlchemyError; every other error ended the dispatcher."""
    from round_robin.operations import maintenance
    from round_robin.worker import image_tasks

    calls, error = [], make_error()
    monkeypatch.setattr(service, "threading", SimpleNamespace(Event=lambda: _Stop(3)))
    monkeypatch.setattr(service, "signal", SimpleNamespace(signal=lambda *arguments: None, SIGTERM=15, SIGINT=2))
    monkeypatch.setattr(maintenance, "maintenance", lambda *arguments: None)

    def work(name):
        def run(*arguments, **options):
            calls.append(name)
            if name == phase and calls.count(name) == 1:
                raise error
        return run

    monkeypatch.setattr(service, "reconcile_once", work("reconcile"))
    monkeypatch.setattr(service, "dispatch_once", work("dispatch"))
    monkeypatch.setattr(image_tasks, "reconcile_image_operations", work("image reconcile"))
    monkeypatch.setattr(image_tasks, "dispatch_pending_image_operations", work("image dispatch"))
    with caplog.at_level(logging.WARNING):
        service.main()
    # The failed phase does not skip the phases after it, and every later iteration runs them all.
    assert calls == list(PHASES) * 3
    assert PRIVATE not in caplog.text
    logged = f"Dispatcher {phase} phase failed with {type(error).__name__}"
    assert (logged in caplog.text) is not isinstance(error, SQLAlchemyError)


def test_reconcile_once_quarantines_the_failing_run_and_still_reconciles_the_others(factory, monkeypatch):
    poisoned, healthy = _running(factory, "one"), _seed(factory, "two")
    real = service.advance_run

    def advance(session, run):
        if run.id == poisoned:
            raise ValueError(PRIVATE)
        return real(session, run)

    monkeypatch.setattr(service, "advance_run", advance)
    for _ in range(2):
        service.reconcile_once(session_factory=factory)
    with factory() as session:
        assert (session.get(Run, poisoned).status, session.get(Run, poisoned).stop_reason) == ("failed", PUBLICATION_BLOCKED)
        assert [payload["where"] for payload in _blocked_events(session, poisoned)] == ["dispatcher reconciler"]
        assert session.get(Run, healthy).status == "running" and session.scalar(select(Step.id).where(Step.run_id == healthy))


def test_one_runs_unexpected_error_never_blocks_the_other_loops_of_reconcile_once(factory, monkeypatch, caplog):
    """The finish-release, orphan-attempt and per-run loops each skip only the item that raised, and log no private text."""
    from round_robin.orchestration import policies

    runs = {}
    for suffix in ("bad", "good"):
        run_id = _running(factory, suffix)
        with factory.begin() as session:
            run = lock_work_run(session, run_id)
            step = session.scalar(select(Step).where(Step.run_id == run_id))
            run.status, step.status = "failed", "skipped"
            now = utcnow()
            session.add(BudgetOperation(id=f"attempt_{suffix}", run_id=run_id, owner_id=run.owner_id, kind="model", status="reserved", reserved_usd="0",
                                        authorized_at=now - timedelta(minutes=5), metadata_json={"model_call": True}))
            session.add(Attempt(id=f"attempt_{suffix}", run_id=run_id, step_id=step.id, provider=step.provider, status="authorized", reserved_usd="0",
                                authorized_at=now - timedelta(minutes=5), configuration={}))
        runs[suffix] = run_id
    queued = _seed(factory, "queued")
    real_retryable, real_validate, real_lock = policies.retryable_steps, service._validate_attempt_ledger, service.lock_work_run

    def retryable(session, run, **options):
        if run.id == runs["bad"]:
            raise ValueError(PRIVATE)
        return real_retryable(session, run, **options)

    def validate(session, run, step, attempt):
        if run.id == runs["bad"]:
            raise AttributeError(PRIVATE)
        return real_validate(session, run, step, attempt)

    monkeypatch.setattr(policies, "retryable_steps", retryable)
    monkeypatch.setattr(service, "_validate_attempt_ledger", validate)
    with caplog.at_level(logging.WARNING):
        service.reconcile_once(session_factory=factory)
    with factory() as session:
        assert session.get(BudgetOperation, f"finish_{runs['bad']}").status == "held"
        assert session.get(BudgetOperation, f"finish_{runs['good']}").status == "released"
        assert session.get(Attempt, "attempt_bad").status == "authorized" and session.get(Attempt, "attempt_good").status == "unknown"
        assert session.get(Run, queued).status == "running"
    assert "Dispatcher finish release for run run_bad was left for the next pass after ValueError." in caplog.text
    assert "Dispatcher orphan attempt attempt_bad was left for the next pass after AttributeError." in caplog.text

    # An environment error while locking one run leaves that run for the next pass; the others are still reconciled.
    later, advanced, real_advance = _seed(factory, "later"), [], service.advance_run
    monkeypatch.setattr(service, "lock_work_run", lambda session, run_id: (_ for _ in ()).throw(OSError(errno.EMFILE, PRIVATE)) if run_id == queued else real_lock(session, run_id))
    monkeypatch.setattr(service, "advance_run", lambda session, run: (advanced.append(run.id), real_advance(session, run))[1])
    with caplog.at_level(logging.WARNING):
        service.reconcile_once(session_factory=factory)
    assert f"Dispatcher run {queued} was left for the next pass after OSError." in caplog.text and PRIVATE not in caplog.text
    assert advanced == [later]
    with factory() as session:
        assert session.get(Run, queued).status == "running" and not session.get(Run, queued).configuration.get(PUBLICATION_BLOCKED)


def _configure(session, run_id, **values):
    run = session.get(Run, run_id)
    run.configuration = {**run.configuration, **values}


def _raw(session, table, column, identity):
    """Store saved JSON that cannot be decoded at all, as raw corruption would (SQLite keeps JSON as text)."""
    session.execute(text(f"UPDATE {table} SET {column}=:raw WHERE id=:id"), {"raw": '{"' + PRIVATE + '":', "id": identity})


#: One run's saved value that reading its outbox item raises on: valid JSON of an unexpected shape (as on PostgreSQL),
#: or saved JSON that cannot be decoded (the run's step, the item's payload, or the run's own row). Each gets
#: (session, run_id, step_id, item_id).
SAVED_POISONS = {
    "dispatch_controls_not_a_mapping": lambda session, run_id, step_id, item_id: _configure(session, run_id, step_dispatch=[]),
    "step_control_not_a_mapping": lambda session, run_id, step_id, item_id: _configure(session, run_id, step_dispatch={step_id: 5}),
    "payload_not_a_mapping": lambda session, run_id, step_id, item_id: session.execute(update(Outbox).where(Outbox.id == item_id).values(payload=[])),
    "unreadable_step": lambda session, run_id, step_id, item_id: _raw(session, "steps", "result_json", step_id),
    "unreadable_payload": lambda session, run_id, step_id, item_id: _raw(session, "outbox", "payload", item_id),
    "unreadable_run_row": lambda session, run_id, step_id, item_id: _raw(session, "runs", "configuration", run_id),
}


def _poisoned_execute(factory, poison):
    """Run "one" is admitted with its intake's execute row pending and that row's saved state poisoned; run "two" waits."""
    poisoned, other = _running(factory, "one"), _seed(factory, "two")
    with factory() as session:
        step_id = session.scalar(select(Step.id).where(Step.run_id == poisoned))
        item_id = session.scalar(select(Outbox.id).where(Outbox.run_id == poisoned, Outbox.kind == "execute"))
    with factory.begin() as session:
        session.execute(update(Outbox).where(Outbox.run_id == poisoned, Outbox.kind == "advance").values(status="done"))
        SAVED_POISONS[poison](session, poisoned, step_id, item_id)
    return poisoned, other, item_id


@pytest.mark.parametrize("poison", list(SAVED_POISONS))
def test_one_items_saved_state_never_stops_dispatch_for_the_others(factory, caplog, poison):
    """complexity-metrics-1 (persistence-schema-1): dispatch_once published every item in one transaction, so one run's
    saved value stopped every meeting's dispatch on every pass, and each pass resent what it had sent before the error."""
    poisoned, other, item_id = _poisoned_execute(factory, poison)
    sent = []

    def send(kind, argument):
        sent.append((kind, argument))

    before = utcnow()
    with caplog.at_level(logging.WARNING):
        assert service.dispatch_once(session_factory=factory, sender=send) == 1
        # What one pass sent stays published, so the next pass sends nothing again; the poisoned item waits.
        assert service.dispatch_once(session_factory=factory, sender=send) == 0
    assert sent == [("advance", other)]
    with factory() as session:
        status, due, attempts = session.execute(select(Outbox.status, Outbox.due_at, Outbox.publication_attempts).where(Outbox.id == item_id)).one()
        assert status == "pending" and aware(due) >= before + service.RETRY_AFTER_ERROR and not attempts
        assert session.scalar(select(Outbox.status).where(Outbox.run_id == other)) == "published"
    assert f"Dispatcher dispatch of outbox item {item_id} for run {poisoned} raised " in caplog.text
    assert "; the item is retried in 30 s." in caplog.text and PRIVATE not in caplog.text
    # Once its run has finished, the item is retired unsent, even while its saved state still cannot be read.
    with factory.begin() as session:
        session.execute(update(Run).where(Run.id == poisoned).values(status="failed"))
        session.execute(update(Outbox).where(Outbox.id == item_id).values(due_at=utcnow() - timedelta(seconds=1)))
    assert service.dispatch_once(session_factory=factory, sender=send) == 0
    with factory() as session:
        assert session.scalar(select(Outbox.status).where(Outbox.id == item_id)) == "done"
    assert sent == [("advance", other)] and PRIVATE not in caplog.text


@pytest.mark.parametrize("poison", list(SAVED_POISONS))
def test_one_items_saved_state_never_stops_republication_for_the_others(factory, caplog, poison):
    """The same poison with every delivery lost: the reconciler's republication read each item in one shared loop."""
    poisoned, other, item_id = _poisoned_execute(factory, poison)
    with factory.begin() as session:
        session.execute(update(Outbox).values(status="published", published_at=utcnow() - timedelta(seconds=60)))
    before = utcnow()
    with caplog.at_level(logging.WARNING):
        service.reconcile_once(session_factory=factory)
    with factory() as session:
        # The other meeting's lost delivery goes out again.
        assert session.scalar(select(Outbox.status).where(Outbox.run_id == other)) == "pending"
        run_status = session.scalar(select(Run.status).where(Run.id == poisoned))
        status, due = session.execute(select(Outbox.status, Outbox.due_at).where(Outbox.id == item_id)).one()
    if poison == "unreadable_step":
        # The reconciler reads the run's saved steps first and fences it, so its work is simply retired.
        assert (run_status, status) == ("failed", "done")
    else:
        assert run_status == "running" and status == "pending" and aware(due) >= before + service.RETRY_AFTER_ERROR
        assert f"Dispatcher republication of outbox item {item_id} for run {poisoned} raised " in caplog.text
    assert PRIVATE not in caplog.text


def test_the_duplicate_advance_repair_never_decodes_a_saved_payload(factory):
    run_id = _seed(factory, "one")
    with factory.begin() as session:
        session.execute(update(Outbox).where(Outbox.run_id == run_id).values(status="done"))
        session.get(Run, run_id).status = "failed"
        for identity in ("work_a_kept", "work_b_duplicate"):
            session.add(Outbox(id=identity, run_id=run_id, kind="advance", status="pending", payload={"run_id": run_id}, due_at=utcnow()))
        session.flush()
        _raw(session, "outbox", "payload", "work_a_kept")
    service.reconcile_once(session_factory=factory)
    with factory() as session:
        assert dict(session.execute(select(Outbox.id, Outbox.status).where(Outbox.id.in_(["work_a_kept", "work_b_duplicate"]))).all()) == {
            "work_a_kept": "pending", "work_b_duplicate": "done"}


def test_an_item_gone_before_its_savepoint_is_skipped_and_every_other_item_still_goes_out(factory, monkeypatch):
    """A pass claims its items by identity and reads each one in its own savepoint. On SQLite the claim holds no lock, so
    a claimed item can be deleted in between (by an operator's manual repair, say). Dispatch and republication skip it
    and send every other item. A published execute item that names no step is cancelled, never sent again."""
    active = _running(factory, "active")  # holds the one admission slot, so the queued runs below stay queued
    gone, kept = _seed(factory, "gone"), _seed(factory, "kept")
    with factory.begin() as session:
        session.execute(update(Outbox).where(Outbox.run_id == active).values(status="done"))
        doomed = [session.scalar(select(Outbox.id).where(Outbox.run_id == gone))]
    real_begin = service._begin_now

    def delete_then_begin(session):
        # Between the pass's claim and the first item's savepoint, another connection deletes one claimed item.
        with factory.begin() as other:
            assert other.execute(delete(Outbox).where(Outbox.id.in_(doomed))).rowcount == 1
        real_begin(session)

    monkeypatch.setattr(service, "_begin_now", delete_then_begin)
    sent = []
    assert service.dispatch_once(session_factory=factory, sender=lambda kind, argument: sent.append((kind, argument))) == 1
    assert sent == [("advance", kept)]
    # Every delivery is lost, and another claimed item is deleted the same way before republication reads it.
    stale = utcnow() - timedelta(seconds=60)
    with factory.begin() as session:
        kept_item = session.scalar(select(Outbox.id).where(Outbox.run_id == kept))
        session.execute(update(Outbox).where(Outbox.id == kept_item).values(published_at=stale))
        session.add_all([Outbox(id="work_gone", run_id=gone, kind="advance", status="published", payload={"run_id": gone}, due_at=stale, published_at=stale),
                         Outbox(id="work_no_step", run_id=kept, kind="execute", status="published", payload={}, due_at=stale, published_at=stale)])
    doomed[:] = ["work_gone"]
    service.reconcile_once(session_factory=factory)
    with factory() as session:
        states = dict(session.execute(select(Outbox.id, Outbox.status).where(Outbox.id.in_([kept_item, "work_gone", "work_no_step"]))).all())
        assert session.scalar(select(Run.status).where(Run.id == kept)) == "queued"
    assert states == {kept_item: "pending", "work_no_step": "cancelled"}


def test_a_database_error_while_publishing_one_item_still_rolls_the_whole_pass_back(factory, monkeypatch):
    """Only a database error leaves the pass: its outcome is unknown, so nothing of the pass commits, as before."""
    first, second = _seed(factory, "one"), _seed(factory, "two")
    real, sent = service._publish, []

    def publish(session, item, sender):
        if item.run_id == second:
            raise OperationalError("publish", {}, Exception("synthetic"))
        return real(session, item, sender)

    monkeypatch.setattr(service, "_publish", publish)
    with pytest.raises(OperationalError):
        service.dispatch_once(session_factory=factory, sender=lambda kind, argument: sent.append(argument))
    with factory() as session:
        assert set(session.scalars(select(Outbox.status).where(Outbox.run_id.in_([first, second])))) == {"pending"}
    # Delivery is at least once: the first item went out and is sent again by the next pass.
    assert sent == [first]


def _competing_writer(factory, hold):
    """Another SQLite connection holds the write lock for ``hold`` seconds, or with ``hold=None`` until the caller calls the
    release it returns. Returns an event that is set just before the lock is released, so a pass that finished with the
    event still clear never waited for it, and the timer or the release."""
    writer = sqlite3.connect(factory.kw["bind"].url.database, isolation_level=None, check_same_thread=False)
    writer.execute("BEGIN IMMEDIATE")
    releasing = threading.Event()

    def release():
        releasing.set()
        writer.execute("COMMIT")
        writer.close()

    if hold is None:
        return releasing, release
    timer = threading.Timer(hold, release)
    timer.start()
    return releasing, timer


@pytest.mark.parametrize("work", ["dispatch", "republication"])
def test_a_pass_with_work_waits_for_another_sqlite_writer_and_an_idle_pass_takes_no_write_lock(factory, work):
    """Round-2 review: the pass opened a deferred transaction before reading its items, and SQLite refuses at once,
    without waiting, to upgrade that read lock to a write lock while another connection writes. So the pass raised
    "database is locked" after sending its first item, which the next pass sent again. Before the per-item savepoints,
    and again now, the pass waits for the writer and sends every item once."""
    runs = sorted(_seed(factory, suffix) for suffix in ("one", "two", "three"))
    if work == "republication":
        with factory.begin() as session:
            session.execute(update(Run).values(status="failed"))
            session.execute(update(Outbox).values(status="published", published_at=utcnow() - timedelta(seconds=60)))
    sent = []
    # When the writer's timer fires late, the pass still waits for it: new connections of this engine wait for another
    # writer for up to the hang guard, not the driver's default 5 s.
    engine = factory.kw["bind"]
    event.listen(engine, "connect", lambda connection, record: connection.execute(f"PRAGMA busy_timeout = {HANG_GUARD_SECONDS * 1000}"))
    engine.dispose()
    releasing, timer = _competing_writer(factory, hold=0.5)
    if work == "dispatch":
        assert service.dispatch_once(session_factory=factory, sender=lambda kind, argument: sent.append(argument)) == 3
    else:
        service.reconcile_once(session_factory=factory)
    assert releasing.is_set(), "the pass finished without waiting for the other writer"
    timer.join()
    with factory() as session:
        statuses = list(session.scalars(select(Outbox.status)))
    assert (sorted(sent), statuses) == ((runs, ["published"] * 3) if work == "dispatch" else ([], ["done"] * 3))
    # A pass without work takes no write lock, so it never waits for a writer: it returns while the other writer still holds
    # the lock, which the test releases only afterwards. A pass that needed the lock would instead wait out SQLite's busy
    # timeout and raise "database is locked".
    _, release = _competing_writer(factory, hold=None)
    try:
        assert service.dispatch_once(session_factory=factory, sender=lambda kind, argument: sent.append(argument)) == 0
        if work == "republication":
            assert service.reconcile_once(session_factory=factory) == 0
    finally:
        release()


def test_another_runs_unreadable_saved_row_never_fails_this_runs_admission_or_calls(factory, caplog):
    """A queued run whose own row cannot be decoded, and another run's orphaned call whose saved request, response and
    configuration cannot be decoded, stop nothing but themselves: admission order and provider capacity read other
    runs through plain columns only. Before, the first quarantined every other queued run as it was admitted, and the
    second made every call of every run raise."""
    from round_robin.orchestration import admission

    orphaned = _running(factory, "three")
    healthy, unreadable = _seed(factory, "one"), _seed(factory, "two")
    with factory.begin() as session:
        run = lock_work_run(session, orphaned)
        step = session.scalar(select(Step).where(Step.run_id == orphaned))
        run.status, step.status = "failed", "skipped"
        seeded = utcnow()
        authorized = seeded - timedelta(seconds=5)
        session.add(BudgetOperation(id="attempt_orphan", run_id=orphaned, owner_id=run.owner_id, kind="model", status="reserved", reserved_usd="0",
                                    authorized_at=authorized, metadata_json={"model_call": True}))
        session.add(Attempt(id="attempt_orphan", run_id=orphaned, step_id=step.id, provider=step.provider, status="authorized", reserved_usd="0",
                            authorized_at=authorized, request_json={"packet": "x"}, response_json={"content": "x"}, configuration={}))

    def capacity():
        with factory() as session:
            return (admission.capacity_delay_seconds(session),
                    {provider: admission.provider_capacity_available(session, provider) for provider in ("openai", "anthropic", "google")})

    delay, readable = capacity()
    # The orphan's lease ends 150 s after its authorization, which was 5 s before `seeded`: 145 s after `seeded`.
    assert_within_lease(delay, 145, seeded)
    with factory.begin() as session:
        for column in ("request_json", "response_json", "configuration"):
            _raw(session, "attempts", column, "attempt_orphan")
        _raw(session, "runs", "configuration", unreadable)
    delay, available = capacity()
    assert available == readable
    assert_within_lease(delay, 145, seeded)
    with caplog.at_level(logging.WARNING):
        service.reconcile_once(session_factory=factory)
    with factory() as session:
        run = session.get(Run, healthy)
        assert (run.status, run.stop_reason) == ("running", None) and not _blocked_events(session, healthy)
        intake = session.scalar(select(Step.id).where(Step.run_id == healthy))
    assert f"Dispatcher run {unreadable} was left for the next pass after JSONDecodeError." in caplog.text
    assert execute_step(intake, session_factory=factory, adapter_registry=_registry())["status"] == "persisted"
    assert PRIVATE not in caplog.text


def other_owners_meeting(factory, suffix):
    """A queued meeting of another owner, seeded as _seed does."""
    run_id = _seed(factory, suffix)
    with factory.begin() as session:
        if session.get(Owner, "owner_other") is None:
            session.add(Owner(id="owner_other"))
            session.flush()
        for row in (session.get(Meeting, f"meeting_{suffix}"), session.get(PreflightRecord, f"preflight_{suffix}"), session.get(Run, run_id)):
            row.owner_id = "owner_other"
    return run_id


def _statuses(factory, *run_ids):
    with factory() as session:
        return tuple(session.scalar(select(Run.status).where(Run.id == run_id)) for run_id in run_ids)


def drive(factory, monkeypatch, *run_ids, ticks=60):
    """Tick the real dispatcher (reconcile_once, then dispatch_once) and run what each tick publishes through the real
    worker task bodies, until every run in ``run_ids`` has finished. An exception that escapes a phase or a task fails
    the test, as does a run that never finishes."""
    monkeypatch.setattr(tasks, "SessionLocal", factory)
    registry, published = _registry(), []
    for _ in range(ticks):
        if all(status in TERMINAL for status in _statuses(factory, *run_ids)):
            return
        service.reconcile_once(session_factory=factory)
        service.dispatch_once(session_factory=factory, sender=lambda kind, argument: published.append((kind, argument)))
        batch, published[:] = list(published), []
        for kind, argument in batch:
            if kind == "execute":
                tasks.execute_step(argument["step_id"], session_factory=factory, adapter_registry=registry,
                                   dispatch_generation=argument.get("dispatch_generation"))
            else:
                {"advance": tasks.advance_task, "finalize": tasks.finalize_task}[kind](argument)
    raise AssertionError(f"after {ticks} dispatcher ticks the runs are still {_statuses(factory, *run_ids)}")


@pytest.mark.parametrize("shape", list(CONFIGURATION_SHAPES))
def test_a_running_run_whose_configuration_is_not_a_mapping_stops_and_another_owners_meeting_completes(factory, monkeypatch, caplog, shape):
    """complexity-metrics-1 (round-2 review), through the real dispatcher and worker. The quarantine raised on the
    configuration that broke the run's transition, so the run stayed running with the one admission slot, every pass
    only logged it, and every other owner's meeting expired in the queue (admission_expired)."""
    poisoned, other = _running(factory, "one"), other_owners_meeting(factory, "other")
    value = CONFIGURATION_SHAPES[shape]
    with factory.begin() as session:
        save_configuration(session, poisoned, value)
    with caplog.at_level(logging.WARNING):
        drive(factory, monkeypatch, poisoned, other)
    with factory() as session:
        run = session.get(Run, poisoned)
        assert (run.status, run.stop_reason, run.stage, run.report_version) == ("failed", PUBLICATION_BLOCKED, "finished", 0)
        assert run.configuration == {UNEXPECTED_CONFIGURATION: value, PUBLICATION_BLOCKED: True}
        payloads = _blocked_events(session, poisoned)
        assert [(payload["where"], payload["error_type"], payload["stage"]) for payload in payloads] == [("dispatcher reconciler", "AttributeError", "intake")]
        assert list(session.scalars(select(Step.status).where(Step.run_id == poisoned))) == ["skipped"]
        assert session.get(BudgetOperation, f"finish_{poisoned}").status == "released"
        completed = session.get(Run, other)
        assert (completed.owner_id, completed.status, completed.report_version) == ("owner_other", "completed", 1)
    assert "was left for the next pass" not in caplog.text and PRIVATE not in caplog.text


def test_a_value_a_column_cannot_store_quarantines_only_its_run(factory, caplog):
    """Round-2 review: a Python error that SQLAlchemy wraps while it builds a statement (here a value a JSON column
    cannot store) is the run's own data or code and fails the same way every time. SQLite raised it as a StatementError,
    which was retried for ever while the run kept the admission slot; PostgreSQL's driver raises it unwrapped, and there
    the run was quarantined. Both now quarantine it, named by the error it wraps."""
    run_id, other = _running(factory, "one"), _seed(factory, "two")

    def unstorable(session, run):
        run.configuration = {**run.configuration, "unstorable": Decimal("1.5")}
        session.flush()

    with caplog.at_level(logging.ERROR), factory.begin() as session:
        assert isolate_transition(session, lock_work_run(session, run_id), unstorable, where="test") == "quarantined"
    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stop_reason) == ("failed", PUBLICATION_BLOCKED) and "unstorable" not in run.configuration
        assert [payload["error_type"] for payload in _blocked_events(session, run_id)] == ["TypeError"]
        assert session.get(Run, other).status == "queued"
    assert f"Run {run_id} stopped with {PUBLICATION_BLOCKED}: the test raised TypeError at stage intake" in caplog.text


def test_an_unreadable_unrelated_passage_yields_the_limited_report_in_the_briefs_own_timezone(factory):
    """claims-discussion-6: with stored evidence unreadable the report interprets no saved detail and blames no input."""
    run_id = _running(factory)
    with factory() as session:
        intake = session.scalar(select(Step.id).where(Step.run_id == run_id))
    execute_step(intake, session_factory=factory, adapter_registry=_registry())
    with factory.begin() as session:
        unrelated = sorted(session.scalars(select(EvidenceRecord.id).where(EvidenceRecord.run_id == run_id)))[-1]
        session.execute(text("UPDATE evidence SET content=:raw WHERE id=:id"), {"raw": '{"' + PRIVATE + '":', "id": unrelated})
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        finalize_run(session, run, reason="protocol_complete")
        # The limited report presents no substantive result, so the run fails, whatever contributed before.
        assert (run.status, run.stop_reason) == ("failed", "evidence_integrity_failed")
    with factory() as session:
        report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id)).content
        brief_zone = session.get(Run, run_id).configuration["resolved_brief"]["timezone"]
    assert report["valuation_timezone"] == brief_zone != "UTC"
    assert report["main_reasons"][0].startswith("Stored evidence or claims cannot be validated")
    assert "Stored evidence could not be validated and is unavailable in this report." in report["main_reasons"]
    assert (report["tradeoff"], report["next_action"]) == ("The stored evidence could not be read reliably.", "Review the selected evidence and start a new run.")
    assert report["evidence_ids"] == [] and report["comparison"] == [] and not report.get("issues") and report["recommendation"] is None
    assert "inputs cannot be validated" not in json.dumps(report) and PRIVATE not in json.dumps(report)


def test_a_later_report_of_a_run_whose_evidence_reads_again_drops_the_stale_flag(factory):
    """An earlier fallback's flag does not outlive the evidence it described: a later finalization that reads every
    passage publishes the full report, and nothing says the evidence is unavailable."""
    run_id = _running(factory)
    with factory() as session:
        intake = session.scalar(select(Step.id).where(Step.run_id == run_id))
    execute_step(intake, session_factory=factory, adapter_registry=_registry())
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        run.configuration = {**run.configuration, "comparison_unavailable_reason": "evidence_integrity_failed"}
        finalize_run(session, run, reason="protocol_complete")
        assert run.stop_reason == "protocol_complete" and "comparison_unavailable_reason" not in run.configuration
    with factory() as session:
        report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id)).content
    assert report["comparison"] and report["evidence_ids"]
    assert "Stored evidence could not be validated and is unavailable in this report." not in report["main_reasons"]
