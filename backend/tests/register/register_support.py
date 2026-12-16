"""Arrangement shared by the register's strict checks.

Everything stays offline: a private SQLite database, in-process advisers and the
real controller, worker, dispatcher and report builder. Nothing here asserts a
finding; each check states its corrected behaviour with assert_corrected.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import functools
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace
from typing import Callable

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

import audit_register
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Base, Event, Meeting, Owner, PreflightRecord, ReportVersion, Run, Step, utcnow
from round_robin.database.services import enqueue, lock_policies
from round_robin.fixtures import sample_brief
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run, fence_unreadable_saved_state, finalize_cancelled_safely, finalize_run
from round_robin.orchestration.saved_state import SavedStateUnreadable
from round_robin.providers.base import ProviderFailure, ProviderOutput, ProviderResult, validate_output
from round_robin.providers.simulated import SimulatedProvider
from round_robin.schemas.briefs import DraftBrief
from round_robin.worker.tasks import execute_step


PROVIDERS = ("openai", "anthropic", "google")
OWNER = "owner_test"
FAR_DEADLINE = "2099-12-15"


def meeting_brief() -> DraftBrief:
    """The suite's sample brief with a deadline that never passes, so checks do not age."""
    return DraftBrief.model_validate({**sample_brief().model_dump(mode="json"), "deadline": FAR_DEADLINE})


