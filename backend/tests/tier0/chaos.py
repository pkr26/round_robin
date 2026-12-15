"""The Tier 0 chaos suite: two meetings share one database, chaos hits meeting A, and unrelated meeting B must complete.

IMPROVEMENT_PLAN 5.8 makes a chaos suite part of Tier 0. Later fixes add their
scenarios to ``CHAOS``, each in the change that makes it pass: fix #3
(x-complexity-metrics-1, a report ValueError and a poisoned saved dispatch
state), fix #4 (x-concurrency-durability-1, chaos 7, a worker killed after
authorization, and chaos 9, a pause that lands mid-call), fix #5
(x-budget-admission-2, chaos 2, a purge tombstone), fix #6
(x-docs-eng-failure-ops-2, chaos 3, ENOSPC and EMFILE), fix #17
(x-exports-read-adapters-3, chaos 10, a rule change while saved reports and a queued
meeting exist), fix #18 (x-orchestration-control-8, chaos 10b, a protocol release
while a meeting waits for its owner's answers) and fix #19 (an oversized backup).
A scenario may choose meeting A's brief (``ChaosScenario.a_index``). A scenario injects its fault
into meeting A only (``ChaosContext.patch`` replaces a product function for the
run and checks ``ChaosContext.a`` itself) and may state what A must show. An
operator's recovery runs before a dispatcher tick (``ChaosContext.operator``),
and what an injection observes goes into the scenario's problems
(``ChaosContext.problems``). Meeting B belongs to another owner and waits behind
A for the one admission slot; it must end exactly as it ends when it runs alone,
and that solo run must complete.

These meetings run through the production dispatcher and worker task bodies,
not through the outcome harness's direct calls: every tick runs
``dispatcher.service.reconcile_once`` and ``dispatch_once`` on the shared
database, and the worker executes only what ``dispatch_once`` published
(``execute_step``, and the ``advance`` and ``finalize`` task bodies). Since
fix #3, ``dispatcher.main`` outlives every exception that escapes one of its
phases: a database error passes silently (``DISPATCHER_SILENT``) and any other
is logged, and the next phase and the next iteration go on. The runner mirrors
that, and a logged phase error fails the scenario, because one meeting's fault
must stay inside its own run. An exception that escapes a worker task is
recorded and the worker goes on, as Celery does.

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
#: What dispatcher.main() does with an exception that escapes a phase (dispatcher.service._run_phase): these pass
#: silently and any other is logged, and either way the next phase and iteration go on, so the process never exits.
#: A fix that changes _run_phase's policy changes this mirror with it.
DISPATCHER_SILENT = (SQLAlchemyError,)


@dataclass
class ChaosContext:
    """What an injection sees: both meetings' identities, the shared database and clock, and a patch helper.

    ``operator`` holds an operator's actions, which the runner calls before every dispatcher tick; ``problems`` collects
    what an injection observed going wrong, and fails the scenario; ``after`` holds checks the runner calls once both
    meetings have settled, while the scenario's patches are still in place.
    """

    a: MeetingIds
    b: MeetingIds
    factory: object
    clock: SimulatedClock
    undo: list = field(default_factory=list)
    operator: list = field(default_factory=list)
    problems: list = field(default_factory=list)
    #: Checks the runner calls once both meetings have settled, before it removes the scenario's patches.
    after: list = field(default_factory=list)
    #: The scenario's release (``ChaosScenario.release``), which the injection deploys when its moment comes.
    release: Callable | None = None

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
    #: A new release of the product that the scenario rolls out after meeting A's report is saved, installed with
    #: ``release(patch)``. Meeting B, still queued then, runs entirely under it, so B's solo run does too (chaos 10).
    release: Callable[[Callable], None] | None = None
    #: The brief index of meeting A, when the scenario needs a particular meeting (chaos 10b: one whose intake asks the
    #: owner); A_INDEX otherwise. Meeting B is never the same brief.
    a_index: int | None = None


def same_as_alone(outcome: dict, alone: dict) -> str | None:
    changed = differences(outcome, alone)
    return f"meeting A ended differently from its run alone ({changed})" if changed else None


def report_value_error(context: ChaosContext) -> None:
    """Chaos 1 (fix #3, complexity-metrics-1): meeting A's report fails its publication check every time it is built."""
    from round_robin.orchestration import controller
    real = controller.build_report

    def failing(run, steps, **options):
        if run.id == context.a.run:
            raise ValueError("Tier 0 chaos: meeting A's report fails its publication check")
        return real(run, steps, **options)

    context.patch(controller, "build_report", failing)


def quarantined_with_receipts_kept(outcome: dict, alone: dict) -> str | None:
    """A stops failed with report_publication_blocked and no report, after exactly its solo run's calls and contributions."""
    problems = []
    if (outcome["status"], outcome["stop_reason"], outcome["report_versions"]) != ("failed", "report_publication_blocked", 0):
        problems.append(f"meeting A ended {outcome['status']} ({outcome['stop_reason']}) with {outcome['report_versions']} report(s), "
                        "not failed (report_publication_blocked) without one")
    if outcome["steps"] != alone["steps"] or outcome["provider_calls"] != alone["provider_calls"]:
        problems.append("meeting A's steps or provider calls differ from its run alone, so a paid contribution was lost or repeated")
    if outcome["open_attempts"]:
        problems.append(f"meeting A left {outcome['open_attempts']} attempt(s) authorized with money reserved")
    if outcome["worker_errors"]:
        problems.append(f"meeting A's worker tasks raised: {outcome['worker_errors'][:3]}")
    if outcome["publication_blocked_events"] != 1:
        problems.append(f"meeting A has {outcome['publication_blocked_events']} run.report_publication_blocked diagnostic events, not one")
    return "; ".join(problems) or None


def poisoned_dispatch_state(context: ChaosContext) -> None:
    """Chaos 1b (fix #3, complexity-metrics-1 with its merged persistence-schema-1): once meeting A's proposals are
    queued, A's saved dispatch controls are no longer a mapping, so every read of A's outbox work raises."""
    from round_robin.orchestration import controller
    real = controller._ensure_steps

    def poisoned(session, run):
        steps = real(session, run)
        if run.id == context.a.run and run.stage == "proposals":
            run.configuration = {**run.configuration, "step_dispatch": []}
        return steps

    context.patch(controller, "_ensure_steps", poisoned)


def poisoned_work_never_sent(outcome: dict, alone: dict) -> str | None:
    """A's unreadable work is never sent: A makes no call after its intake and ends on its own, honestly and with its
    report, once its proposal time runs out; it leaves no attempt authorized and no worker error."""
    problems = []
    if (outcome["status"], outcome["stop_reason"], outcome["report_versions"]) != ("failed", "insufficient_independent_proposals", 1):
        problems.append(f"meeting A ended {outcome['status']} ({outcome['stop_reason']}) with {outcome['report_versions']} report(s), "
                        "not failed (insufficient_independent_proposals) with its report")
    if outcome["provider_calls"] != 1 or alone["provider_calls"] <= 1:
        problems.append(f"meeting A made {outcome['provider_calls']} call(s), not only its intake, so work whose saved state cannot be read was sent")
    if any(step[0] == "proposal" and (step[4], step[5]) != ("skipped", "mandatory_finish_cutoff") for step in outcome["steps"]):
        problems.append("one of meeting A's proposals was not skipped at its finish cutoff")
    if outcome["open_attempts"] or outcome["worker_errors"]:
        problems.append(f"meeting A left {outcome['open_attempts']} attempt(s) authorized, worker errors {outcome['worker_errors'][:3]}")
    return "; ".join(problems) or None


#: Each tombstone chaos 2 leaves: (kind, provider, status when the meeting was deleted, conservative price in USD).
TOMBSTONES = (("generation", "openai", "authorized", "0.40"), ("vision", "anthropic", "unknown", "0.10"), ("vision", "google", "unknown", "0.10"))


def purge_tombstone(context: ChaosContext) -> None:
    """Chaos 2 (fix #5, budget-admission-2): with paid visual access on, meeting A's owner deletes another meeting of
    theirs (DELETE /api/meetings/{id}) while its design's image generation is in flight, after a lost image worker had
    left the design's two critiques unknown. The deletion's purge (``visual.service.purge_designs``) keeps each
    unresolved operation as a tombstone without its kind or lease, one for each provider, and keeps its money in the
    ledger. Before the fix these tombstones made text capacity infinite and full, for every owner and for ever."""
    from dataclasses import asdict
    from round_robin.database.models import BudgetOperation, Meeting, utcnow
    from round_robin.database.visual_models import DesignOperation, DesignSession
    from round_robin.visual.iterations import VisualState
    from round_robin.visual.service import purge_designs
    owner, meeting_id, design_id = context.a.owner, f"{context.a.meeting}_design", f"design_{context.a.run}"
    now = utcnow()
    with context.factory.begin() as session:
        session.add(Meeting(id=meeting_id, owner_id=owner, title="Meeting A's owner's design review"))
        session.flush()
        session.add(DesignSession(id=design_id, meeting_id=meeting_id, owner_id=owner, mode="improve", status="active", frozen_brief={},
                                  recipients=list(PROVIDERS), maximum_usd="2", state=asdict(VisualState("improve", "2", now.timestamp()))))
        session.flush()
        for kind, provider, status, bound in TOMBSTONES:
            identity = f"visual_{kind}_{provider}_{context.a.run}"
            # What the image worker saved at authorization; a lost worker's call is reconciled to unknown once its 720 s
            # lease (worker.image_tasks.IMAGE_LEASE_SECONDS) lapses.
            authorized = now if status == "authorized" else now - timedelta(minutes=13)
            payload = {"kind": kind, "status": status, "owner_id": owner, "session_id": design_id, "step_id": f"{kind}:version_1",
                       "fence": 0, "epoch": 1, "bound_usd": bound, "request_hash": "0" * 64, "authorized_at": authorized.isoformat(),
                       "lease_owner": "imagelease_chaos" if status == "authorized" else None,
                       "lease_expires_at": (now + timedelta(seconds=720)).isoformat() if status == "authorized" else None}
            session.add(DesignOperation(id=identity, session_id=design_id, provider=provider, payload=payload))
            session.add(BudgetOperation(id=identity, run_id=design_id, owner_id=owner, kind=f"visual_{kind}", status="reserved" if status == "authorized" else "unknown",
                                        reserved_usd=bound, authorized_at=authorized, metadata_json={"model_call": True, "provider": provider, "session_id": design_id}))
    with context.factory.begin() as session:
        session.get(Meeting, meeting_id).deleted_at = utcnow()
        # Resolved, as a configured artifact directory is: purge refuses a storage path with a linked component (macOS /var).
        purge_designs(session, meeting_id, Path(context.factory.kw["info"]["artifact_directory"]).resolve())
    with context.factory() as session:
        left = [row.payload for row in session.scalars(select(DesignOperation).where(DesignOperation.session_id == design_id))]
    if sorted(payload.get("status") for payload in left) != ["authorized", "unknown", "unknown"] or any("kind" in payload or "lease_expires_at" in payload for payload in left):
        context.problems.append(f"the purge did not leave the three tombstones without kind or lease: {left}")


#: The funding file the chaos operator's ``ops spend-lock --unlock`` applies: the solo runs' own policy (simulation.OWNER_POLICY).
CHAOS_FUNDING = {"versions": ["tier0-chaos-funding"], "caps": {"deployment_daily_usd": "10", "deployment_monthly_usd": "50",
                                                               "owner_daily_usd": "10", "owner_monthly_usd": "50"}}


def operator_command(context: ChaosContext, *argv: str) -> None:
    """Run one operator command (``python -m round_robin.ops ...``) against the shared database, as the operator would.

    The command's settings name the shared database and its artifact and control directories; its funding file is
    CHAOS_FUNDING. A command that does not exit 0 is a problem of the scenario."""
    import contextlib
    from dataclasses import replace
    import io
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from round_robin import ops
    from round_robin.configuration import Settings
    info = context.factory.kw["info"]
    url = str(context.factory.kw["bind"].url)
    settings = replace(Settings(), database_url=url, artifact_directory=Path(info["artifact_directory"]),
                       durability_control_directory=Path(info["durability_control_directory"]))
    originals = {name: getattr(ops, name) for name in ("Settings", "configure_database", "funding_configuration")}
    ops.Settings = lambda: settings
    ops.configure_database = lambda actual: (lambda engine: (engine, sessionmaker(engine, expire_on_commit=False, info=dict(info))))(create_engine(actual))
    ops.funding_configuration = lambda actual: CHAOS_FUNDING
    try:
        with contextlib.redirect_stdout(io.StringIO()) as output:
            status = ops.main(list(argv))
    finally:
        for name, original in originals.items():
            setattr(ops, name, original)
    if status != 0:
        context.problems.append(f"ops {' '.join(argv)} exited {status}: {output.getvalue().strip()[:200]}")


def storage_errors(context: ChaosContext) -> None:
    """Chaos 3 (fix #6, docs-eng-failure-ops-2): two artifact writes fail while meeting A's first proposal is in flight.

    The first fails with EMFILE (the process ran out of file descriptors, which macOS's low default limit makes realistic
    for a local owner): only that write fails, and the deployment's durability gate must stay open. The second fails
    with ENOSPC (a full disk), which trips the gate with its independent marker, so the deployment pauses: nothing may be
    sent, A keeps the paid proposal that was in flight and B stays queued. Each failure reaches the gate through
    ``record_storage_failure``, which every artifact writer calls with the error it met (the export route, the API's
    OSError handler and the image commit). One dispatcher tick later the operator runs ``ops storage-check --clear``,
    and only on the tick after that ``ops spend-lock --unlock``, so one whole tick runs under the gate's own spending lock,
    which must still pause A rather than fail it."""
    import errno
    from round_robin.database.services import lock_policies
    from round_robin.operations.durability import marker_pending, record_storage_failure
    from round_robin.providers.http import HTTPProvider
    info = context.factory.kw["info"]
    artifacts, control = Path(info["artifact_directory"]), Path(info["durability_control_directory"])
    real, state = HTTPProvider.generate, {"fired": False, "paused": False, "ticks": 0}

    def write_fails(code: int) -> bool:
        return record_storage_failure(context.factory, OSError(code, os.strerror(code)), artifact_directory=artifacts, control_directory=control)

    def deployment_flags() -> tuple:
        with context.factory.begin() as session:
            deployment, _ = lock_policies(session, "owner_operator")
            data = deployment.metadata_json
            return bool(data.get("durability_compromised")), bool(data.get("dispatch_locked")), deployment.spending_locked

    def generate(self, request):
        if state["paused"] and state["ticks"] < 3:
            context.problems.append(f"a {request.stage} call was sent while the deployment was paused")
        result = real(self, request)
        if request.run_id == context.a.run and request.stage == "proposal" and not state["fired"]:
            state["fired"] = True
            if write_fails(errno.EMFILE) or marker_pending(artifacts, control_directory=control) or deployment_flags() != (False, False, False):
                context.problems.append(f"an EMFILE artifact write tripped the durability gate: {deployment_flags()}")
            if not write_fails(errno.ENOSPC) or not marker_pending(artifacts, control_directory=control) or deployment_flags() != (True, True, True):
                context.problems.append(f"an ENOSPC artifact write did not trip the durability gate: {deployment_flags()}")
            state["paused"] = True
        return result

    def operator():
        if not state["paused"]:
            return
        state["ticks"] += 1
        if state["ticks"] == 2:
            operator_command(context, "storage-check", "--clear")
        elif state["ticks"] == 3:
            operator_command(context, "spend-lock", "--unlock", "--owner", context.a.owner)

    context.patch(HTTPProvider, "generate", generate)
    context.operator.append(operator)


class WorkerKilled(SystemExit):
    """A worker process killed outright (SIGKILL): execute_step lets SystemExit through, so no receipt is written."""


def worker_killed_after_authorization(context: ChaosContext) -> None:
    """Chaos 7 (fix #4, concurrency-durability-1): the worker running meeting A's first proposal dies after the call was
    authorized and sent, before its receipt. Celery then delivers the unacknowledged task again (acks_late), and the
    redelivery must not send it again."""
    from round_robin.database.models import Step
    from round_robin.worker import tasks
    real, killed = tasks.execute_step, []

    class KilledAfterSend:
        """The adviser answers, but the worker dies before it can save the answer."""

        def __init__(self, adapter):
            self.adapter = adapter

        def __getattr__(self, name):
            return getattr(self.adapter, name)

        def generate(self, request):
            self.adapter.generate(request)
            raise WorkerKilled(137)

    def execute_step(step_id, **options):
        with context.factory() as session:
            step = session.get(Step, step_id)
            target = bool(step is not None and step.run_id == context.a.run and step.stage == "proposal" and not killed)
        if not target:
            return real(step_id, **options)
        killed.append(step_id)
        try:
            real(step_id, **{**options, "adapter_registry": {name: KilledAfterSend(adapter) for name, adapter in options["adapter_registry"].items()}})
        except WorkerKilled:
            pass
        redelivered = real(step_id, **options)
        if redelivered.get("status") != "already_claimed":
            context.problems.append(f"the killed worker's redelivered task returned {redelivered.get('status')}, not already_claimed")
        return redelivered

    context.patch(tasks, "execute_step", execute_step)


def lost_call_settled(outcome: dict, alone: dict) -> str | None:
    """A's killed proposal fails with worker_lost_after_authorization once its lease lapses, its call's outcome stays
    visibly unknown, it is never sent again, and A ends on its own with its report."""
    problems = []
    lost = [step for step in outcome["steps"] if (step[4], step[5]) == ("failed", "worker_lost_after_authorization")]
    if len(lost) != 1 or lost[0][0] != "proposal":
        problems.append(f"meeting A's killed proposal was not settled as worker_lost_after_authorization: {lost}")
    if outcome["status"] not in {"completed", "completed_with_limitations"} or outcome["report_versions"] != 1:
        problems.append(f"meeting A ended {outcome['status']} ({outcome['stop_reason']}) with {outcome['report_versions']} report(s)")
    if outcome["open_attempts"] or outcome["unknown_attempts"] != 1:
        problems.append(f"meeting A left {outcome['open_attempts']} attempt(s) authorized and {outcome['unknown_attempts']} unknown, "
                        "not the lost call's one unknown outcome")
    if outcome["repeated_calls"] or outcome["provider_calls"] != alone["provider_calls"]:
        problems.append(f"meeting A sent {outcome['repeated_calls']} call(s) again and made {outcome['provider_calls']} call(s), "
                        f"not its solo run's {alone['provider_calls']}")
    if outcome["worker_errors"]:
        problems.append(f"meeting A's worker tasks raised: {outcome['worker_errors'][:3]}")
    return "; ".join(problems) or None


def pause_lands_mid_call(context: ChaosContext) -> None:
    """Chaos 9 (fix #4, concurrency-durability-1): while meeting A's first proposal is in flight, artifact storage fails
    and the durability marker cannot be written, so only the database pause is recorded (dispatch_locked, with spending
    locked). Before the next dispatcher tick the operator recovers storage: ops storage-check --clear, then ops spend-lock
    --unlock. No call may be sent while the deployment is paused."""
    from round_robin.database.services import lock_policies
    from round_robin.operations.durability import mark_failure, storage_check
    from round_robin.providers.http import HTTPProvider
    info = context.factory.kw["info"]
    artifacts, control = Path(info["artifact_directory"]), Path(info["durability_control_directory"])
    blocked = artifacts.parent / "not-a-directory"
    blocked.write_text("a regular file, so the marker directory beneath it cannot be created")
    real, state = HTTPProvider.generate, {"paused": False, "cleared": False}

    def generate(self, request):
        if state["paused"] and not state["cleared"]:
            context.problems.append(f"a {request.stage} call was sent while the deployment was paused")
        result = real(self, request)
        if request.run_id == context.a.run and request.stage == "proposal" and not state["paused"]:
            state["paused"] = True
            mark_failure(context.factory, "artifact_storage_failed", artifact_directory=artifacts, control_directory=blocked / "control")
        return result

    def operator():
        if state["paused"] and not state["cleared"]:
            state["cleared"] = True
            storage_check(context.factory, artifacts, clear=True, control_directory=control)
            with context.factory.begin() as session:
                deployment, _ = lock_policies(session, "owner_operator")
                deployment.spending_locked = False

    context.patch(HTTPProvider, "generate", generate)
    context.operator.append(operator)


def paused_and_resumed(outcome: dict, alone: dict) -> str | None:
    """A keeps the proposal that was in flight when the pause landed, resumes once the gate is cleared and ends exactly as
    it ends alone: the same steps, calls and recommendation, and no call sent twice."""
    problems = [same_as_alone(outcome, alone)]
    if outcome["repeated_calls"] or outcome["open_attempts"]:
        problems.append(f"meeting A sent {outcome['repeated_calls']} call(s) again and left {outcome['open_attempts']} attempt(s) authorized")
    return "; ".join(problem for problem in problems if problem) or None


def release_n_plus_1(patch) -> None:
    """Chaos 10's release: the audit kit's rule changes (backend/tests/golden/reports/golden_support.py), a stricter
    readiness rule, an extra objection opening and the status quo treated as a baseline, all at once."""
    from backend.tests.golden.reports.golden_support import policy_drift
    policy_drift(patch, "release_n_plus_1")


def rule_change_while_reports_are_saved(context: ChaosContext) -> None:
    """Chaos 10 (fix #17, x-exports-read-adapters-3): once meeting A's report is saved, and while meeting B is still queued,
    the operator deploys a release that changes three decision rules. A's saved report must read back, and export, exactly
    as before on every tick after that, and B, which then runs entirely under the release, must publish a report that
    reads back too. Before the fix every read of A's report failed once the release was in."""
    from round_robin.database.models import ReportVersion
    from round_robin.reports.exports import render_saved_report
    from round_robin.reports.read_adapters import UnreadableReport, read_runtime_report
    state = {"released": False, "saved": None, "noted": set()}

    def note(problem):
        if problem not in state["noted"]:
            state["noted"].add(problem)
            context.problems.append(problem)

    def read(run_id):
        with context.factory() as session:
            row = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id).order_by(ReportVersion.version.desc()).limit(1))
            if row is None:
                return None
            report = read_runtime_report(session, row)
        return report, render_saved_report(report, "json", title="Meeting A")[0], render_saved_report(report, "markdown", title="Meeting A")[0]

    def check_a():
        try:
            if read(context.a.run) != state["saved"]:
                note("meeting A's saved report reads or exports differently after the rule change")
        except UnreadableReport as error:
            note(f"meeting A's saved report became unreadable after the rule change ({error})")

    def operator():
        if not state["released"]:
            saved = read(context.a.run)
            if saved is None:
                return
            state["saved"] = saved
            context.release(context.patch)
            state["released"] = True
        check_a()

    def after():
        if not state["released"]:
            note("the release was never deployed: meeting A saved no report")
            return
        check_a()
        try:
            if read(context.b.run) is None:
                note("meeting B saved no report under the release")
        except UnreadableReport as error:
            note(f"meeting B's report, published under the release, cannot be read ({error})")

    context.operator.append(operator)
    context.after.append(after)


