"""The Tier 0 chaos suite: two meetings share one database, chaos hits meeting A, and unrelated meeting B must complete.

IMPROVEMENT_PLAN 5.8 makes a chaos suite part of Tier 0. Later fixes add their
scenarios to ``CHAOS``, each in the change that makes it pass: fix #3
(x-complexity-metrics-1, a report ValueError), fix #4 (a worker lost after
authorization, a pause that lands mid-call), fix #5 (a purge tombstone), fix #6
(ENOSPC and EMFILE), fix #17 (a rule change while saved reports exist) and
fix #19 (an oversized backup). A scenario injects its fault into meeting A only
(``ChaosContext.patch`` replaces a product function for the run and checks
``ChaosContext.a`` itself) and may state what A must show. Meeting B belongs to
another owner and waits behind A for the one admission slot; it must end
exactly as it ends when it runs alone, and that solo run must complete.

These meetings run through the production dispatcher and worker task bodies,
not through the outcome harness's direct calls: every tick runs
``dispatcher.service.reconcile_once`` and ``dispatch_once`` on the shared
database, and the worker executes only what ``dispatch_once`` published
(``execute_step``, and the ``advance`` and ``finalize`` task bodies). An
exception that escapes a dispatcher phase is the dispatcher process exiting
(``dispatcher.main`` survives only SQLAlchemyError, mirrored by
``DISPATCHER_SURVIVES``), so the run stops there and B never completes. An
exception that escapes a worker task is recorded and the worker goes on, as
Celery does.

Provider calls take no simulated time, so neither meeting's timing depends on
the other's calls: simulated time passes only while both wait (retry delays,
the owner's reply, leases, deadlines and queued-work republication), and the
clock then jumps to the next such event.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import timedelta, timezone
import os
from pathlib import Path
import shutil
import tempfile
import traceback
from typing import Callable

import httpx
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from . import harness
from .harness import PROVIDERS, STAGE_ORDER, MeetingIds, SimulatedClock, confirm_brief, database_settings, live_configuration, make_database, seed
from .simulation import OWNER_REPLY_SECONDS

#: Both meetings use the outcome suite's footprint-fitting oracle without faults.
MEETING_SCENARIO = "A3_oracle_clean"
A_INDEX = 0
#: Brief indices tried, in order, for a meeting B that completes when it runs alone.
B_CANDIDATES = range(1, 41)
MAX_TICKS = 4000
STALL_SECONDS = 6 * 3600
IDLE_SECONDS = 60
KIND_ORDER = {"advance": 0, "finalize": 1, "execute": 2, "research": 3}
#: What dispatcher.main() survives: it swallows these and tries again on its next iteration, and any other exception
#: ends the process. A fix that changes main()'s policy changes this mirror with it.
DISPATCHER_SURVIVES = (SQLAlchemyError,)


@dataclass
class ChaosContext:
    """What an injection sees: both meetings' identities, the shared database and clock, and a patch helper."""

    a: MeetingIds
    b: MeetingIds
    factory: object
    clock: SimulatedClock
    undo: list = field(default_factory=list)

    def patch(self, target, name: str, value):
        """Replace ``target.name`` for this run only; the runner restores it afterwards. Returns the original."""
        original = getattr(target, name)
        setattr(target, name, value)
        self.undo.append(lambda: setattr(target, name, original))
        return original


@dataclass(frozen=True)
class ChaosScenario:
    name: str
    description: str
    added_by: str
    #: Installs the fault for meeting A on the shared run (None: no fault).
    inject: Callable[[ChaosContext], None] | None = None
    #: (A's outcome in the shared run, A's outcome alone) -> a problem, or None.
    expect_a: Callable[[dict, dict], str | None] | None = None


def same_as_alone(outcome: dict, alone: dict) -> str | None:
    changed = differences(outcome, alone)
    return f"meeting A ended differently from its run alone ({changed})" if changed else None


CHAOS = {scenario.name: scenario for scenario in (
    ChaosScenario("chaos_0_no_fault", "No fault: the control that proves the runner. Both meetings share one database, the dispatcher and the "
                  "worker, and each must end exactly as it ends alone.", "x-tooling-ci-contracts-1", inject=None, expect_a=same_as_alone),
)}