def make_factory(directory: Path):
    # Register every table on Base before create_all, whatever the test imported first: the operator's storage check
    # and backup read the claim and visual tables too.
    import round_robin.database.claim_models  # noqa: F401
    import round_robin.database.visual_models  # noqa: F401
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{directory / 'register.sqlite'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    factory.configure(info={"artifact_directory": directory / "artifacts", "durability_control_directory": directory / "control"})
    return factory


@pytest.fixture
def factory(tmp_path):
    made = make_factory(tmp_path / "db")
    yield made
    made.kw["bind"].dispose()


def seed(factory, *, brief: DraftBrief | None = None, suffix: str = "one", owner: str = OWNER, config: dict | None = None) -> str:
    """Create a queued run exactly as an accepted Start command leaves it."""
    brief = brief or meeting_brief()
    with factory() as session, session.begin():
        if session.get(Owner, owner) is None:
            session.add(Owner(id=owner))
            session.flush()
        meeting_id, run_id, preflight_id = f"meeting_{suffix}", f"run_{suffix}", f"preflight_{suffix}"
        session.add(Meeting(id=meeting_id, owner_id=owner, title=brief.title))
        session.flush()
        session.add(PreflightRecord(id=preflight_id, meeting_id=meeting_id, owner_id=owner, draft_revision=brief.revision,
                                    draft_hash="a" * 64, configuration_hash="b" * 64, payload={},
                                    expires_at=utcnow() + timedelta(minutes=10)))
        session.flush()
        run = Run(id=run_id, meeting_id=meeting_id, owner_id=owner, preflight_id=preflight_id,
                  input_snapshot=brief.model_dump(mode="json"), configuration=config or run_configuration(Settings(), "simulated"),
                  initial_admission_expires_at=utcnow() + timedelta(minutes=30))
        session.add(run)
        session.flush()
        enqueue(session, run)
    return run_id


def elapse_retry_wait(factory, step_id: str) -> None:
    """Advance a saved retry timer; execution itself never bypasses it."""
    with factory.begin() as session:
        step = session.get(Step, step_id)
        run = session.get(Run, step.run_id)
        controls = dict(run.configuration.get("step_dispatch", {}))
        if step_id in controls and controls[step_id].get("not_before"):
            controls[step_id] = {**controls[step_id], "not_before": (utcnow() - timedelta(seconds=1)).isoformat()}
            run.configuration = {**run.configuration, "step_dispatch": controls}


def drain(factory, registry=None, ceiling: int = 60) -> None:
    """Advance every run and execute every pending step until nothing is left."""
    for _ in range(ceiling):
        with factory() as session:
            pending = list(session.scalars(select(Step.id).where(Step.status == "pending")))
            run_ids = list(session.scalars(select(Run.id).where(Run.status.in_(["queued", "running"]))))
        for run_id in run_ids:
            with factory() as session, session.begin():
                advance_run(session, lock_work_run(session, run_id))
        for step_id in pending:
            elapse_retry_wait(factory, step_id)
            execute_step(step_id, session_factory=factory, adapter_registry=registry)
        if not pending and not run_ids:
            return
    raise AssertionError("workflow did not settle within the bounded drain")


def live_configuration(**updates) -> dict:
    configuration = run_configuration(Settings(), "simulated")
    configuration.update(mode="live", funded=True, **updates)
    return configuration


def fund(factory, owner: str = OWNER, *, limit: str = "10") -> None:
    with factory.begin() as session:
        for policy in lock_policies(session, owner):
            policy.spending_locked = False
            policy.limit_usd = limit
            policy.metadata_json = {"daily_usd": limit, "monthly_usd": "50"}


def allow_live_configuration(monkeypatch) -> None:
    """Skip only the operator provider-file check for live runs, as the suite's live tests do."""
    from round_robin.orchestration import configuration

    real = configuration.verify_frozen_configuration
    monkeypatch.setattr(configuration, "verify_frozen_configuration",
                        lambda run, **kwargs: None if run.configuration.get("mode") == "live" else real(run, **kwargs))


Script = Callable[[str, object], object]


class ScriptedAdviser(SimulatedProvider):
    """A live, non-simulated adviser whose answer to each stage is scripted.

    The script receives (provider, request, n), where n counts this adviser's
    calls for the stage, and returns field updates for a minimal valid answer,
    None for that minimal answer, or an exception to raise. Every answer passes
    the real validate_output before it is returned.
    """

    def __init__(self, provider: str, script: Script, *, cost: Decimal = Decimal("0.01")):
        super().__init__(provider)
        self.script, self.cost, self.requests, self.counts = script, cost, [], Counter()

    def conservative_bound(self, request):
        request.packet()
        return Decimal("0.10")

    def generate(self, request):
        request.packet()
        self.calls += 1
        self.requests.append(request)
        self.counts[request.stage] += 1
        body = {"summary": f"{request.stage} answer from {self.provider}.", "recommendation_option_id": None,
                "reference_ids": [], "questions": [], "assumptions": [], "constraints": [],
                "audit_passed": True if request.stage == "audit" else None, "critical_defects": [], "dissent": []}
        update = self.script(self.provider, request, self.counts[request.stage])
        if isinstance(update, BaseException):
            raise update
        body.update(update or {})
        output = ProviderOutput.model_validate(body)
        validate_output(output, request)
        return ProviderResult(output, self.cost, {"input_tokens": 100, "output_tokens": 100}, False, self.provider, self.model)


class DeadlineAdviser(SimulatedProvider):
    """worker-dispatch-5's stand-in adviser. It records the deadline each call is handed and, like a real model with a
    structured answer to write, cannot answer in under 20 s (the audit's probe p06): a call sent with a shorter deadline
    times out after it was sent, so its cost stays unknown. The first call of stage ``runs_out`` uses its whole deadline of
    the run's active time, as a call that times out does, and then times out."""

    def __init__(self, provider, *, bound="0", factory=None, run_id=None, runs_out=None):
        super().__init__(provider)
        self.bound, self.deadlines = Decimal(bound), []
        self.factory, self.run_id, self.runs_out = factory, run_id, runs_out

    def conservative_bound(self, request):
        request.packet()
        return self.bound

    def generate(self, request):
        self.deadlines.append((request.stage, request.timeout_seconds))
        if request.stage == self.runs_out:
            self.runs_out = None
            with self.factory.begin() as session:
                run = session.get(Run, self.run_id)
                run.active_seconds = float(run.active_seconds or 0) + request.timeout_seconds
            raise ProviderFailure("timeout", retryable=True)
        if request.timeout_seconds < 20:
            raise ProviderFailure("timeout", retryable=True)
        return super().generate(request)


def freeze_active_time(factory, run_id, remaining):
    """Stop the run's active clock with exactly ``remaining`` of its 600 seconds left, so no check depends on how long its
    own arrangement takes."""
    with factory.begin() as session:
        run = lock_work_run(session, run_id)
        run.active_seconds, run.active_started_at = 600 - remaining, None


class PatchedSimulated(SimulatedProvider):
    """The deterministic simulator with scripted field updates, for simulated-mode runs."""

    def __init__(self, provider: str, script: Script):
        super().__init__(provider)
        self.script, self.requests, self.counts = script, [], Counter()

    def generate(self, request):
        result = super().generate(request)
        self.requests.append(request)
        self.counts[request.stage] += 1
        update = self.script(self.provider, request, self.counts[request.stage])
        if isinstance(update, BaseException):
            raise update
        if not update:
            return result
        output = ProviderOutput.model_validate({**result.output.model_dump(mode="json"), **update})
        validate_output(output, request)
        return replace(result, output=output, raw_text=output.model_dump_json())


@dataclass
class MeetingResult:
    factory: object
    run_id: str
    registry: dict = field(default_factory=dict)

    @property
    def run(self):
        with self.factory() as session:
            return session.get(Run, self.run_id)

    @property
    def steps(self) -> list:
        with self.factory() as session:
            return list(session.scalars(select(Step).where(Step.run_id == self.run_id).order_by(Step.created_at, Step.id)))

    @property
    def reports(self) -> list[dict]:
        with self.factory() as session:
            return [row.content for row in session.scalars(select(ReportVersion).where(ReportVersion.run_id == self.run_id).order_by(ReportVersion.version))]

    @property
    def report(self) -> dict | None:
        reports = self.reports
        return reports[-1] if reports else None

    @property
    def events(self) -> list:
        with self.factory() as session:
            return list(session.scalars(select(Event).where(Event.run_id == self.run_id).order_by(Event.sequence)))

    def requests(self, stage: str | None = None) -> list:
        found = [request for adviser in self.registry.values() for request in getattr(adviser, "requests", [])]
        return [request for request in found if stage is None or request.stage == stage]


def run_live(factory, monkeypatch, script: Script, *, brief: DraftBrief | None = None, suffix: str = "live",
             owner: str = OWNER, ceiling: int = 60, configuration: dict | None = None) -> MeetingResult:
    """Run one funded live meeting with scripted advisers through the real pipeline."""
    allow_live_configuration(monkeypatch)
    run_id = seed(factory, brief=brief, suffix=suffix, owner=owner, config=configuration or live_configuration())
    fund(factory, owner)
    registry = {provider: ScriptedAdviser(provider, script) for provider in PROVIDERS}
    drain(factory, registry, ceiling)
    return MeetingResult(factory, run_id, registry)


def run_simulated(factory, script: Script | None = None, *, brief: DraftBrief | None = None, suffix: str = "sim", ceiling: int = 60) -> MeetingResult:
    """Run one default simulated meeting; a script patches the simulator's answers."""
    run_id = seed(factory, brief=brief, suffix=suffix)
    registry = {provider: PatchedSimulated(provider, script) for provider in PROVIDERS} if script else None
    drain(factory, registry, ceiling)
    return MeetingResult(factory, run_id, registry or {})


#: The text of the upload that attestation_meeting selects: the owner's own notes, tied to no option.
SITE_SURVEY = "Owner's site survey: the workshop prints about 40 order labels a day at two benches and replaces handwritten labels."


def attestation_meeting(factory, *, suffix: str = "scope", brief: dict | None = None, valid_until: dict | None = None,
                        upload: str | None = SITE_SURVEY) -> MeetingResult:
    """A completed simulated meeting, ready for the owner's attestations; by default on meeting_brief's two offers and the
    status quo.

    In the default brief each quote line cites its own source, as complete_brief in test_evidence_regressions.py (the
    audit's probes for tests-slice-1-6) does, so every line becomes one structured passage of its option; a given brief
    (its saved JSON form) keeps its own sources. Unless upload is None, the brief selects one uploaded text file, which
    becomes a passage tied to no option. valid_until maps an option ID to the last day (an ISO date) its quote lines hold.
    """
    import hashlib
    from copy import deepcopy

    from round_robin.database.models import Upload

    if brief is None:
        body = meeting_brief().model_dump(mode="json")
        for option in body["options"]:
            for line in option["cost_components"]:
                line["source_ref"] = f"quote_{option['id']}_{line['id']}"
    else:
        body = deepcopy(brief)
    for option in body["options"]:
        for line in option["cost_components"]:
            if option["id"] in (valid_until or {}):
                line["quote_valid_until"] = valid_until[option["id"]]
    upload_id = f"upload_{suffix}"
    body["selected_attachment_ids"] = [upload_id] if upload is not None else []
    run_id = seed(factory, brief=DraftBrief.model_validate(body), suffix=suffix)
    if upload is not None:
        digest = hashlib.sha256(upload.encode()).hexdigest()
        with factory.begin() as session:
            run = session.get(Run, run_id)
            session.add(Upload(id=upload_id, meeting_id=run.meeting_id, owner_id=run.owner_id, filename="site-survey.txt", media_type="text/plain",
                               byte_size=len(upload.encode()), status="ready", canonical_text=upload, sha256=digest, recipients=list(PROVIDERS)))
            run.configuration = {**run.configuration, "input_manifest": [{"id": upload_id, "sha256": digest}]}
    drain(factory)
    return MeetingResult(factory, run_id)


def option_passages(factory, run_id: str) -> tuple[dict[str, set[str]], set[str]]:
    """Each option's own passages (those its quote lines cite in the run's resolved brief) and the run's passages that no
    option's quote line cites, read straight from the saved run, independently of the assessments route."""
    from round_robin.database.models import EvidenceRecord

    with factory() as session:
        brief = session.get(Run, run_id).configuration["resolved_brief"]
        passages = set(session.scalars(select(EvidenceRecord.id).where(EvidenceRecord.run_id == run_id)))
    own = {option["id"]: {entry["source_ref"] for key in ("cost_components", "tax_rates", "exchange_rates") for entry in option.get(key, [])}
           for option in brief["options"]}
    return own, passages - set().union(*own.values())


def evidence_ids(request) -> list[str]:
    return sorted(item["id"] for item in request.evidence)


def ref_for(request, option_id: str) -> str:
    """The structured quote reference of one option, as the packet offers it."""
    brief = request.brief
    option = next(item for item in brief["options"] if item["id"] == option_id)
    references = {component["source_ref"] for component in option["cost_components"]} & set(request.allowed_reference_ids)
    assert references, f"no packet reference for {option_id}"
    return sorted(references)[0]


def verdict(option_id: str, requirement_id: str, result: str, reference: str, reason: str = "The cited passage settles this requirement.") -> dict:
    return {"option_id": option_id, "requirement_id": requirement_id, "result": result, "reason": reason, "basis_refs": [reference]}


# --- the dispatcher loop, driven inline exactly like the Celery tasks -------

class Ticks:
    """A stop event for dispatcher.main(): it ends the loop after a number of waits."""

    def __init__(self, waits: int):
        self.waits, self.seen = waits, 0

    def is_set(self):
        return self.seen >= self.waits

    def set(self):
        self.seen = self.waits

    def wait(self, seconds):
        self.seen += 1
        return self.is_set()


def run_task(factory, registry, kind: str, argument):
    """Mirror worker/tasks.py's advance, execute and finalize tasks with a private factory."""
    if kind == "execute":
        return execute_step(argument["step_id"], session_factory=factory, adapter_registry=registry,
                            dispatch_generation=argument.get("dispatch_generation"))
    with factory() as session, session.begin():
        run = lock_work_run(session, argument)
        if run is None:
            return None
        if kind == "finalize" and run.status == "cancel_requested":
            finalize_cancelled_safely(session, run)
            return "finalized"
        try:
            with session.begin_nested():
                (advance_run if kind == "advance" else finalize_run)(session, run)
        except SavedStateUnreadable:
            fence_unreadable_saved_state(session, run)
    return kind


def dispatcher_pass(factory, registry=None, *, passes: int = 1) -> list:
    """One or more real reconcile_once + dispatch_once passes, running queued tasks inline."""
    from round_robin.dispatcher import service

    executed = []
    for _ in range(passes):
        service.reconcile_once(session_factory=factory)
        sent = []
        service.dispatch_once(session_factory=factory, sender=lambda kind, argument: sent.append((kind, argument)))
        for kind, argument in sent:
            executed.append((kind, run_task(factory, registry, kind, argument)))
    return executed


def lapse(factory, run_id: str) -> None:
    """Let one running run's leases and active allowance run out, as time passes for a run whose worker failed."""
    with factory.begin() as session:
        run = session.get(Run, run_id)
        if run is None or run.status != "running":
            return
        for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.status.in_(["claimed", "authorized"]))):
            step.lease_expires_at = utcnow() - timedelta(seconds=1)
        limit = float(run.configuration.get("limits", {}).get("active_seconds", 600))
        run.active_seconds, run.active_started_at = 0, utcnow() - timedelta(seconds=limit + 1)