#: Chaos 10b's meeting A: the first brief of MEETING_SCENARIO whose intake asks the owner to confirm the brief, so the
#: meeting waits for the owner's answers (awaiting_input) before its proposals.
AWAITING_A_INDEX = 3
#: The protocol version chaos 10b releases.
RELEASED_PROTOCOL = "tier0-release-n-plus-1"


def release_protocol_n_plus_1(patch) -> None:
    """Chaos 10b's release (fix #18, x-orchestration-control-8): a new protocol version, made current, whose
    experiment-only bounded_debate profile needs three proposals and whose opening rules open one more obligation for
    every contribution and make adviser dissent material (backend/tests/protocol_releases.py). Every released version
    stays as it was."""
    from backend.tests.protocol_releases import deploy_protocol_release
    deploy_protocol_release(patch, version=RELEASED_PROTOCOL, openings=True)


def protocol_release_while_a_awaits_input(context: ChaosContext) -> None:
    """Chaos 10b (fix #18, x-orchestration-control-8): while meeting A waits for its owner's answers, the operator deploys
    a protocol release that changes the opening rules. A, answered afterwards, must finish under the version it pinned,
    exactly as it ends alone, with every obligation it opened under its own rules and a report that reads back; B,
    queued or running then, must end as alone. Before the fix A failed with discussion_policy_incompatible (any edit of
    the single POLICY dict) or, once its rules changed, discussion_integrity_failed."""
    from round_robin.database.models import ReportVersion, Run
    from round_robin.orchestration import protocol
    from round_robin.reports.read_adapters import UnreadableReport, read_runtime_report
    state = {"released": False}

    def operator():
        if state["released"]:
            return
        with context.factory() as session:
            run = session.get(Run, context.a.run)
            if run.status != "awaiting_input":
                return
            state["pinned"] = (run.configuration.get("discussion_policy") or {}).get("version")
        context.release(context.patch)
        state["released"] = True

    def after():
        if not state["released"]:
            context.problems.append("the release was never deployed: meeting A never waited for its owner's answers")
            return
        # Before the registry the release edits the single POLICY in place, so there is no current version to compare.
        current = getattr(protocol, "CURRENT_POLICY_VERSION", RELEASED_PROTOCOL)
        if current != RELEASED_PROTOCOL or state["pinned"] == RELEASED_PROTOCOL:
            context.problems.append(f"the release did not leave meeting A on another version than the current one ({state['pinned']})")
        with context.factory() as session:
            row = session.scalar(select(ReportVersion).where(ReportVersion.run_id == context.a.run).order_by(ReportVersion.version.desc()).limit(1))
            if row is None:
                context.problems.append("meeting A saved no report after the release")
                return
            try:
                read_runtime_report(session, row)
            except UnreadableReport as error:
                context.problems.append(f"meeting A's report, published after the release, cannot be read ({error})")

    context.operator.append(operator)
    context.after.append(after)