class Router:
    """One transport per provider for every meeting: a call goes to the fake adviser of the meeting whose step is executing."""

    def __init__(self, broken=()):
        self.current = None
        self.broken = set(broken)

    def handler(self, provider):
        def handle(request):
            if self.current is None:
                raise AssertionError("Tier 0 chaos: provider call without a scheduled step")
            label, model = self.current
            if label in self.broken:
                # The break-meeting-b self-test: every call of that meeting fails, so it cannot complete.
                model.current = None
                return httpx.Response(503, json={"error": {"code": 503, "status": "UNAVAILABLE", "message": "Tier 0 chaos self-test: this meeting is broken."}})
            return model.handler(provider)(request)
        return handle


def outcome(factory, ids: MeetingIds, model, errors) -> dict:
    """What one meeting ended with: the comparison key of the chaos suite."""
    from round_robin.database.models import ReportVersion, Run, Step
    with factory() as session:
        run = session.get(Run, ids.run)
        report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == ids.run).order_by(ReportVersion.version.desc()).limit(1))
        versions = session.scalar(select(func.count()).select_from(ReportVersion).where(ReportVersion.run_id == ids.run))
        steps = sorted((step.stage, step.stage_iteration, step.role_slot_id, step.provider, step.status, step.error_code or "")
                       for step in session.scalars(select(Step).where(Step.run_id == ids.run)))
        content = report.content if report else {}
        return {"status": run.status, "stop_reason": run.stop_reason, "recommendation": (content.get("recommendation") or {}).get("option_id"),
                "readiness": content.get("readiness"), "report_versions": int(versions or 0), "steps": [list(step) for step in steps],
                "provider_calls": len(model.log), "worker_errors": list(errors)}


def differences(left: dict, right: dict) -> str:
    keys = [key for key in ("status", "stop_reason", "recommendation", "readiness", "report_versions", "steps", "provider_calls", "worker_errors")
            if left.get(key) != right.get(key)]
    return ", ".join(f"{key}: {left.get(key)!r} vs {right.get(key)!r}" if key not in {"steps", "worker_errors"} else f"{key} differ" for key in keys)


def _aware(value):
    return value if value is None or value.tzinfo else value.replace(tzinfo=timezone.utc)


def _next_event(factory, clock, replies):
    """The next time anything is due: queued work, a published item's republication, a lease, a deadline or an owner reply."""
    from round_robin.database.models import Outbox, Run, Step
    now = clock.now
    times = [due for due in replies.values() if due > now]
    with factory() as session:
        times += [_aware(value) for value in session.scalars(select(Outbox.due_at).where(Outbox.status == "pending"))]
        times += [_aware(value) + timedelta(seconds=15) for value in session.scalars(select(Outbox.published_at).where(Outbox.status == "published", Outbox.published_at.is_not(None)))]
        times += [_aware(value) for value in session.scalars(select(Step.lease_expires_at).where(Step.status.in_(["claimed", "authorized"]), Step.lease_expires_at.is_not(None)))]
        for run in session.scalars(select(Run).where(Run.status == "running", Run.active_started_at.is_not(None))):
            limit = float(run.configuration.get("limits", {}).get("active_seconds", 600))
            times.append(_aware(run.active_started_at) + timedelta(seconds=max(0.0, limit - float(run.active_seconds or 0))))
    later = [value for value in times if value is not None and value > now]
    return min(later) if later else now + timedelta(seconds=IDLE_SECONDS)