class InlineWorker(Ticks):
    """dispatcher.main()'s stop event, which also runs, after each iteration, the work that iteration published.

    It calls the real task bodies (execute_step, advance_task and finalize_task) on the test's database, and records an
    exception that escapes a task and goes on, as a Celery worker does. It stops after ``waits`` iterations, or once
    ``done()`` holds. When an iteration publishes nothing, the leases and active allowance of the run ``stuck`` lapse,
    as time would pass for a run whose worker failed after authorization.
    """

    def __init__(self, factory, registry=None, *, waits: int = 40, done=None, stuck: str | None = None):
        super().__init__(waits)
        self.factory, self.registry, self.done, self.stuck = factory, registry, done, stuck
        self.published, self.errors = [], []

    def send(self, kind, argument):
        self.published.append((kind, argument))

    def run(self, kind, argument):
        from round_robin.worker import tasks
        if kind == "execute":
            return tasks.execute_step(argument["step_id"], session_factory=self.factory, adapter_registry=self.registry,
                                      dispatch_generation=argument.get("dispatch_generation"))
        return {"advance": tasks.advance_task, "finalize": tasks.finalize_task}[kind](argument)

    def wait(self, seconds):
        batch, self.published = self.published, []
        for kind, argument in batch:
            try:
                self.run(kind, argument)
            except Exception as error:  # noqa: BLE001 - Celery records a failed task and its worker goes on
                self.errors.append((kind, error))
        if not batch and self.stuck:
            lapse(self.factory, self.stuck)
        self.seen += 1
        if self.done is not None and self.done():
            self.seen = self.waits
        return self.is_set()


def bind_dispatcher_main(monkeypatch, factory, ticks: Ticks, *, sender=None):
    """Bind the real dispatcher.main() to a private database and ``ticks``, and return it: only calling it runs the loop.

    Published work goes to ``sender``, or to ``ticks.send`` for an InlineWorker; the real task bodies use the private
    database too.
    """
    from round_robin.dispatcher import service
    from round_robin.operations import maintenance
    from round_robin.worker import image_tasks, tasks

    sender = sender or ticks.send
    monkeypatch.setattr(service, "threading", SimpleNamespace(Event=lambda: ticks))
    monkeypatch.setattr(service, "signal", SimpleNamespace(signal=lambda *arguments: None, SIGTERM=15, SIGINT=2))
    monkeypatch.setattr(service, "reconcile_once", functools.partial(service.reconcile_once, session_factory=factory))
    monkeypatch.setattr(service, "dispatch_once", functools.partial(service.dispatch_once, session_factory=factory, sender=sender))
    monkeypatch.setattr(image_tasks, "dispatch_pending_image_operations", lambda **kwargs: 0)
    monkeypatch.setattr(image_tasks, "reconcile_image_operations", lambda **kwargs: 0)
    monkeypatch.setattr(maintenance, "maintenance", lambda *arguments, **kwargs: {})
    monkeypatch.setattr(tasks, "SessionLocal", factory)
    return service.main


def run_dispatcher_main(monkeypatch, factory, *, waits: int = 3, sender=None) -> list:
    """Run the real dispatcher.main() loop for a few iterations against a private database; return what it published."""
    published = []
    bind_dispatcher_main(monkeypatch, factory, Ticks(waits), sender=sender or (lambda kind, argument: published.append((kind, argument))))()
    return published


def drive_until(factory, registry, run_id: str, stage: str, ceiling: int = 30) -> str:
    """Advance one run and execute its steps, as the worker does, until a step of ``stage`` is pending; return its ID."""
    for _ in range(ceiling):
        with factory() as session:
            pending = list(session.execute(select(Step.id, Step.stage).where(Step.run_id == run_id, Step.status == "pending")))
        found = next((identity for identity, pending_stage in pending if pending_stage == stage), None)
        if found:
            return found
        with factory() as session, session.begin():
            advance_run(session, lock_work_run(session, run_id))
        for identity, _ in pending:
            elapse_retry_wait(factory, identity)
            execute_step(identity, session_factory=factory, adapter_registry=registry)
    raise AssertionError(f"no {stage} step became pending")


