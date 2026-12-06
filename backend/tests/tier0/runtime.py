"""Drive real text workers and report publication in a disposable SQLite DB."""

import hashlib
from collections import Counter
from datetime import datetime, timedelta
from inspect import unwrap
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from sqlalchemy import case, create_engine, event, inspect, select
from sqlalchemy.orm import Session, sessionmaker

from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, Base, BudgetOperation, Event, Meeting, Owner, PreflightRecord, ReportVersion, Run, Step, Upload
from round_robin.database.services import enqueue, lock_policies
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.http import HTTPProvider
from round_robin.worker.tasks import execute_step

from .clock import CLOCK, REAL_UTCNOW, TransportScheduler


PROVIDERS = ("openai", "anthropic", "google")
PROVIDER_ORDER = {provider: slot for slot, provider in enumerate(PROVIDERS)}
TERMINAL = {"completed", "completed_with_limitations", "failed", "cancelled"}


class _MeetingSession(Session):
    """Own the benchmark's timestamp defaults without changing model metadata."""


@event.listens_for(_MeetingSession, "before_flush")
def _set_meeting_timestamps(session, _flush_context, _instances):
    now = CLOCK.now()
    for instance in session.new:
        for attribute in inspect(instance).mapper.column_attrs:
            callback = getattr(attribute.columns[0].default, "arg", None)
            if callable(callback) and unwrap(callback) is REAL_UTCNOW and getattr(instance, attribute.key) is None:
                setattr(instance, attribute.key, now)


def live_configuration():
    settings = Settings(development=True, provider_config_file=None, deployment_epoch=1)
    config = run_configuration(settings, "simulated")
    config.update(
        mode="live", funded=True,
        models={"openai": "gpt-sim-1", "anthropic": "claude-sim-1", "google": "gemini-sim-1"},
        pricing={provider: {
            "version": "synthetic-v1", "input_usd_per_million": "2", "output_usd_per_million": "10",
            "billable_output_bound_tokens": 4096, "reasoning_exposure_bounded": True, "effective_date": "2026-01-01",
        } for provider in PROVIDERS},
        capabilities={provider: {
            "structured_text": True, "context_window_tokens": 200000, "verified_at": "2026-11-01T00:00:00+00:00",
            "evidence_version": "synthetic",
        } for provider in PROVIDERS},
        anthropic_api_version="2026-10-21", expires_at=(CLOCK.now() + timedelta(days=3)).isoformat(),
        operator_configuration_hash="0" * 64, prompt_version="synthetic", research={"enabled": False},
    )
    return config


def _seed(factory, brief, config, document):
    owner = "owner_tier0"
    meeting_id, preflight_id, run_id = "meeting_one", "preflight_one", "run_one"
    snapshot = brief.model_dump(mode="json")
    with factory.begin() as session:
        session.add(Owner(id=owner))
        session.flush()
        for policy in lock_policies(session, owner):
            policy.spending_locked, policy.limit_usd = False, "100"
            policy.metadata_json = {"daily_usd": "100", "monthly_usd": "500"}
        session.add(Meeting(id=meeting_id, owner_id=owner, title=brief.title))
        session.flush()
        if document is not None:
            digest = hashlib.sha256(document.encode()).hexdigest()
            upload_id = "upload_tier0_vendor"
            session.add(Upload(
                id=upload_id, meeting_id=meeting_id, owner_id=owner, status="ready",
                filename="synthetic-supplier-note.txt", media_type="text/plain", canonical_text=document,
                sha256=digest, byte_size=len(document.encode()), recipients=list(PROVIDERS),
            ))
            snapshot["selected_attachment_ids"] = [upload_id]
            config = {**config, "input_manifest": [{"id": upload_id, "sha256": digest}]}
        session.add(PreflightRecord(
            id=preflight_id, meeting_id=meeting_id, owner_id=owner, draft_revision=brief.revision,
            draft_hash="a" * 64, configuration_hash="b" * 64, payload={}, expires_at=CLOCK.now() + timedelta(minutes=10),
        ))
        session.flush()
        run = Run(
            id=run_id, meeting_id=meeting_id, owner_id=owner, preflight_id=preflight_id,
            input_snapshot=snapshot, configuration=config, initial_admission_expires_at=CLOCK.now() + timedelta(minutes=30),
        )
        session.add(run)
        session.flush()
        enqueue(session, run)
    return run_id


def _retry_offset(run, step_id, fallback):
    controls = run.configuration.get("step_dispatch", {})
    value = controls.get(step_id, {}).get("not_before")
    return CLOCK.to_offset(datetime.fromisoformat(value)) if value else fallback