def drive(factory, meetings: dict, clock, router, registry) -> dict:
    """Run the dispatcher and the worker until every meeting settles; ``meetings`` maps a label to (ids, model)."""
    from round_robin.database.models import Run, Step
    from round_robin.dispatcher import service as dispatcher
    from round_robin.orchestration.admission import TERMINAL
    from round_robin.worker import tasks
    from .model import Call
    labels = {ids.run: label for label, (ids, _) in meetings.items()}
    published, replies, started = [], {}, clock.now
    stats = {"ticks": 0, "published": Counter(), "worker_errors": {label: [] for label in meetings}, "dispatcher_error": None, "stalled": False,
             "confirmations": Counter(), "dispatcher_database_errors": 0}

    def sender(kind, argument):
        published.append((kind, argument))

    def describe(kind, argument):
        with factory() as session:
            if kind == "execute":
                step = session.get(Step, argument["step_id"])
                return (labels.get(step.run_id, "?"), KIND_ORDER.get(kind, 9), STAGE_ORDER.get(step.stage, 9), step.provider, step.role_slot_id, step.id) if step else ("?", 9, 9, "", "", "")
            return (labels.get(argument, "?"), KIND_ORDER.get(kind, 9), 0, "", "", str(argument))

    def work(kind, argument, label):
        if kind == "execute":
            ids, model = meetings[label]
            with factory() as session:
                step = session.get(Step, argument["step_id"])
                key = (step.provider, step.stage, step.role_slot_id, step.stage_iteration, step.calls)
            model.current = Call(key, clock.now, model.plan(key))
            router.current = (label, model)
            try:
                tasks.execute_step(argument["step_id"], session_factory=factory, adapter_registry=registry, dispatch_generation=argument.get("dispatch_generation", 0))
            finally:
                router.current, model.current = None, None
        elif kind == "advance":
            tasks.advance_task(argument)
        elif kind == "finalize":
            tasks.finalize_task(argument)
        else:
            raise RuntimeError(f"Tier 0 chaos: no worker for {kind} work")

    for _ in range(MAX_TICKS):
        with factory() as session:
            statuses = {label: session.get(Run, ids.run).status for label, (ids, _) in meetings.items()}
        for label, status in statuses.items():
            if status == "awaiting_input" and stats["confirmations"][label] < 2:
                due = replies.setdefault(label, clock.now + timedelta(seconds=OWNER_REPLY_SECONDS))
                if due <= clock.now:
                    del replies[label]
                    stats["confirmations"][label] += 1
                    confirm_brief(factory, meetings[label][0])
        if all(status in TERMINAL or (status == "awaiting_input" and stats["confirmations"][label] >= 2) for label, status in statuses.items()):
            break
        try:
            dispatcher.reconcile_once(session_factory=factory)
            dispatcher.dispatch_once(session_factory=factory, sender=sender)
        except DISPATCHER_SURVIVES:
            stats["dispatcher_database_errors"] += 1
        except Exception as error:  # noqa: BLE001 - as in dispatcher.main(), any other exception ends the dispatcher process
            stats["dispatcher_error"] = f"{type(error).__name__}: {str(error)[:300]}"
            break
        stats["ticks"] += 1
        batch = sorted(((describe(kind, argument), kind, argument) for kind, argument in published), key=lambda item: item[0])
        published.clear()
        for order, kind, argument in batch:
            stats["published"][kind] += 1
            try:
                work(kind, argument, order[0])
            except Exception as error:  # noqa: BLE001 - Celery records a failed task and its worker goes on
                stats["worker_errors"].setdefault(order[0], []).append(f"{kind}: {type(error).__name__}: {str(error)[:200]}")
        if not batch:
            following = _next_event(factory, clock, replies)
            if (following - started).total_seconds() > STALL_SECONDS:
                stats["stalled"] = True
                break
            clock.set(following)
    else:
        stats["stalled"] = True
    stats["simulated_seconds"] = round((clock.now - started).total_seconds(), 1)
    stats["published"] = dict(stats["published"])
    stats["confirmations"] = dict(stats["confirmations"])
    return stats


def run_meetings(labelled: dict, *, directory: Path, inject=None, broken=()) -> dict:
    """Run the meetings ``labelled`` ({label: brief index}) in one database through the dispatcher and worker."""
    from round_robin.providers.http import HTTPProvider
    from round_robin.worker import tasks
    from .briefs import make_brief
    from .model import FakeModel
    from .scenarios import SCENARIOS
    harness.install_process_patches()
    scenario = SCENARIOS[MEETING_SCENARIO]
    clock = SimulatedClock()
    harness._ACTIVE_CLOCK = clock
    engine, factory = make_database(directory)
    original_session = tasks.SessionLocal
    tasks.SessionLocal = factory
    context = None
    try:
        configuration = live_configuration()
        meetings = {}
        for label, index in labelled.items():
            ids = MeetingIds.labelled(label)
            spec = make_brief(scenario.family, index)
            seed(factory, spec, configuration, ids)
            # Each adviser keeps its own call clock: a call takes no time on the shared clock.
            meetings[label] = (ids, FakeModel(spec, scenario, index, SimulatedClock()))
        router = Router(broken)
        registry = {provider: HTTPProvider(provider, configuration, transport=httpx.MockTransport(router.handler(provider)), api_key="tier0-synthetic")
                    for provider in PROVIDERS}
        if inject is not None:
            context = ChaosContext(meetings["a"][0], meetings["b"][0], factory, clock)
            inject(context)
        stats = drive(factory, meetings, clock, router, registry)
        outcomes = {label: outcome(factory, ids, model, stats["worker_errors"].get(label, [])) for label, (ids, model) in meetings.items()}
        from round_robin.database.models import Meeting, Run
        with factory() as session:
            stats["database"] = {**database_settings(factory), "meetings": session.scalar(select(func.count()).select_from(Meeting)),
                                 "runs": session.scalar(select(func.count()).select_from(Run))}
        return {"outcomes": outcomes, "dispatcher": stats}
    finally:
        if context is not None:
            for undo in reversed(context.undo):
                undo()
        tasks.SessionLocal = original_session
        harness._ACTIVE_CLOCK = None
        engine.dispose()