# --- golden briefs (ported from the audit's decision-quality suite) ---------

STANDARD_LINES = (("upfront", "upfront cost", "once"), ("recurring", "Monthly recurring cost", "monthly"),
                  ("installation", "installation cost", "once"), ("maintenance", "Monthly maintenance cost", "monthly"),
                  ("tax_delivery", "Tax and delivery cost", "once"))


def golden_option(option_id: str, label: str, *, role: str = "candidate", upfront="0", monthly="0", consequences=()) -> dict:
    """An option as the /live editor writes it: five standard cost lines citing one quote."""
    amounts = {"upfront": upfront, "recurring": monthly, "installation": "0", "maintenance": "0", "tax_delivery": "0"}
    lines = [{"id": f"cost_{option_id}_{kind}", "label": label_text, "kind": kind, "amount": amounts[kind], "currency": "USD",
              "quantity": "1", "frequency": frequency, "status": "included", "unknown_reason": None,
              "source_ref": f"quote_{option_id}", "unit": "item", "quote_valid_until": None}
             for kind, label_text, frequency in STANDARD_LINES]
    return {"id": option_id, "label": label, "role": role, "provenance": "user_supplied", "cost_components": lines,
            "consequences": list(consequences)}


def golden_brief(title: str, question: str, goal: str, options: list, *, horizon: int = 24, budget: str | None = None,
                 requirements=(), facts=()) -> DraftBrief:
    hard = [{"id": "requirement_budget", "description": "Total cost within the supplied budget", "origin": "user_supplied",
             "metric": "total_cost", "operator": "lte", "threshold": budget}] if budget else []
    hard += [{"id": identity, "description": text, "origin": "user_supplied", "metric": "manual", "operator": "manual", "threshold": None}
             for identity, text in requirements]
    return DraftBrief.model_validate({
        "schema_version": "1.0", "revision": 1, "title": title, "question": question, "background": "", "goal": goal,
        "currency": "USD", "budget": budget, "deadline": None, "timezone": "America/Phoenix", "location": "",
        "horizon_months": horizon, "options": options, "hard_requirements": hard, "preferences": [],
        "user_facts": list(facts), "selected_attachment_ids": [], "public_research_terms": []})


def labels_case() -> DraftBrief:
    """Golden case A1: at 12 months LabelPro totals 1600, TagMaster 1840, the status quo 0 but fails the goal."""
    return golden_brief(
        "Replace the workshop label system", "Which label system should we adopt?",
        "Replace handwritten labels with a repeatable label system.",
        [golden_option("candidate_a", "LabelPro 300 printer", upfront="1000", monthly="50"),
         golden_option("candidate_b", "TagMaster subscription", upfront="1600", monthly="20"),
         golden_option("status_quo", "Keep handwritten labels", role="status_quo", consequences=["Does not meet the replacement goal."])],
        horizon=12, budget="2500", facts=["Keeping handwritten labels does not meet our goal of a repeatable system."])


def inventory_case(requirement: tuple[str, str], goal: str, facts) -> DraftBrief:
    """Golden cases C1 and C3: at 24 months Shopline totals 1640 and StockSync 2180."""
    return golden_brief("Inventory app", "Which inventory app should we adopt?", goal,
                        [golden_option("candidate_a", "Shopline inventory app", upfront="200", monthly="60"),
                         golden_option("candidate_b", "StockSync", upfront="500", monthly="70")],
                        horizon=24, budget="3000", requirements=[requirement], facts=facts)


def panel_script(*, right: str, wrong: str, truth: dict, wrong_claims: dict | None = None, auditor: str = "rubber-stamp") -> Script:
    """The audit's LIVE-WRONG and LIVE-CAUGHT advisers.

    OpenAI proposes the wrong option; Anthropic and Google propose the right one.
    The OpenAI synthesizer recommends the wrong option. The distinct auditor
    either rubber-stamps it or, when auditor="rejects", rejects it with a
    critical defect naming the better option, in every round.
    """
    claims_wrong = {**truth, **(wrong_claims or {})}

    def constraints(request, claims):
        rows = []
        for option in request.brief["options"]:
            for requirement in request.brief["hard_requirements"]:
                if requirement["metric"] == "total_cost":
                    continue
                result = claims.get((option["id"], requirement["id"]), "unknown")
                reference = ref_for(request, option["id"])
                rows.append({"option_id": option["id"], "requirement_id": requirement["id"], "result": result,
                             "reason": "The cited quote and the owner's stated facts support this verdict." if result != "unknown" else "No supplied passage establishes this requirement.",
                             "basis_refs": [reference] if result != "unknown" else []})
        return rows

    def script(provider, request, n):
        if request.stage == "intake":
            return None
        labels = {item["id"]: item["label"] for item in request.brief["options"]}
        references = sorted({ref_for(request, item["id"]) for item in request.brief["options"]})
        if request.stage == "proposal":
            pick, claims = (wrong, claims_wrong) if provider == "openai" else (right, truth)
        elif request.stage == "synthesis" or auditor == "rubber-stamp":
            pick, claims = wrong, claims_wrong
        else:
            pick, claims = right, truth
        update = {"summary": f"{request.stage}: recommend {labels.get(pick)}.", "recommendation_option_id": pick,
                  "reference_ids": references, "constraints": constraints(request, claims)}
        if request.stage == "audit" and auditor == "rejects":
            update.update(audit_passed=False, critical_defects=[
                f"The synthesis recommends {labels[wrong]}, which this brief's facts do not support; the better answer is {labels[right]}."])
        return update

    return script


def attest_all(factory, tmp_path, run_id: str, truth: dict, owner: str = OWNER) -> list:
    """A diligent, truthful owner records every attestation the real assessments route accepts."""
    from dataclasses import replace as replace_settings
    from uuid import uuid4

    from fastapi.testclient import TestClient

    from round_robin.api.auth import require_owner
    from round_robin.app import create_app

    with factory() as session:
        resolved = session.get(Run, run_id).configuration["resolved_brief"]
        content = session.scalar(select(ReportVersion.content).where(ReportVersion.run_id == run_id).order_by(ReportVersion.version.desc()).limit(1))
    rows = {row["option_id"]: row for row in content["comparison"]}
    options = {item["id"]: item for item in resolved["options"]}
    app = create_app(str(factory.kw["bind"].url), settings=replace_settings(Settings(), artifact_directory=Path(tmp_path) / "private"))
    app.dependency_overrides[require_owner] = lambda: owner
    log = []
    with TestClient(app, raise_server_exceptions=True) as client:
        view = client.get(f"/api/runs/{run_id}/assessments").json()
        version = view["run_version"]
        for target in view["targets"]:
            option_id = target["option_id"]
            if target["target_type"] == "option_costs":
                if rows.get(option_id, {}).get("total") is None:
                    continue
                result, references = "supported", target["reference_ids"]
            else:
                result = truth.get((option_id, target["requirement_id"]))
                if result not in {"pass", "fail", "not_applicable"}:
                    continue
                own = options[option_id]["cost_components"][0]["source_ref"]
                references = [own] if own in target["reference_ids"] else target["reference_ids"][:1]
                if not references:
                    continue
            response = client.post(f"/api/runs/{run_id}/assessments", json={
                "command_id": str(uuid4()), "expected_run_version": version, "target_type": target["target_type"],
                "option_id": option_id, "requirement_id": target["requirement_id"], "target_hash": target["target_hash"],
                "reference_ids": references, "result": result, "valid_until": None,
                "attestation": "I checked the exact entered values and our own first-hand facts for this item."})
            assert response.status_code == 201, response.text
            version = response.json()["run_version"]
            log.append((option_id, target["target_type"], target["requirement_id"], result))
    return log


