"""Run one synthetic meeting through the production pipeline on a simulated clock.

Production code under test: orchestration.controller.advance_run,
worker.tasks.execute_step, providers.http.HTTPProvider (the real _payload,
_extract, validate_output and _cost paths), the budget ledger, the discussion
ledger and reporting.build_report. Only three things are replaced, as the
in-tree live tests do: the network (httpx.MockTransport), the operator
configuration file check for live mode, and wall-clock time, which advances by
each call's simulated latency. Parallel proposals run as overlapping calls:
each step starts at its own ready time and steps are executed in order of
completion, so the clock seen at every commit only moves forward.

The settings of the simulated world (start time, the owner's reply time, the
latency cap, prices and the owner's spending policy) live in ``simulation.py``
and the answer key's verdict in ``briefs.BriefSpec.judge``; both are part of
the frozen calibration. This module is the mechanics: a change here that moves
an outcome shows up as a gate deviation like any other change.

Each meeting gets a fresh throwaway SQLite database with synchronous=OFF and an
in-memory journal: a meeting commits about forty times and an fsync per commit
dominates on CI runners. The database is deleted afterwards.

Every provider transport is wrapped by a ``WireLog`` that records what the
production adapters actually sent: the instruction text per provider, stage and
attempt kind (pinned by baseline.json "wire_prompts", which ``wire_prompts()``
measures through the real ``HTTPProvider.generate``), and every retry that
resent an identical request body after a non-transient failure. The
controller's correction decision (``correction_required`` and
``_reserve_correction``) is observed through pass-through wrappers, never
replaced, so each wrong pick can be given its cause (``WRONG_PICK_CAUSES``).
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import traceback

import httpx
from sqlalchemy import create_engine, event, func, select, text

from .gate import wire_digest
from .simulation import LATENCY_CAP_SECONDS, OWNER_POLICY, OWNER_REPLY_SECONDS, PRICING, START

PROVIDERS = ("openai", "anthropic", "google")


@dataclass(frozen=True)
class MeetingIds:
    """The saved identities of one meeting; the chaos suite puts two meetings in one database."""

    owner: str = "owner_tier0"
    meeting: str = "meeting_tier0"
    run: str = "run_tier0"
    preflight: str = "preflight_tier0"

    @classmethod
    def labelled(cls, label: str) -> "MeetingIds":
        return cls(f"owner_tier0_{label}", f"meeting_tier0_{label}", f"run_tier0_{label}", f"preflight_tier0_{label}")


DEFAULT_IDS = MeetingIds()
OWNER, MEETING, RUN, PREFLIGHT = DEFAULT_IDS.owner, DEFAULT_IDS.meeting, DEFAULT_IDS.run, DEFAULT_IDS.preflight
MAX_ITERATIONS = 400
STAGE_ORDER = {"intake": 0, "proposal": 1, "synthesis": 2, "audit": 3}
WAIT_STATUSES = {"capacity_wait", "admission_wait", "research_wait", "retry_wait", "already_claimed"}
SQLITE_PRAGMAS = (("synchronous", "OFF"), ("journal_mode", "MEMORY"), ("foreign_keys", "ON"))


class SimulatedClock:
    def __init__(self, start=START):
        self.now = start

    def set(self, value):
        self.now = value

    def set_after(self, start, seconds):
        self.now = start + timedelta(seconds=seconds)

    def advance(self, seconds):
        self.now = self.now + timedelta(seconds=seconds)


_ACTIVE_CLOCK: SimulatedClock | None = None
#: The step whose call is in flight in this process, as (session factory, step id), so that the worker's heartbeat can beat
#: in simulated time (simulated_heartbeat). None between calls.
_ACTIVE_STEP: tuple | None = None
#: Seconds between two beats of the worker's heartbeat (worker/tasks.py _heartbeat).
HEARTBEAT_SECONDS = 10


class _ClockDateTime(datetime):
    """Stands in for ``datetime`` inside round_robin.database.models, the source of every utcnow()."""

    @classmethod
    def now(cls, tz=None):
        if _ACTIVE_CLOCK is None:
            return datetime.now(tz)
        current = _ACTIVE_CLOCK.now
        return current.astimezone(tz) if tz is not None else current.astimezone(timezone.utc).replace(tzinfo=None)


_PATCHED = False
#: The current meeting's correction decisions, in order: (function name, its result). None outside run_meeting.
_ACTIVE_DECISIONS: list | None = None
#: The controller's correction decision: whether the audit asks for a correction, and whether one could be reserved.
OBSERVED_DECISIONS = ("correction_required", "_reserve_correction")


def _observed(name, function):
    """A pass-through that records what the product decided (for each meeting's wrong-pick cause); it changes nothing."""
    def observe(*args, **kwargs):
        value = function(*args, **kwargs)
        if _ACTIVE_DECISIONS is not None:
            _ACTIVE_DECISIONS.append((name, bool(value)))
        return value
    observe.__wrapped__ = function
    return observe


def install_process_patches():
    """Once per process: the simulated clock and the live-mode operator-file bypass the in-tree live tests use,
    plus pass-through observers of the controller's correction decision."""
    global _PATCHED
    if _PATCHED:
        return
    import round_robin.database.models as models
    import round_robin.orchestration.configuration as frozen
    import round_robin.orchestration.controller as controller
    models.datetime = _ClockDateTime
    original = frozen.verify_frozen_configuration

    def verify(run, **kwargs):
        # Live mode normally requires an operator configuration file; Tier 0 has
        # none and never funds a real provider. Simulated runs keep the real check.
        if run.configuration.get("mode") == "live" and run.configuration.get("tier0") is True:
            return None
        return original(run, **kwargs)

    frozen.verify_frozen_configuration = verify
    for name in OBSERVED_DECISIONS:
        # Observed, not replaced: the controller calls both by their module names, and a sabotage applied earlier stays in force.
        setattr(controller, name, _observed(name, getattr(controller, name)))
    _PATCHED = True


def make_database(directory: Path):
    """A throwaway meeting database without fsync; foreign keys on, as production configures SQLite."""
    from sqlalchemy.orm import sessionmaker
    import round_robin.database.claim_models  # noqa: F401 - registers claim_versions on Base before create_all
    import round_robin.database.visual_models  # noqa: F401
    from round_robin.database.models import Base
    engine = create_engine(f"sqlite:///{directory / 'meeting.sqlite'}", connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def pragmas(connection, _record):
        cursor = connection.cursor()
        for name, value in SQLITE_PRAGMAS:
            cursor.execute(f"PRAGMA {name}={value}")
        cursor.close()

    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False, info={"artifact_directory": directory / "artifacts", "durability_control_directory": directory / "control"})
    return engine, factory


def database_settings(factory) -> dict:
    with factory() as session:
        return {"synchronous": session.execute(text("PRAGMA synchronous")).scalar(), "journal_mode": session.execute(text("PRAGMA journal_mode")).scalar(),
                "foreign_keys": session.execute(text("PRAGMA foreign_keys")).scalar()}


def live_configuration() -> dict:
    from round_robin.api.preflight import run_configuration
    from round_robin.configuration import Settings
    configuration = run_configuration(Settings(), "simulated")
    configuration.update(mode="live", funded=True, tier0=True, anthropic_api_version="2026-10-21")
    for provider in ("openai", "anthropic", "google"):
        configuration.setdefault("models", {})[provider] = f"tier0-{provider}-model"
        configuration.setdefault("pricing", {})[provider] = dict(PRICING)
        configuration.setdefault("capabilities", {})[provider] = {"structured_text": True}
    return configuration


def seed(factory, spec, configuration, ids: MeetingIds = DEFAULT_IDS):
    from round_robin.database.models import Meeting, Owner, PreflightRecord, Run, Upload, utcnow
    from round_robin.database.services import canonical_hash, enqueue, lock_policies
    from round_robin.schemas.briefs import DraftBrief
    brief = DraftBrief.model_validate(spec.draft).model_dump(mode="json")
    upload = dict(spec.upload, id=f"{spec.upload['id']}_{ids.run}") if spec.upload and ids != DEFAULT_IDS else spec.upload
    if upload:
        brief = {**brief, "selected_attachment_ids": [upload["id"]]}
        configuration = {**configuration, "input_manifest": [{"id": upload["id"], "sha256": upload["sha256"], "recipients": ["openai", "anthropic", "google"],
                                                              "byte_size": upload["byte_size"]}]}
    with factory() as session, session.begin():
        session.add(Owner(id=ids.owner))
        session.flush()
        session.add(Meeting(id=ids.meeting, owner_id=ids.owner, title=brief["title"]))
        session.flush()
        if upload:
            session.add(Upload(id=upload["id"], meeting_id=ids.meeting, owner_id=ids.owner, status="ready", filename=upload["filename"],
                               media_type=upload["media_type"], canonical_text=upload["canonical_text"], sha256=upload["sha256"],
                               byte_size=upload["byte_size"], recipients=["openai", "anthropic", "google"]))
        session.add(PreflightRecord(id=ids.preflight, meeting_id=ids.meeting, owner_id=ids.owner, draft_revision=brief["revision"], draft_hash=canonical_hash(brief),
                                    configuration_hash=canonical_hash(configuration), payload={}, expires_at=utcnow() + timedelta(minutes=10)))
        session.flush()
        run = Run(id=ids.run, meeting_id=ids.meeting, owner_id=ids.owner, preflight_id=ids.preflight, input_snapshot=brief, configuration=configuration,
                  initial_admission_expires_at=utcnow() + timedelta(minutes=30))
        session.add(run)
        session.flush()
        enqueue(session, run)
    with factory.begin() as session:
        for policy in lock_policies(session, ids.owner):
            policy.spending_locked = False
            policy.limit_usd = OWNER_POLICY["limit_usd"]
            policy.metadata_json = {"daily_usd": OWNER_POLICY["daily_usd"], "monthly_usd": OWNER_POLICY["monthly_usd"]}


def confirm_brief(factory, ids: MeetingIds = DEFAULT_IDS):
    """The owner answers intake questions by confirming the brief unchanged (POST /api/runs/{id}/clarifications)."""
    from round_robin.database.models import Run, utcnow
    from round_robin.database.services import append_event, enqueue, lock_policies
    with factory.begin() as session:
        lock_policies(session, ids.owner)
        run = session.get(Run, ids.run)
        run.configuration = {**run.configuration, "questions": [], "proposed_changes": [], "confirmed_by_command": "tier0-owner"}
        run.version += 1
        run.status, run.stage = "queued", "proposals"
        run.resumption_expires_at = utcnow() + timedelta(minutes=30)
        run.input_expires_at = None
        append_event(session, run, "brief.confirmed", {"revision": run.input_snapshot["revision"]})
        enqueue(session, run)


def _aware(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def drive(factory, registry, model, clock, ids: MeetingIds = DEFAULT_IDS) -> dict:
    """Advance the run and execute its steps in completion order until it settles."""
    global _ACTIVE_STEP
    from round_robin.database.models import Run, Step
    from round_robin.orchestration.admission import TERMINAL, lock_work_run
    from round_robin.orchestration.controller import advance_run
    from round_robin.worker.tasks import execute_step
    from .model import Call
    ready_at, idle, confirmations = {}, 0, 0
    for _ in range(MAX_ITERATIONS):
        with factory() as session:
            status = session.get(Run, ids.run).status
        if status in {"queued", "running"}:
            with factory() as session, session.begin():
                advance_run(session, lock_work_run(session, ids.run))
        with factory() as session:
            run = session.get(Run, ids.run)
            status = run.status
            controls = run.configuration.get("step_dispatch", {})
            pending = [(step.id, step.provider, step.stage, step.role_slot_id, step.stage_iteration, step.calls, (controls.get(step.id) or {}).get("not_before"))
                       for step in session.scalars(select(Step).where(Step.run_id == ids.run, Step.status == "pending"))]
        if status == "awaiting_input" and confirmations < 2:
            confirmations += 1
            clock.advance(OWNER_REPLY_SECONDS)
            confirm_brief(factory, ids)
            continue
        if status in TERMINAL or status == "awaiting_input":
            return {"settled": True, "confirmations": confirmations}
        if not pending:
            idle += 1
            if idle > 60:
                return {"settled": False, "confirmations": confirmations}
            clock.advance(5)
            continue
        candidates = []
        for step_id, provider, stage, role, iteration, calls, not_before in pending:
            start = ready_at.setdefault(step_id, clock.now)
            if not_before:
                start = max(start, _aware(not_before))
            key = (provider, stage, role, iteration, calls)
            plan = model.plan(key)
            candidates.append((start + timedelta(seconds=min(plan.latency, LATENCY_CAP_SECONDS)), STAGE_ORDER.get(stage, 9), role, step_id, start, key, plan))
        candidates.sort(key=lambda item: item[:4])
        _, _, _, step_id, start, key, plan = candidates[0]
        clock.set(start)
        model.current = Call(key, start, plan)
        _ACTIVE_STEP = (factory, step_id)
        try:
            outcome = execute_step(step_id, session_factory=factory, adapter_registry=registry)
        finally:
            _ACTIVE_STEP = None
        called = model.current is None
        model.current = None
        with factory() as session:
            step = session.get(Step, step_id)
            still_pending = step is not None and step.status == "pending"
        if still_pending:
            # A retry becomes ready when its failure was saved; a step that never reached
            # the provider waits a little before the next try.
            ready_at[step_id] = clock.now if called else clock.now + timedelta(seconds=2)
            if not called and outcome.get("status") in WAIT_STATUSES:
                idle += 1
                if idle > 60:
                    return {"settled": False, "confirmations": confirmations}
                clock.set(max(clock.now, ready_at[step_id]))
                continue
        idle = 0
    return {"settled": False, "confirmations": confirmations}


def simulated_heartbeat(started) -> bool:
    """The beat the worker's heartbeat makes while a call is in flight, made in simulated time.

    In production a thread extends the call's 150-second lease every 10 seconds of real time (worker/tasks.py
    _heartbeat), so a call that takes longer than the lease keeps it. Tier 0's calls take no real time, only simulated
    time, so that thread never beats; without this, a call whose simulated latency passed 150 seconds would lose its lease
    and its answer. After any call whose simulated duration reached one heartbeat interval, the product's own beat
    (``_extend_lease``) runs once, at the call's end, with the lease token the step holds. Returns whether it extended.
    """
    if _ACTIVE_STEP is None or _ACTIVE_CLOCK is None or started is None:
        return False
    if (_ACTIVE_CLOCK.now - started).total_seconds() < HEARTBEAT_SECONDS:
        return False
    from round_robin.database.models import Step
    from round_robin.worker import tasks
    factory, step_id = _ACTIVE_STEP
    with factory() as session:
        token = session.scalar(select(Step.lease_owner).where(Step.id == step_id, Step.status == "authorized"))
    # The beat returns True, False, or None for a beat that could not prove authority (worker/tasks.py _extend_lease).
    return bool(token) and tasks._extend_lease(step_id, token, factory) is True


# ----------------------------------------------------------------------------- what the adapters sent
#: Provider outcomes after which resending the same request is correct: the vendor was busy or unreachable.
TRANSIENT_EVENTS = frozenset({"rate_limit", "server_error", "timeout", "down"})
#: Packet fields that change between attempts without changing what the model is asked to do.
VOLATILE_PACKET_FIELDS = frozenset({"repair_diagnostics"})


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def wire_parts(provider: str, body: dict) -> tuple[str, dict]:
    """The instruction text and the decoded packet of one request body, in the provider's wire shape."""
    if provider == "openai":
        return body["instructions"], json.loads(body["input"][0]["content"])
    if provider == "anthropic":
        return body["system"], json.loads(body["messages"][0]["content"])
    return body["systemInstruction"]["parts"][0]["text"], json.loads(body["contents"][0]["parts"][0]["text"])


def _stable(value):
    """A packet without its volatile fields: repair diagnostics and every *_at timestamp."""
    if isinstance(value, dict):
        return {key: _stable(item) for key, item in value.items() if key not in VOLATILE_PACKET_FIELDS and not key.endswith("_at")}
    if isinstance(value, list):
        return [_stable(item) for item in value]
    return value


def stable_body_digest(provider: str, body: dict) -> str:
    """SHA-256 of everything a call sends except volatile packet fields: the provider, model, instructions,
    output cap, reasoning and effort settings, output schema, and the packet itself."""
    _, packet = wire_parts(provider, body)
    if provider == "openai":
        stable = {**body, "input": [{**body["input"][0], "content": _stable(packet)}] + body["input"][1:]}
    elif provider == "anthropic":
        stable = {**body, "messages": [{**body["messages"][0], "content": _stable(packet)}] + body["messages"][1:]}
    else:
        first = body["contents"][0]
        stable = {**body, "contents": [{**first, "parts": [{**first["parts"][0], "text": _stable(packet)}] + first["parts"][1:]}] + body["contents"][1:]}
    return _sha256(_canonical({"provider": provider, "body": stable}))


class WireLog:
    """Wraps each provider transport of one meeting and records what the production adapters sent.

    ``instructions`` maps "provider/stage/first|repair" to the SHA-256 digests of the
    instruction text sent. An *identical-body retry* is a call that repeats a step
    (same stage, role and iteration) with a request body identical, apart from
    volatile packet fields, to an earlier call of that step that failed for a
    non-transient reason: its answer was truncated, refused, or rejected after it
    arrived. Resending after a rate limit, server error, timeout or unavailable
    provider is correct and is not counted. This is the retry the audit showed
    cannot succeed (probes/audit/lenses/real-llm-robustness/probe_truncation_retry.py:
    same instructions, same output cap, no reasoning change; only the repair
    diagnostics differ), and IMPROVEMENT_PLAN 4.3's rule that "the truncation
    ladder never resends an identical body".
    """

    def __init__(self):
        self.instructions: dict[str, set] = {}
        self.calls: list[tuple] = []

    def wrap(self, provider, handler, model):
        def handle(request):
            call = model.current
            body = json.loads(request.content)
            instructions, packet = wire_parts(provider, body)
            kind = "repair" if packet.get("repair") else "first"
            self.instructions.setdefault(f"{provider}/{packet.get('stage')}/{kind}", set()).add(_sha256(instructions))
            digest = stable_body_digest(provider, body)
            logical = (packet.get("stage"), packet.get("role"), call.key[3] if call is not None else None)
            logged = len(model.log)
            try:
                return handler(request)
            finally:
                event = model.log[-1].get("event") if len(model.log) > logged else None
                self.calls.append((logical, provider, digest, event))
                simulated_heartbeat(call.start if call is not None else None)
        return handle

    def identical_body_retries(self) -> tuple[int, dict]:
        failed: dict[tuple, dict] = {}
        count, after = 0, Counter()
        for logical, _provider, digest, event in self.calls:
            earlier = failed.setdefault(logical, {})
            if digest in earlier:
                count += 1
                after[earlier[digest]] += 1
            if event not in TRANSIENT_EVENTS:
                earlier.setdefault(digest, event or "unknown")
        return count, dict(after)

    def summary(self) -> dict:
        count, after = self.identical_body_retries()
        return {"identical_body_retries": count, "identical_body_after": after,
                "instructions_sent": {key: sorted(digests) for key, digests in sorted(self.instructions.items())}}


def wire_prompts() -> dict:
    """The instruction text the production adapters send for every Tier 0 stage, on a first attempt and on a repair.

    Measured through the real ``HTTPProvider.generate`` (gate, payload builder and
    HTTP encoding) against a transport that records each request and refuses it, so
    the footprint and repair sentences written inline in ``_payload`` are covered as
    well as the system prompt and the stage instructions. Returns the digest of the
    whole map, the digest per provider, stage and attempt kind, and the texts by digest.
    The probe requests carry the ROUND_ROBIN_REAL_MODEL_V0 value that the meetings'
    configuration froze, so a flagged measurement probes the prompts its meetings send.
    """
    from round_robin.configuration import run_uses_real_model_v0
    from round_robin.providers.base import OUTPUT_TOKENS, ProviderFailure, ProviderRequest
    from round_robin.providers.http import HTTPProvider
    configuration = live_configuration()
    flagged = run_uses_real_model_v0(configuration)
    sent, texts = {}, {}
    for provider in PROVIDERS:
        captured = []

        def capture(request, captured=captured):
            captured.append(json.loads(request.content))
            return httpx.Response(400, json={"error": {"message": "Tier 0 wire probe: not sent.", "type": "invalid_request_error"}})

        adapter = HTTPProvider(provider, configuration, transport=httpx.MockTransport(capture), api_key="tier0-synthetic")
        for stage in STAGE_ORDER:
            for kind in ("first", "repair"):
                request = ProviderRequest("run_tier0_wire_probe", f"step_tier0_wire_probe_{stage}", stage, "tier0_wire_probe", {}, [], [], frozenset(),
                                          min(1024, OUTPUT_TOKENS.get(stage, 1024)), 30.0, repair=kind == "repair", real_model_v0=flagged)
                captured.clear()
                try:
                    adapter.generate(request)
                except ProviderFailure:
                    pass
                if len(captured) != 1:
                    raise RuntimeError(f"The Tier 0 wire probe expected one {provider} {stage} request, got {len(captured)}")
                text, _ = wire_parts(provider, captured[0])
                digest = _sha256(text)
                texts[digest] = text
                sent.setdefault(provider, {}).setdefault(stage, {})[kind] = digest
    return {"sha256": wire_digest(sent), "sent": sent, "texts": texts}


def unpinned_instructions(instructions_sent: dict, wire: dict) -> list[str]:
    """Keys of a meeting's ``instructions_sent`` whose text is not the probe's text for that provider, stage and kind."""
    problems = []
    for key, digests in instructions_sent.items():
        provider, stage, kind = key.split("/")
        expected = wire["sent"].get(provider, {}).get(stage, {}).get(kind)
        if expected is None or list(digests) != [expected]:
            problems.append(key)
    return problems


def run_meeting(spec, scenario, index, *, workdir: Path | None = None) -> dict:
    """One meeting, start to report. Every exception becomes a recorded outcome, never a hidden one."""
    global _ACTIVE_CLOCK, _ACTIVE_DECISIONS
    install_process_patches()
    from round_robin.providers.http import HTTPProvider
    from .model import FakeModel
    clock = SimulatedClock()
    _ACTIVE_CLOCK = clock
    decisions = _ACTIVE_DECISIONS = []
    directory = Path(tempfile.mkdtemp(prefix="tier0-", dir=workdir))
    engine = None
    try:
        engine, factory = make_database(directory)
        configuration = live_configuration()
        seed(factory, spec, configuration)
        model = FakeModel(spec, scenario, index, clock)
        wire = WireLog()
        registry = {provider: HTTPProvider(provider, configuration, transport=httpx.MockTransport(wire.wrap(provider, model.handler(provider), model)),
                                           api_key="tier0-synthetic")
                    for provider in PROVIDERS}
        driven = drive(factory, registry, model, clock)
        row = collect(factory, spec, model, decisions)
        row.update(wire.summary())
        row.update(settled=driven["settled"], confirmations=driven["confirmations"], db=database_settings(factory))
    except Exception as error:  # noqa: BLE001 - a crash is an outcome the gate measures
        row = {"status": "harness_crash", "stop_reason": type(error).__name__, "crash": f"{type(error).__name__}: {str(error)[:300]}",
               "trace": traceback.format_exc()[-1500:], "recommendation": None, "choice": "crash", "settled": False}
    finally:
        _ACTIVE_CLOCK = None
        _ACTIVE_DECISIONS = None
        if engine is not None:
            engine.dispose()
        shutil.rmtree(directory, ignore_errors=True)
    row.update(scenario=scenario.name, index=index, worker_pid=os.getpid(), options=len(spec.draft["options"]),
               requirements=len(spec.draft["hard_requirements"]) + (1 if spec.draft.get("deadline") else 0), clear_answer=spec.clear_answer)
    return row


#: Why a meeting published a wrong pick: the first of these that applies (``wrong_pick_cause``). Reported per scenario
#: (metrics ``wrong_pick_causes``), never gated: it explains a decision-quality deviation, the gate measures it.
WRONG_PICK_CAUSES = (
    "no successful first audit",
    "the first audit approved it",
    "a negative audit without a correction target",
    "correction refused: a stage had used its call ceiling",
    "correction refused: another limit",
    "the corrected synthesis was unavailable",
    "the corrected synthesis kept a wrong pick",
    "other",
)


def wrong_pick_cause(steps, decisions, limits, recommendation) -> str:
    """The first WRONG_PICK_CAUSES entry that explains a published wrong pick, from the saved steps and the observed correction decisions.

    ``decisions`` is the meeting's (name, result) sequence from the pass-through
    observers: the audit stage asks ``correction_required`` and, only when it is
    true, ``_reserve_correction``. A refused reservation is attributed to the call
    ceiling when a synthesis or audit step of the first round had already made
    ``max_calls_per_step`` calls, which is the first limit ``_reserve_correction`` checks.
    """
    def output(step):
        return (step.result_json or {}).get("output") or {}

    first_audit = next((step for step in steps if step.stage == "audit" and step.stage_iteration == 0 and step.status == "succeeded"), None)
    if first_audit is None:
        return WRONG_PICK_CAUSES[0]
    if output(first_audit).get("audit_passed") is True and not output(first_audit).get("critical_defects"):
        return WRONG_PICK_CAUSES[1]
    asked = [value for name, value in decisions if name == "correction_required"]
    reserved = [value for name, value in decisions if name == "_reserve_correction"]
    if not asked or not asked[0]:
        return WRONG_PICK_CAUSES[2]
    if not reserved or not reserved[0]:
        ceiling = min(2, int(limits.get("max_calls_per_step", 2)))
        used = any(sum(step.calls for step in steps if step.stage == stage and step.stage_iteration == 0) >= ceiling for stage in ("synthesis", "audit"))
        return WRONG_PICK_CAUSES[3] if used else WRONG_PICK_CAUSES[4]
    corrected = [step for step in steps if step.stage == "synthesis" and step.stage_iteration == 1 and step.status == "succeeded"]
    if not corrected:
        return WRONG_PICK_CAUSES[5]
    return WRONG_PICK_CAUSES[6] if output(corrected[-1]).get("recommendation_option_id") == recommendation else WRONG_PICK_CAUSES[7]


def collect(factory, spec, model, decisions=()) -> dict:
    from round_robin.database.models import Attempt, BudgetOperation, Event, ReportVersion, Run, Step
    with factory() as session:
        run = session.get(Run, RUN)
        steps = list(session.scalars(select(Step).where(Step.run_id == RUN).order_by(Step.created_at, Step.id)))
        report_row = session.scalar(select(ReportVersion).where(ReportVersion.run_id == RUN).order_by(ReportVersion.version.desc()).limit(1))
        attempts = session.scalar(select(func.count()).select_from(Attempt).where(Attempt.run_id == RUN))
        retries = [item.payload.get("error_code") for item in session.scalars(select(Event).where(Event.run_id == RUN, Event.event_type == "step.retry_scheduled"))]
        cost = sum((Decimal(item.settled_usd) for item in session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == RUN, BudgetOperation.kind == "model"))
                    if item.settled_usd is not None), Decimal("0"))
        status, stop_reason, iteration, active = run.status, run.stop_reason, int(run.configuration.get("stage_iteration", 0)), float(run.active_seconds or 0)
        limits = dict(run.configuration.get("limits", {}))
        report = report_row.content if report_row else None
    recommendation = ((report or {}).get("recommendation") or {}).get("option_id")
    unresolved = sum(1 for item in (report or {}).get("issues", []) if item.get("severity") in {"material", "critical"} and item.get("status") in {"open", "answered_pending_review"})
    choice = spec.judge(recommendation)
    audits = [(step.stage_iteration, step.status, ((step.result_json or {}).get("output") or {}).get("audit_passed"),
               len(((step.result_json or {}).get("output") or {}).get("critical_defects") or [])) for step in steps if step.stage == "audit"]
    proposals = sorted((step for step in steps if step.stage == "proposal" and step.status == "succeeded" and step.stage_iteration == 0), key=lambda step: step.provider)
    picks = [(step.result_json or {}).get("output", {}).get("recommendation_option_id") for step in proposals]
    failures = Counter(f"{step.stage}:{step.error_code}" for step in steps if step.status in {"failed", "skipped"} and step.error_code)
    first = [record for record in model.log if record["stage"] != "intake" and not record["repair"] and record["call"] == 0 and "footprint" in record]
    # Coverage is defined where the brief has hard requirements to assess.
    first_proposals = [record for record in first if record["stage"] == "proposal" and record["cells_required"] > 0]
    return {
        "status": status, "stop_reason": stop_reason, "recommendation": recommendation, "readiness": (report or {}).get("readiness"), "choice": choice,
        "stage_iteration": iteration, "active_seconds": round(active, 1), "calls": len(model.log), "repair_calls": sum(1 for record in model.log if record["repair"]),
        "attempts": int(attempts or 0), "failures": dict(failures), "retries": dict(Counter(retries)), "unresolved": unresolved,
        "events": dict(Counter(record["event"] for record in model.log)),
        "stage_events": {stage: dict(Counter(record["event"] for record in model.log if record["stage"] == stage)) for stage in ("intake", "proposal", "synthesis", "audit")},
        "first_footprints": [record["footprint"] for record in first], "first_natural_footprints": [record["footprint_natural"] for record in first],
        "first_proposals": len(first_proposals), "full_coverage_first": sum(1 for record in first_proposals if record["cells_kept"] >= record["cells_required"]),
        "fit": [record["fit"] for record in model.log if record.get("fit")],
        "kept_cells": [(record["stage"], record["cells_kept"], record["cells_required"]) for record in model.log if record.get("fit") and record["stage"] in {"proposal", "synthesis", "audit"}],
        "proposal_picks": picks, "single_correct": sum(1 for pick in picks if spec.accepts(pick)), "cost_usd": str(cost),
        # Saved audits as (round, status, audit_passed, critical defects), and why a wrong pick was published.
        "audits": audits, "correction_decisions": [list(item) for item in decisions],
        "wrong_pick_cause": wrong_pick_cause(steps, list(decisions), limits, recommendation) if choice == "wrong" else None,
        "directives": sorted({name for record in model.log for name in record.get("directives", [])}),
        "timeline": [(record["stage"], record["provider"], record["iteration"], record["call"], round((record["start"] - START).total_seconds(), 3), record["latency"], record["event"])
                     for record in model.log],
    }