def _drive(factory, run_id, registry):
    """Dispatch ready steps, then settle each receipt at its causal due time."""
    confirmations = 0
    with TransportScheduler(CLOCK) as scheduler:
        for _ in range(240):
            # Retire already-due receipts before dispatching their dependents.
            if scheduler.next_due is not None and scheduler.next_due <= CLOCK.offset:
                scheduler.resume_next()
                continue
            with factory.begin() as session:
                run = lock_work_run(session, run_id)
                if run.status == "awaiting_input" and confirmations < 2:
                    confirmations += 1
                    run.status, run.stage = "queued", "proposals"
                    run.resumption_expires_at = CLOCK.now() + timedelta(minutes=30)
                if run.status in {"queued", "running"} and not scheduler.active_steps:
                    advance_run(session, run)

            with factory() as session:
                run = session.get(Run, run_id)
                slot_order = case(PROVIDER_ORDER, value=Step.role_slot_id, else_=len(PROVIDER_ORDER))
                pending = list(session.scalars(select(Step.id).where(Step.run_id == run_id, Step.status == "pending")
                                               .order_by(Step.created_at, slot_order, Step.id)))
                scheduled = [(step_id, _retry_offset(run, step_id, CLOCK.offset))
                             for step_id in pending if step_id not in scheduler.active_steps]
                terminal = run.status in TERMINAL or (not pending and run.status == "awaiting_input")

            # A terminal run may still have authorized requests in flight. Their
            # real workers must persist fenced receipts before collection.
            if terminal:
                if scheduler.next_due is None:
                    return
                scheduler.resume_next()
                continue
            ready = [step_id for step_id, due in scheduled if due <= CLOCK.offset]
            if ready:
                for step_id in ready:
                    scheduler.start(step_id, lambda step_id=step_id: execute_step(
                        step_id, session_factory=factory, adapter_registry=registry))
                continue
            next_retry = min((due for _, due in scheduled), default=None)
            next_response = scheduler.next_due
            if next_response is not None and (next_retry is None or next_response <= next_retry):
                scheduler.resume_next()
            elif next_retry is not None:
                CLOCK.offset = max(CLOCK.offset, next_retry)
            else:
                raise RuntimeError("Synthetic meeting has no pending work or transport receipt")
    raise RuntimeError("Synthetic meeting did not settle in 240 scheduler events")


def run_meeting(brief, registry, exchanges, config, *, document=None):
    if set(registry) != set(PROVIDERS) or any(
        not isinstance(adapter, HTTPProvider) or not isinstance(adapter.transport, httpx.MockTransport)
        for adapter in registry.values()
    ):
        raise ValueError("Tier 0 requires a mock transport for every provider")
    CLOCK.offset = 0.0
    with TemporaryDirectory(prefix="round-robin-tier0-") as directory:
        scratch = Path(directory)
        engine = create_engine(f"sqlite:///{scratch / 'meeting.sqlite'}", connect_args={"check_same_thread": False})
        try:
            Base.metadata.create_all(engine)
            factory = sessionmaker(engine, class_=_MeetingSession, expire_on_commit=False, info={
                "artifact_directory": scratch / "artifacts",
                "durability_control_directory": scratch / "durability-control",
            })
            run_id = _seed(factory, brief, config, document)
            _drive(factory, run_id, registry)
            return _collect(factory, run_id, exchanges)
        finally:
            engine.dispose()


def _collect(factory, run_id, exchanges):
    with factory() as session:
        run = session.get(Run, run_id)
        steps = list(session.scalars(select(Step).where(Step.run_id == run_id)))
        report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id).order_by(
            ReportVersion.version.desc()).limit(1))
        events = list(session.scalars(select(Event).where(Event.run_id == run_id).order_by(Event.sequence)))
        failure_codes = Counter(
            f"{event.payload.get('stage')}:{event.payload.get('error_code')}"
            for event in events if event.event_type == "step.failed"
        )
        attempts = list(session.scalars(select(Attempt).where(Attempt.run_id == run_id)))
        operations = list(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id)))
        ledger = {operation.id: operation for operation in operations}
        stage_by_step = {step.id: step.stage for step in steps}
        attempt_timings = [{
            "stage": stage_by_step[attempt.step_id],
            "provider": attempt.provider,
            "authorized_at": CLOCK.to_offset(attempt.authorized_at),
            "completed_at": CLOCK.to_offset(attempt.completed_at) if attempt.completed_at is not None else None,
            "ledger_authorized_at": CLOCK.to_offset(ledger[attempt.id].authorized_at) if attempt.id in ledger else None,
        } for attempt in attempts]
        committed = [(step.result_json or {}).get("output", {}) for step in steps if step.stage == "proposal"]
        snapshot = run.configuration.get("resolved_brief") or run.input_snapshot
        cells = len(committed) * len(snapshot["options"]) * len(snapshot["hard_requirements"])
        return {
            "status": run.status,
            "stop_reason": run.stop_reason,
            "active_seconds": run.active_seconds,
            "calls": sum(step.calls for step in steps),
            "attempts": len(attempts),
            "attempt_timings": attempt_timings,
            "commit_active_offsets": [CLOCK.to_offset(event.created_at) for event in events
                                      if event.event_type == "content.committed"],
            "published_at": CLOCK.to_offset(report.created_at) if report is not None else None,
            "http_requests": len(exchanges),
            "repair_calls": sum(exchange["repair"] for exchange in exchanges),
            "failure_codes": dict(failure_codes),
            "possible_assessments": cells,
            "committed_assessments": sum(len(output.get("constraints", ())) for output in committed),
            "recommendation": ((report.content.get("recommendation") or {}).get("option_id") if report else None),
            "has_valid_synthesis": bool(report and report.content.get("assessment", {}).get("synthesis_valid") is True),
            "unknown_operations": sum(op.status == "unknown" for op in operations),
            "unsettled_operations": sum(op.status == "reserved" and op.kind != "finish_hold" for op in operations),
        }