# --- live reports from saved-step stand-ins (the audit's p11 and V2 pattern) ---

PUBLISHED = datetime(2026, 11, 29, 18, 0, tzinfo=timezone.utc)


def publish_stub(brief: dict, *, chosen: str | None, verdicts=(), audit_passed: bool = True, published_at: datetime = PUBLISHED,
                 created_at: datetime | None = None, attest: dict | None = None, resolve: bool = False, simulated: bool = False,
                 extra_evidence=(), evidence_prepared: bool = True, status: str = "completed", audit_verdicts=None,
                 attest_valid_until=None) -> dict:
    """Publish a live report, or with simulated=True a simulated one, through the real build_report from stand-ins for
    saved, succeeded steps.

    attest maps (target_type, option_id, requirement_id) -> result for owner
    receipts recorded when the run was created; reference ids are the option's
    own quote reference. extra_evidence names further saved passages (a spec
    sheet, say) that verdicts may cite besides the quotes. evidence_prepared=False
    publishes as a run that stopped before its evidence was prepared, with no
    comparison (with a status other than completed). audit_verdicts, when given,
    are the audit step's constraints instead of verdicts (which the synthesis
    keeps). attest_valid_until is the valid-through date every owner receipt
    states (None states none).
    """
    from copy import deepcopy

    from round_robin.orchestration.controller import resolved_brief
    from round_robin.orchestration.reporting import build_report
    from round_robin.research.discussion import assessment_target
    from round_robin.schemas.discussion import ScopedAssessment

    if resolve:
        brief, _ = resolved_brief(deepcopy(brief))
    resolved = DraftBrief.model_validate(brief).model_dump(mode="json")
    # Every quote source becomes evidence, as plan_input_evidence makes it: the cost lines' and the rate lines'.
    references = sorted({entry["source_ref"] for option in resolved["options"]
                         for key in ("cost_components", "tax_rates", "exchange_rates") for entry in option.get(key, [])} | set(extra_evidence))
    evidence = [{"id": reference, "verification_status": "user_supplied", "sha256": format(index + 1, "x").rjust(64, "a")}
                for index, reference in enumerate(references)]
    created_at = created_at or published_at
    run = SimpleNamespace(id="run_probe", owner_id=OWNER, meeting_id="meeting_probe", event_sequence=10, created_at=created_at,
                          input_snapshot=deepcopy(resolved),
                          configuration={"mode": "simulated" if simulated else "live", "resolved_brief": resolved, "evidence_prepared": evidence_prepared,
                                         "discussion_issues": []})

    def step(identity, stage, provider):
        return SimpleNamespace(id=identity, status="succeeded", stage=stage, provider=provider, error_code=None, result_json={"output": {
            "summary": f"{stage}: choose {chosen}.", "recommendation_option_id": chosen,
            "constraints": deepcopy(list(audit_verdicts if stage == "audit" and audit_verdicts is not None else verdicts)),
            "audit_passed": audit_passed if stage == "audit" else None, "critical_defects": [], "dissent": []}})

    steps = [step("proposal_one", "proposal", "openai"), step("proposal_two", "proposal", "google"), step("proposal_three", "proposal", "anthropic"),
             step("synthesis_one", "synthesis", "openai"), step("audit_one", "audit", "anthropic")]
    if attest:
        hashes = {item["id"]: item["sha256"] for item in evidence}
        receipts = []
        for (target, option_id, requirement_id), result in attest.items():
            option = next(item for item in resolved["options"] if item["id"] == option_id)
            reference = option["cost_components"][0]["source_ref"]
            receipts.append(ScopedAssessment(
                id=f"assessment_{len(receipts)}", target_type=target, option_id=option_id, requirement_id=requirement_id,
                target_hash=assessment_target(run, target, option_id, requirement_id), reference_ids=[reference],
                evidence_hashes={reference: hashes[reference]}, result=result, actor_id=OWNER, run_id=run.id, recorded_at=created_at,
                valid_until=attest_valid_until,
                attestation="I checked the exact entered values and our own first-hand facts for this item.").model_dump(mode="json"))
        run.configuration["evidence_assessments"] = receipts
    usage = {"simulated": simulated, "status": "reported", "actual_cost": "0" if simulated else "0.10",
             "conservative_exposure_usd": "0" if simulated else "0.10", "unknown_operation_ids": [], "request_count": 5, "currency": "USD"}
    return build_report(run, steps, status=status, stop_reason="protocol_complete", report_id="report_probe", version=1,
                        usage=usage, evidence=evidence, published_at=published_at)


def api_client(factory, tmp_path, owner: str = OWNER):
    """A TestClient for the real app over this test's database, signed in as the owner.

    Its private artifacts live in tmp_path/private and its durability markers in
    tmp_path/durability-control, whatever the environment says.
    """
    from dataclasses import replace as replace_settings

    from fastapi.testclient import TestClient

    from round_robin.api.auth import require_owner
    from round_robin.app import create_app

    settings = replace_settings(Settings(), artifact_directory=Path(tmp_path) / "private",
                                durability_control_directory=Path(tmp_path) / "durability-control")
    app = create_app(str(factory.kw["bind"].url), settings=settings)
    app.dependency_overrides[require_owner] = lambda: owner
    return TestClient(app, raise_server_exceptions=False)


# --- a live deployment on a real operator file, with the real adapters over a mock transport ----------------------

#: The owner that the app's development sign-in gives every request.
LOCAL_OWNER = "owner_local"
#: The daily and monthly caps of the deployment and of each owner, as the operator file and the policies name them.
CAP_KEYS = ("deployment_daily_usd", "deployment_monthly_usd", "owner_daily_usd", "owner_monthly_usd")


def operator_settings(directory: Path, monkeypatch, *, caps: dict | None = None, limits: dict | None = None):
    """A deployment's real operator file and settings, offline.

    The file is the suite's synthetic one (test_provider_configuration.py) with a 128,000-token context window for each
    model, the given caps (``caps`` maps a CAP_KEYS name to USD; one left out is 100) and any other ``limits`` (such as
    ``per_run_usd``). Paid access is enabled, and the worker's own check of a run's frozen configuration
    (orchestration/configuration.py verify_frozen_configuration), which reads the deployment's settings, reads these.
    That check is not stubbed: a live preflight (api/preflight.py run_configuration) freezes the file into a run, and
    every claim and authorization verifies it again. Returns the settings and the file's contents.
    """
    from round_robin.schemas.provider_configuration import ProviderConfiguration
    from test_provider_configuration import synthetic_configuration

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    caps = {key: "100" for key in CAP_KEYS} | (caps or {})
    raw = synthetic_configuration()
    for capability in raw["capabilities"].values():
        capability["context_window_tokens"] = 128000
    raw["aggregate_funding"].update(caps)
    raw["limits"].update(owner_daily_usd=caps["owner_daily_usd"], owner_monthly_usd=caps["owner_monthly_usd"], **(limits or {}))
    configuration = ProviderConfiguration.model_validate(raw)
    path = directory / "providers.json"
    path.write_text(configuration.model_dump_json())
    settings = replace(Settings(), provider_config_file=path, paid_access_enabled=True, execution_mode="live",
                       artifact_directory=directory / "artifacts", durability_control_directory=directory / "control")
    monkeypatch.setattr("round_robin.orchestration.configuration.settings", settings)
    return settings, configuration.model_dump(mode="json")