def finished_under_its_pinned_version(outcome: dict, alone: dict) -> str | None:
    """A ends exactly as it ends alone, and opened exactly the obligations it opens alone."""
    problems = [same_as_alone(outcome, alone)]
    if outcome["obligations"] != alone["obligations"]:
        problems.append(f"meeting A's report holds {outcome['obligations']} obligations, not its solo run's {alone['obligations']}")
    return "; ".join(problem for problem in problems if problem) or None


CHAOS = {scenario.name: scenario for scenario in (
    ChaosScenario("chaos_0_no_fault", "No fault: the control that proves the runner. Both meetings share one database, the dispatcher and the "
                  "worker, and each must end exactly as it ends alone.", "x-tooling-ci-contracts-1", inject=None, expect_a=same_as_alone),
    ChaosScenario("chaos_1_report_value_error", "Meeting A's report fails its publication check with a ValueError every time it is built. Only A "
                  "stops, failed (report_publication_blocked) with its paid contributions and receipts kept, and B completes.",
                  "x-complexity-metrics-1", inject=report_value_error, expect_a=quarantined_with_receipts_kept),
    ChaosScenario("chaos_1b_poisoned_dispatch_state", "Once meeting A's proposals are queued, its saved dispatch controls are no longer a "
                  "mapping, so every read of A's outbox work raises. The dispatcher never stops: A's work waits and is never sent, A ends "
                  "on its own (failed, insufficient_independent_proposals) after only its intake, and B completes.",
                  "x-complexity-metrics-1", inject=poisoned_dispatch_state, expect_a=poisoned_work_never_sent),
    ChaosScenario("chaos_2_purge_tombstone", "Meeting A's owner deletes another meeting while its design's image generation is in "
                  "flight, after a lost image worker left both of its critiques unknown, so purge leaves three tombstones without a kind "
                  "or lease, one for each provider, with their money still in the ledger. Text admission never reads them: A ends exactly "
                  "as alone, and B completes.", "x-budget-admission-2", inject=purge_tombstone, expect_a=same_as_alone),
    ChaosScenario("chaos_3_storage_errors", "While meeting A's first proposal is in flight, one artifact write fails with EMFILE, "
                  "which fails only that write, and another with ENOSPC, which trips the durability gate with its marker, so the "
                  "deployment pauses. A keeps the paid proposal, nothing is sent while paused (one tick under the marker and one "
                  "more under the gate's own spending lock, between ops storage-check --clear and ops spend-lock --unlock), and "
                  "A then resumes and ends exactly as alone. B completes.", "x-docs-eng-failure-ops-2", inject=storage_errors,
                  expect_a=paused_and_resumed),
    ChaosScenario("chaos_7_worker_killed_after_authorization", "The worker running meeting A's first proposal is killed after the call "
                  "was authorized and sent, before its receipt, and Celery delivers the task again. The redelivery sends nothing; once the "
                  "150-second lease lapses the proposal fails with worker_lost_after_authorization, its outcome stays unknown, A ends on its "
                  "own with its report, and B completes.", "x-concurrency-durability-1", inject=worker_killed_after_authorization,
                  expect_a=lost_call_settled),
    ChaosScenario("chaos_9_pause_lands_mid_call", "While meeting A's first proposal is in flight, storage fails and the durability marker "
                  "cannot be written, so the deployment is paused. A keeps the paid proposal, nothing is sent while paused, and once the "
                  "operator clears the gate and unlocks spending A resumes and ends exactly as alone. B completes.",
                  "x-concurrency-durability-1", inject=pause_lands_mid_call, expect_a=paused_and_resumed),
    ChaosScenario("chaos_10_rule_change_with_saved_reports", "Once meeting A's report is saved, and while meeting B is still "
                  "queued, a release changes three decision rules (a stricter readiness rule, an extra objection opening and the "
                  "status quo as a baseline). A's saved report reads and exports exactly as before on every later tick, and B runs "
                  "entirely under the release, exactly as it runs alone under it, and its report reads back.",
                  "x-exports-read-adapters-3", inject=rule_change_while_reports_are_saved, expect_a=same_as_alone, release=release_n_plus_1),
    ChaosScenario("chaos_10b_protocol_release_while_a_meeting_awaits_input", "While meeting A waits for its owner's answers, a "
                  "protocol release makes a new version current: an edited experiment-only profile and opening rules that open one "
                  "more obligation for every contribution. A, answered afterwards, finishes under the version it pinned, exactly as "
                  "it ends alone, with its own obligations and a readable report; B, queued or running then, ends as alone.",
                  "x-orchestration-control-8", inject=protocol_release_while_a_awaits_input, expect_a=finished_under_its_pinned_version,
                  release=release_protocol_n_plus_1, a_index=AWAITING_A_INDEX),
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
    """What one meeting ended with: the comparison key of the chaos suite (``differences``), plus what a scenario may check."""
    from round_robin.database.models import Attempt, Event, ReportVersion, Run, Step
    with factory() as session:
        run = session.get(Run, ids.run)
        report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == ids.run).order_by(ReportVersion.version.desc()).limit(1))
        versions = session.scalar(select(func.count()).select_from(ReportVersion).where(ReportVersion.run_id == ids.run))
        steps = sorted((step.stage, step.stage_iteration, step.role_slot_id, step.provider, step.status, step.error_code or "")
                       for step in session.scalars(select(Step).where(Step.run_id == ids.run)))
        content = report.content if report else {}
        open_attempts = session.scalar(select(func.count()).select_from(Attempt).where(Attempt.run_id == ids.run, Attempt.status == "authorized"))
        unknown_attempts = session.scalar(select(func.count()).select_from(Attempt).where(Attempt.run_id == ids.run, Attempt.status == "unknown"))
        blocked = session.scalar(select(func.count()).select_from(Event).where(Event.run_id == ids.run, Event.event_type == "run.report_publication_blocked"))
    # A call is sent again when the same role of the same stage and round reaches the adviser twice.
    keys = [(record["provider"], record["stage"], record["role"], record["iteration"]) for record in model.log]
    return {"status": run.status, "stop_reason": run.stop_reason, "recommendation": (content.get("recommendation") or {}).get("option_id"),
            "readiness": content.get("readiness"), "report_versions": int(versions or 0), "steps": [list(step) for step in steps],
            "obligations": len(content.get("issues", [])), "provider_calls": len(model.log), "worker_errors": list(errors),
            "open_attempts": int(open_attempts or 0), "unknown_attempts": int(unknown_attempts or 0),
            "repeated_calls": len(keys) - len(set(keys)), "publication_blocked_events": int(blocked or 0)}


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