def _scratch(workdir, name):
    return Path(tempfile.mkdtemp(prefix=f"tier0-chaos-{name}-", dir=workdir))


def run_scenario(name: str, *, workdir: Path | None = None, sabotage: str | None = None) -> dict:
    """One chaos scenario: A and B alone, then together with the fault in A. Every exception becomes a failed result."""
    scenario = CHAOS[name]
    broken = ("b",) if sabotage == "break-meeting-b" else ()
    result = {"scenario": name, "description": scenario.description, "added_by": scenario.added_by, "worker_pid": os.getpid(), "problems": []}
    directories = []
    try:
        def alone(label, index):
            directories.append(_scratch(workdir, f"{label}{index}"))
            ran = run_meetings({label: index}, directory=directories[-1])
            return ran["outcomes"][label], ran["dispatcher"]

        a_alone, _ = alone("a", A_INDEX)
        b_index, b_alone = None, None
        for index in B_CANDIDATES:
            candidate, _ = alone("b", index)
            if candidate["status"] == "completed" and candidate["recommendation"] is not None:
                b_index, b_alone = index, candidate
                break
        if b_index is None:
            result["problems"].append(f"no meeting B among briefs {B_CANDIDATES.start}-{B_CANDIDATES.stop - 1} of {MEETING_SCENARIO} completes when it runs alone")
            b_index = B_CANDIDATES.start
            b_alone, _ = alone("b", b_index)
        directories.append(_scratch(workdir, "pair"))
        shared = run_meetings({"a": A_INDEX, "b": b_index}, directory=directories[-1], inject=scenario.inject, broken=broken)
        a_shared, b_shared, stats = shared["outcomes"]["a"], shared["outcomes"]["b"], shared["dispatcher"]
        result.update(meetings={"a": {"brief_index": A_INDEX, "shared": a_shared, "alone": a_alone}, "b": {"brief_index": b_index, "shared": b_shared, "alone": b_alone}},
                      dispatcher=stats)
        if stats["database"]["runs"] != 2 or stats["database"]["meetings"] != 2:
            result["problems"].append(f"the shared database held {stats['database']['runs']} runs, not meetings A and B")
        if stats["dispatcher_error"]:
            result["problems"].append(f"the dispatcher raised {stats['dispatcher_error']} and stopped dispatching every meeting")
        if stats["stalled"]:
            result["problems"].append(f"the meetings never settled ({stats['simulated_seconds']} simulated seconds, {stats['ticks']} dispatcher ticks)")
        if b_shared["status"] != "completed":
            result["problems"].append(f"meeting B did not complete: it ended {b_shared['status']} ({b_shared['stop_reason']})")
        changed = differences(b_shared, b_alone)
        if changed:
            result["problems"].append(f"meeting B ended differently from its run alone ({changed})")
        if b_shared["worker_errors"]:
            result["problems"].append(f"meeting B's worker tasks raised: {b_shared['worker_errors'][:3]}")
        if scenario.expect_a is not None:
            problem = scenario.expect_a(a_shared, a_alone)
            if problem:
                result["problems"].append(problem)
    except Exception as error:  # noqa: BLE001 - a chaos run that cannot finish is a failed scenario, reported plainly
        result["problems"].append(f"the chaos runner raised {type(error).__name__}: {str(error)[:300]}")
        result["trace"] = traceback.format_exc()[-1500:]
    finally:
        for directory in directories:
            shutil.rmtree(directory, ignore_errors=True)
    result["passed"] = not result["problems"]
    return result