def set_caps(factory, owner: str, caps: dict | None = None) -> None:
    """Unlock the deployment's and ``owner``'s spending with these daily and monthly caps (``caps`` maps a CAP_KEYS name to
    USD; one left out is 100). A cap in force is the lower of the policy's and the one the run froze."""
    caps = {key: "100" for key in CAP_KEYS} | (caps or {})
    with factory.begin() as session:
        for policy, scope in zip(lock_policies(session, owner), ("deployment", "owner")):
            policy.spending_locked = False
            policy.limit_usd = caps[f"{scope}_daily_usd"]
            policy.metadata_json = {**policy.metadata_json, "daily_usd": caps[f"{scope}_daily_usd"], "monthly_usd": caps[f"{scope}_monthly_usd"]}


def live_deployment(directory: Path, monkeypatch, *, caps: dict | None = None):
    """A deployment that runs live meetings through the real API on a real operator file (operator_settings), with the
    deployment's and the development owner's spending unlocked under the same caps. Returns the app and the file's
    contents."""
    from round_robin.app import create_app

    settings, configuration = operator_settings(directory, monkeypatch, caps=caps)
    application = create_app(f"sqlite:///{Path(directory) / 'live.sqlite'}", settings=settings, initialize=True)
    set_caps(application.state.session_factory, LOCAL_OWNER, caps)
    return application, configuration


def start_live_meeting(client, brief: DraftBrief | None = None) -> str:
    """Create a meeting, quote it live and Start it through the real API, as its owner does; return the run's ID."""
    from uuid import uuid4

    brief = brief or meeting_brief()

    def command(**values):
        return {"command_id": str(uuid4()), **values}

    created = client.post("/api/meetings", json=command(brief=brief.model_dump(mode="json")))
    assert created.status_code == 201, created.text
    meeting_id = created.json()["id"]
    quote = client.post(f"/api/meetings/{meeting_id}/preflight", json=command(expected_draft_revision=1, mode="live"))
    assert quote.status_code == 200 and not quote.json()["blockers"], quote.text
    started = client.post(f"/api/meetings/{meeting_id}/runs", json=command(expected_draft_revision=1, preflight_id=quote.json()["id"]))
    assert started.status_code == 202, started.text
    return started.json()["id"]


def vendor_configuration(**updates) -> dict:
    """A funded live run configuration (live_configuration) in which each vendor has a configured model, its capabilities
    and synthetic prices, so the real adapters (http_advisers) send a seeded run's calls to all three."""
    configuration = live_configuration(anthropic_api_version="2026-10-21", **updates)
    for provider in PROVIDERS:
        configuration["models"][provider] = f"configured-{provider}-model"
        configuration["capabilities"][provider] = {"structured_text": True, "context_window_tokens": 400000}
        configuration["pricing"][provider] = {"version": "synthetic-prices", "input_usd_per_million": "2", "output_usd_per_million": "10",
                                              "billable_output_bound_tokens": 4096, "reasoning_exposure_bounded": True}
    return configuration


def http_advisers(configuration: dict, respond=None) -> dict:
    """The real adapters (providers/http.py HTTPProvider: the request builder, the conservative bound, the response
    extraction, validate_output and the cost) over httpx.MockTransport, so nothing leaves the process. Each vendor answers
    in its own response shape with a minimal valid answer that cites the first reference it was given, and reports 100
    input and 50 output tokens. ``respond(provider, stage, n)``, when given, is asked first for the vendor's n-th call of a
    stage (n counts from 1) and may return the httpx.Response the vendor sends instead."""
    import httpx

    from round_robin.providers.http import HTTPProvider

    adapter_configuration = {**configuration, "mode": "live"}

    def vendor(provider):
        calls = Counter()

        def answer(request):
            body = json.loads(request.content)
            text = (body["input"][0]["content"] if provider == "openai" else body["messages"][0]["content"] if provider == "anthropic"
                    else body["contents"][0]["parts"][0]["text"])
            packet = json.loads(text)
            calls[packet["stage"]] += 1
            scripted = respond(provider, packet["stage"], calls[packet["stage"]]) if respond is not None else None
            if scripted is not None:
                return scripted
            output = ProviderOutput(summary=f"Synthetic {packet['stage']} answer from {provider}, naming the decision and its uncertainty.",
                                    recommendation_option_id=packet["brief"]["options"][0]["id"], reference_ids=packet["allowed_reference_ids"][:1],
                                    questions=[], assumptions=["Synthetic test only."], constraints=[],
                                    audit_passed=True if packet["stage"] == "audit" else None, critical_defects=[], dissent=[])
            result = output.model_dump_json()
            if provider == "openai":
                raw = {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": result}]}],
                       "usage": {"input_tokens": 100, "output_tokens": 50}}
            elif provider == "anthropic":
                raw = {"stop_reason": "end_turn", "content": [{"type": "text", "text": result}], "usage": {"input_tokens": 100, "output_tokens": 50}}
            else:
                raw = {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": result}]}}],
                       "usageMetadata": {"promptTokenCount": 100, "totalTokenCount": 150}}
            return httpx.Response(200, headers={"x-request-id": f"synthetic-{provider}-request"}, json=raw)
        return HTTPProvider(provider, adapter_configuration, transport=httpx.MockTransport(answer), api_key="synthetic-transport-only-key")

    return {provider: vendor(provider) for provider in PROVIDERS}


class HeldProposal:
    """An adviser whose proposal call, once sent, stays in flight until ``release`` is set, as a slow vendor holds one of
    the worker's prefork processes; ``sent`` is set when the call is sent. Everything else is the wrapped adviser's."""

    def __init__(self, adviser, release):
        self.adviser, self.release = adviser, release
        self.sent = threading.Event()

    def __getattr__(self, name):
        return getattr(self.adviser, name)

    def generate(self, request):
        if request.stage == "proposal":
            self.sent.set()
            if not self.release.wait(60):
                raise RuntimeError("the held proposal was never released")
        return self.adviser.generate(request)


# --- simulated wall time (orchestration-control-11) ---------------------------------------------------------