def drive(factory, meetings: dict, clock, router, registry, operator=()) -> dict:
    """Run the dispatcher and the worker until every meeting settles; ``meetings`` maps a label to (ids, model).

    ``operator`` holds an operator's actions, called before every dispatcher tick."""
    from round_robin.database.models import Run, Step
    from round_robin.dispatcher import service as dispatcher
    from round_robin.orchestration.admission import TERMINAL
    from round_robin.worker import tasks
    from .model import Call
    labels = {ids.run: label for label, (ids, _) in meetings.items()}
    published, replies, started = [], {}, clock.now
    stats = {"ticks": 0, "published": Counter(), "worker_errors": {label: [] for label in meetings}, "dispatcher_error": None, "stalled": False,
             "confirmations": Counter(), "dispatcher_database_errors": 0, "dispatcher_phase_errors": 0}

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
        for action in operator:
            action()
        for phase, dispatcher_phase in (("reconcile", lambda: dispatcher.reconcile_once(session_factory=factory)),
                                        ("dispatch", lambda: dispatcher.dispatch_once(session_factory=factory, sender=sender))):
            try:
                dispatcher_phase()
            except DISPATCHER_SILENT:
                stats["dispatcher_database_errors"] += 1
            except Exception as error:  # noqa: BLE001 - as in dispatcher.main(): logged, and the next phase and iteration go on
                stats["dispatcher_phase_errors"] += 1
                stats["dispatcher_error"] = stats["dispatcher_error"] or f"{phase}: {type(error).__name__}: {str(error)[:300]}"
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