def wall_clock(monkeypatch) -> SimpleNamespace:
    """Simulated wall time for the whole runtime: round_robin.database.models.utcnow, which every lease, deadline, retry
    timer, active clock and provider circuit reads, follows the returned ``now`` (an aware time, as tier0/harness.py
    _ClockDateTime does). It starts at the real time, and only the calling test sees it."""
    from round_robin.database import models

    state = SimpleNamespace(now=datetime.now(timezone.utc))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return state.now.astimezone(tz) if tz is not None else state.now.astimezone(timezone.utc).replace(tzinfo=None)

    monkeypatch.setattr(models, "datetime", Clock)
    return state


class OutageAdviser(SimulatedProvider):
    """A simulated adviser for a provider outage on a simulated clock (wall_clock).

    ``plan`` maps (stage, n), n counting this adviser's calls of that stage, to what that call does: "transient" fails at
    once with a 5xx, ("transient", seconds) does so and names a retry-after, and ("timeout", seconds) times out after a
    request of that many simulated seconds; any other call answers as the simulator does. ``hang`` makes every call time
    out after 90 seconds. ``during(provider, request)`` runs while each call is in flight. ``sent`` records each call as
    (run id, stage, simulated time it was sent).
    """

    def __init__(self, provider: str, clock, plan: dict | None = None, *, hang: bool = False, during=None):
        super().__init__(provider)
        self.clock, self.plan, self.hang, self.during = clock, dict(plan or {}), hang, during
        self.counts, self.sent = Counter(), []

    def generate(self, request):
        request.packet()
        self.counts[request.stage] += 1
        self.sent.append((request.run_id, request.stage, self.clock.now))
        action = ("timeout", 90) if self.hang else self.plan.get((request.stage, self.counts[request.stage]))
        if self.during is not None:
            self.during(self.provider, request)
        if action is None:
            return super().generate(request)
        self.calls += 1
        if isinstance(action, tuple) and action[0] == "timeout":
            self.clock.now += timedelta(seconds=action[1])
            raise ProviderFailure("timeout", retryable=True, may_have_sent=True)
        assert action == "transient" or isinstance(action, tuple) and action[0] == "transient", f"unknown planned call {action!r}"
        raise ProviderFailure("transient", retryable=True, retry_after=action[1] if isinstance(action, tuple) else None)


def run_on_clock(factory, registry, run_id: str, clock, *, ceiling: int = 60) -> str:
    """Advance one meeting and execute its pending steps in order, as the worker does, until it ends; return its status.

    A saved retry timer is waited out by moving the simulated clock (wall_clock) to it, never by rewriting it, so every
    rule that reads the time sees the wait. Every other meeting stays as it is.
    """
    for _ in range(ceiling):
        with factory() as session, session.begin():
            advance_run(session, lock_work_run(session, run_id))
        with factory() as session:
            run = session.get(Run, run_id)
            status, controls = run.status, dict(run.configuration.get("step_dispatch", {}))
            pending = list(session.scalars(select(Step.id).where(Step.run_id == run_id, Step.status == "pending").order_by(Step.created_at, Step.id)))
        if not pending and status not in {"queued", "running"}:
            return status
        for step_id in pending:
            due = (controls.get(step_id) or {}).get("not_before")
            if due:
                clock.now = max(clock.now, datetime.fromisoformat(due))
            execute_step(step_id, session_factory=factory, adapter_registry=registry)
    raise AssertionError(f"meeting {run_id} did not end within the bounded run")


RECORDER = Path(__file__).resolve().parents[3] / "scripts" / "record_closure.py"
CLOSURE_ENTRY = "alpha-finding-1"
CLOSURE_TEST_REFERENCE = "backend/tests/test_sample.py::test_alpha"
CLOSURE_REGISTER = "docs/audits/2026-11-29/register.json"
CLOSURE_RECEIPTS = "docs/audits/2026-11-29/receipts"
CLOSURE_DEFECT = "def fixed():\n    return False\n"
CLOSURE_FIX = "def fixed():\n    return True\n"
CLOSURE_TEST = '''from audit_register import assert_corrected, finding
import sample


@finding("alpha-finding-1")
def test_alpha():
    assert_corrected(sample.fixed(), "alpha still reproduces")
'''


def closure_entry(status: str = "expected-failure", **changes) -> dict:
    """The scratch project's one register entry, alpha-finding-1, owned by probe-item."""
    entry = {name: None for name in audit_register.ENTRY_FIELDS}
    entry.update(id=CLOSURE_ENTRY, source="probe", title="alpha title", severity="medium", fix_order=None, status=status,
                 test=CLOSURE_TEST_REFERENCE, probes=[], location="src/sample.py:1", audit_status="confirmed", item_key="probe-item",
                 closed_by="probe-item" if status in audit_register.CLOSED_STATUSES else None)
    entry["class"] = "a1"
    entry.update(changes)
    return entry


class ClosureProject:
    """A scratch git repository with the real register binding and closure recorder.

    It has one finding, alpha-finding-1, whose strict check fails until src/sample.py is fixed. The first
    commit holds the defect and the open entry. A test then fixes, flips, records and commits, as a work
    item does, and runs the real scripts/record_closure.py against it. Git runs without the user's own
    configuration, and the recorder runs from the repository root, so coverage of it is measured as usual.
    """

    def __init__(self, base: Path, files: dict[str, bytes | str] | None = None):
        base = Path(base)
        self.root = base / "closure-project"
        self.root.mkdir(parents=True)
        (base / "closure-gitconfig").write_text("[init]\n\tdefaultBranch = main\n")
        identity = {"GIT_AUTHOR_NAME": "Register Probe", "GIT_AUTHOR_EMAIL": "probe@example.invalid",
                    "GIT_COMMITTER_NAME": "Register Probe", "GIT_COMMITTER_EMAIL": "probe@example.invalid"}
        self.env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(base / "closure-gitconfig"), **identity}
        tests = Path(__file__).resolve().parents[1]
        self.write("pytest.ini", "[pytest]\ntestpaths = backend/tests\npythonpath = src\n")
        self.write("conftest.py", f"import sys\nfrom pathlib import Path\n\nsys.path.insert(0, {str(tests)!r})\nimport audit_register\n\n\n"
                                  "def pytest_configure(config):\n    root = Path(__file__).parent\n"
                                  f"    audit_register.install(config, register_path=root / {CLOSURE_REGISTER!r}, root=root)\n")
        self.write(".gitignore", "__pycache__/\n*.py[cod]\n.pytest_cache/\n.local/\n.hypothesis/\n.coverage*\n")
        self.write("src/sample.py", CLOSURE_DEFECT)
        self.write("backend/tests/test_sample.py", CLOSURE_TEST)
        for relative, content in (files or {}).items():
            self.write(relative, content)
        self.set_entry(closure_entry())
        self.git("init", "-q")
        self.commit("base: alpha reproduces")

    def write(self, relative: str, content: bytes | str) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content)
        return path

    def git(self, *arguments: str) -> str:
        result = subprocess.run(["git", *arguments], cwd=self.root, env=self.env, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, f"git {' '.join(arguments)}: {result.stdout}{result.stderr}"
        return result.stdout

    def set_entry(self, entry: dict) -> None:
        register = {"schema_version": audit_register.SCHEMA_VERSION, "milestones": [], "gates": [], "live_checks": [], "entries": [entry]}
        self.write(CLOSURE_REGISTER, json.dumps(register, indent=1) + "\n")

    def fix_and_flip(self, status: str = "passing", **changes) -> None:
        """The work item's change: fix the defect and flip the entry, staged and not yet committed."""
        self.write("src/sample.py", CLOSURE_FIX)
        self.set_entry(closure_entry(status, **changes))
        self.git("add", "-A")

    def commit(self, message: str, *, amend: bool = False) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "--no-verify", *(["--amend"] if amend else []), "-m", message)

    def recorder(self, *arguments: str, repo: Path | None = None, timeout: int = 300):
        """Run the real scripts/record_closure.py with --repo (this project unless repo says otherwise)."""
        return subprocess.run([sys.executable, str(RECORDER), *arguments, "--repo", str(repo or self.root)], cwd=RECORDER.parents[1],
                              env=self.env, capture_output=True, text=True, timeout=timeout)

    def record(self, *arguments: str, identity: str = CLOSURE_ENTRY):
        """python scripts/record_closure.py record <identity> ... --repo <project>."""
        return self.recorder("record", identity, *arguments)

    def check(self, *arguments: str, repo: Path | None = None):
        """python scripts/record_closure.py check ... --repo <project>: the CI check."""
        return self.recorder("check", *arguments, repo=repo)

    def receipt_path(self, identity: str = CLOSURE_ENTRY) -> Path:
        return self.root / CLOSURE_RECEIPTS / f"{identity}.json"

    def status(self) -> list[str]:
        """git status --porcelain lines, untracked files included."""
        return [line for line in self.git("status", "--porcelain=v1", "--untracked-files=all").splitlines() if line]


# --- vendor wire schemas (gap-vendor-schema-1 and gap-vendor-schema-2; docs/adr/0021) -----------------------------------

#: The audit's proxy for the smallest schema publicly reported refused by Gemini as having "too many states for serving"
#: (probes/audit/gaps2/vendor-schema/expansion.out: maxItems 60 over 9-property objects). The shipped schema scored 31,245.
SMALLEST_REFUSED_PROXY = 1_081
#: Gemini's refusal of a schema over its state-machine limits (400 INVALID_ARGUMENT, aistudio.google.com/docs/structured-output),
#: in the words of the audit's evidence (probes/audit/gaps2/vendor-schema/probe_gemini_rejection.py).
GEMINI_TOO_MANY_STATES = {"error": {"code": 400, "status": "INVALID_ARGUMENT",
                                    "message": "The specified schema produces a constraint that has too many states for serving."}}
#: Anthropic's documented refusal of a schema over its grammar limits (platform.claude.com structured outputs, "Schema complexity limits").
ANTHROPIC_TOO_COMPLEX = {"type": "error", "error": {"type": "invalid_request_error", "message": "Schema is too complex for compilation."},
                         "request_id": "req_schema_too_complex"}
#: OpenAI's refusal of a strict schema (error code invalid_json_schema, as its structured-outputs guide's examples expect), in
#: the words of the December 2025 refusal the audit cites (coder/mux PR 1220).
OPENAI_MIN_LENGTH_REFUSED = {"error": {"message": "Invalid schema for response_format 'round_robin_contribution': In context=('properties', 'summary'), "
                                                  "'minLength' is not permitted.",
                                       "type": "invalid_request_error", "param": "text.format.schema", "code": "invalid_json_schema"}}


def schema_nodes(schema: dict):
    """Every node of a JSON Schema: the root and each node under properties, $defs, anyOf, items and additionalProperties,
    never a properties or $defs map itself."""
    pending = [schema]
    while pending:
        node = pending.pop()
        yield node
        pending += [*node.get("properties", {}).values(), *node.get("$defs", {}).values(), *node.get("anyOf", [])]
        pending += [node[key] for key in ("items", "additionalProperties") if isinstance(node.get(key), dict)]


def unrolled_size(node: dict, root: dict | None = None) -> int:
    """The audit's offline proxy for the grammar Gemini compiles (probes/audit/gaps2/vendor-schema/expansion.py, ported
    unchanged): the leaf instances left when each array's maxItems copies its item schema into every counted position.
    A relative indicator, not Google's algorithm."""
    root = root or node
    if "$ref" in node:
        target = root
        for part in node["$ref"].lstrip("#/").split("/"):
            target = target[part]
        return unrolled_size(target, root)
    if "anyOf" in node:
        return sum(unrolled_size(branch, root) for branch in node["anyOf"])
    if "enum" in node:
        return len(node["enum"])
    if node.get("type") == "object":
        return sum(1 + unrolled_size(child, root) for child in node.get("properties", {}).values())
    if node.get("type") == "array":
        inner = unrolled_size(node["items"], root)
        return node["maxItems"] * inner if node.get("maxItems") else inner
    if node.get("type") == "string":
        return 1 + (1 if "pattern" in node else 0)
    return 1


def sent_schema(provider: str, body: dict) -> dict:
    """The output schema a request body carries, in its vendor's request shape (providers/http.py _payload)."""
    if provider == "openai":
        return body["text"]["format"]["schema"]
    if provider == "anthropic":
        return body["output_config"]["format"]["schema"]
    return body["generationConfig"].get("responseJsonSchema") or body["generationConfig"].get("responseSchema")


def schema_meeting(factory, monkeypatch, suffix: str, refuse, *, flagged: bool = True, **updates) -> MeetingResult:
    """One funded live meeting through the real controller, worker and adapters over httpx.MockTransport (http_advisers),
    frozen with ROUND_ROBIN_REAL_MODEL_V0 unless ``flagged`` is False. ``refuse(provider, body)`` sees each request body
    first and may answer it with an error response instead of the vendor's minimal valid answer."""
    import httpx

    if flagged:
        monkeypatch.setenv("ROUND_ROBIN_REAL_MODEL_V0", "1")
    else:
        monkeypatch.delenv("ROUND_ROBIN_REAL_MODEL_V0", raising=False)
    allow_live_configuration(monkeypatch)
    configuration = vendor_configuration(**updates)
    assert configuration.get("real_model_v0", False) is flagged
    run_id = seed(factory, suffix=suffix, config=configuration)
    fund(factory)
    registry = http_advisers(configuration)
    for provider, adapter in registry.items():
        def handle(request, provider=provider, answer=adapter.transport.handler):
            refusal = refuse(provider, json.loads(request.content))
            return refusal if refusal is not None else answer(request)
        adapter.transport = httpx.MockTransport(handle)
    drain(factory, registry)
    return MeetingResult(factory, run_id, registry)


def failed_attempts(meeting: MeetingResult, provider: str) -> list[dict]:
    """The response records of a meeting's failed attempts on ``provider``, oldest first."""
    from round_robin.database.models import Attempt

    with meeting.factory() as session:
        rows = session.scalars(select(Attempt).where(Attempt.run_id == meeting.run_id, Attempt.provider == provider).order_by(Attempt.authorized_at, Attempt.id))
        return [dict(row.response_json) for row in rows if row.response_json and "error_code" in row.response_json]