def run_meetings(labelled: dict, *, directory: Path, inject=None, broken=(), release=None) -> dict:
    """Run the meetings ``labelled`` ({label: brief index}) in one database through the dispatcher and worker.

    ``release`` is installed from the start when there is no injection (a solo run under the scenario's release); with an
    injection, the injection decides when to deploy it (``ChaosContext.release``)."""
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
            context = ChaosContext(meetings["a"][0], meetings["b"][0], factory, clock, release=release)
            inject(context)
        elif release is not None:
            only = next(iter(meetings.values()))[0]
            context = ChaosContext(only, only, factory, clock)
            release(context.patch)
        stats = drive(factory, meetings, clock, router, registry, operator=context.operator if context is not None else ())
        for check in context.after if context is not None else ():
            check()
        outcomes = {label: outcome(factory, ids, model, stats["worker_errors"].get(label, [])) for label, (ids, model) in meetings.items()}
        from round_robin.database.models import Meeting, Run
        with factory() as session:
            # Live meetings only: a scenario's fault may be a meeting its owner deleted (chaos 2).
            stats["database"] = {**database_settings(factory), "meetings": session.scalar(select(func.count()).select_from(Meeting).where(Meeting.deleted_at.is_(None))),
                                 "runs": session.scalar(select(func.count()).select_from(Run))}
        return {"outcomes": outcomes, "dispatcher": stats, "observed": list(context.problems) if context is not None else []}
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
            # Meeting B runs entirely under the scenario's release, if it has one, so its solo run does too.
            ran = run_meetings({label: index}, directory=directories[-1], release=scenario.release if label == "b" else None)
            return ran["outcomes"][label], ran["dispatcher"]

        a_index = A_INDEX if scenario.a_index is None else scenario.a_index
        a_alone, _ = alone("a", a_index)
        b_index, b_alone = None, None
        for index in B_CANDIDATES:
            if index == a_index:
                continue
            candidate, _ = alone("b", index)
            if candidate["status"] == "completed" and candidate["recommendation"] is not None:
                b_index, b_alone = index, candidate
                break
        if b_index is None:
            result["problems"].append(f"no meeting B among briefs {B_CANDIDATES.start}-{B_CANDIDATES.stop - 1} of {MEETING_SCENARIO} completes when it runs alone")
            b_index = B_CANDIDATES.start
            b_alone, _ = alone("b", b_index)
        directories.append(_scratch(workdir, "pair"))
        shared = run_meetings({"a": a_index, "b": b_index}, directory=directories[-1], inject=scenario.inject, broken=broken, release=scenario.release)
        a_shared, b_shared, stats = shared["outcomes"]["a"], shared["outcomes"]["b"], shared["dispatcher"]
        result.update(meetings={"a": {"brief_index": a_index, "shared": a_shared, "alone": a_alone}, "b": {"brief_index": b_index, "shared": b_shared, "alone": b_alone}},
                      dispatcher=stats)
        result["problems"].extend(shared["observed"])
        if stats["database"]["runs"] != 2 or stats["database"]["meetings"] != 2:
            result["problems"].append(f"the shared database held {stats['database']['runs']} runs, not meetings A and B")
        if stats["dispatcher_error"]:
            result["problems"].append(f"a dispatcher phase raised {stats['dispatcher_phase_errors']} time(s), first {stats['dispatcher_error']}; "
                                      "one meeting's fault must stay inside its own run")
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
