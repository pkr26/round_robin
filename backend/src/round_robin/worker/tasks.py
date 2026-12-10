"""One upstream call per task, with immutable authorization committed first."""

from contextlib import ExitStack
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta
import hashlib
import json
import threading
import time

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from round_robin.database.models import Attempt, BudgetOperation, DeletionRecord, EvidenceRecord, Meeting, Outbox, Run, Step, utcnow
from round_robin.database.record_integrity import seal_step
from round_robin.database.services import append_event, enqueue, new_id
from round_robin.database.session import SessionLocal
from round_robin.operations.durability import guard_authorization_commit
from round_robin.orchestration.saved_state import SavedStateUnreadable, read_saved_step, read_saved_steps
from round_robin.orchestration.admission import ReceiptCutoffPending, capacity_delay_seconds, check_eligible, lock_work_run, provider_capacity_available
from round_robin.orchestration.budget import PAUSE_REASONS, BudgetDenied, active_elapsed, amount, authorize_operation, aware, reconcile_operation, remaining_active
from round_robin.orchestration.configuration import OperatorConfigurationReadFailed
from round_robin.orchestration.controller import advance_run, finalize_run, guard_run_progress, intake_evidence_view, validated_evidence
from round_robin.orchestration.circuits import before_attempt, record_outcome
from round_robin.orchestration.policies import final_role_recovery_inputs, plan_recovery
from round_robin.orchestration.deadline_policy import request_timeout_seconds, useful_deadline_seconds
from round_robin.providers.base import ProviderFailure, ProviderRequest, receipt_provenance
from round_robin.providers.advisory import configured_advisory_policy
from round_robin.providers.context import configured_context_policy
from round_robin.providers.http import configured_provider
from round_robin.providers.final_roles import final_role_failover_enabled
from round_robin.providers.inference import (
    FINAL_LEASE_SECONDS,
    ORDINARY_LEASE_SECONDS,
    ORDINARY_REQUEST_SECONDS,
    PERSISTENCE_MARGIN_SECONDS,
    TASK_HARD_LIMIT_SECONDS,
    TASK_SOFT_LIMIT_SECONDS,
    inference_enabled,
    inference_settings,
    next_inference_retry,
)
from .app import celery_app


def _saved_packet_digest(value):
    """Compare JSON identity without exposing packet contents in diagnostics."""
    try:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, UnicodeEncodeError, RecursionError):
        return None
    return hashlib.sha256(encoded).digest()


def build_request(session, run, step):
    brief = run.configuration.get("resolved_brief", run.input_snapshot)
    evidence = validated_evidence(session, run)
    if step.stage == "intake" and not run.configuration.get("evidence_prepared"):
        brief, evidence = intake_evidence_view(session, run)
    from round_robin.research.reuse import claim_packet
    from round_robin.research.claims import ClaimRejected
    try:
        claims = claim_packet(session, run, imported_only=step.stage == "proposal")
    except (ClaimRejected, ValueError):
        raise BudgetDenied("claim_integrity_failed") from None
    peers = []
    if step.stage in {"synthesis", "audit"}:
        prior_steps = list(session.scalars(select(Step).where(Step.run_id == run.id, Step.status == "succeeded").order_by(Step.stage_iteration, Step.created_at, Step.id)))
        selected = [prior for prior in prior_steps if prior.stage == "proposal"]
        for stage in (["synthesis"] if step.stage == "audit" else ["synthesis", "audit"] if step.stage_iteration > 0 else []):
            latest = next((prior for prior in reversed(prior_steps) if prior.stage == stage), None)
            if latest is not None:
                selected.append(latest)
        peers = [{"id": prior.id, "provider": prior.provider, "stage": prior.stage, "output": prior.result_json["output"]} for prior in selected]
    from round_robin.orchestration.reporting import comparison_as_of, comparison_data
    from round_robin.schemas.briefs import DraftBrief
    dispatched_at = utcnow()
    cost_as_of = comparison_as_of(run, at=dispatched_at)
    _, calculations = comparison_data(DraftBrief.model_validate(brief), as_of=cost_as_of)
    from round_robin.research.discussion import current_assessments, current_packet_sources, open_objection_packet
    evidence, claims = current_packet_sources(brief, evidence, calculations, claims, cost_as_of)
    references = {record["id"] for record in evidence} | {calculation["id"] for calculation in calculations} | {peer["id"] for peer in peers} | {claim["id"] for claim in claims}
    control = run.configuration.get("step_dispatch", {}).get(step.id, {})
    profiled = inference_enabled(run.configuration)
    truncation_retry = (profiled and step.calls > 0 and step.error_code == "truncated"
                        and "inference_retry" in control)
    retry = control["inference_retry"] if truncation_retry else None
    if truncation_retry and retry is None:
        raise ProviderFailure("truncated", may_have_sent=False)
    settings = inference_settings(run.configuration, step.provider if profiled else None, step.stage, retry=retry)
    issues = [] if step.stage in {"proposal", "intake"} else open_objection_packet(session, run)
    assessments = current_assessments(run, {item["id"]: item for item in evidence}, now=dispatched_at)
    # A queued retry can lose active time after it was scheduled. Check the
    # whole request window again before transferring any finish allowance.
    # Bind the remaining-active allowance before construction can consume it.
    # This existing local deadline is excluded from saved packets and hashes.
    window_sampled_at = time.monotonic()
    timeout = request_timeout_seconds(run.configuration, step.stage, step.provider,
                                      remaining_active(run), retry=step.calls > 0)
    try:
        context_policy = configured_context_policy(run.configuration)
        advisory_policy = configured_advisory_policy(run.configuration)
    except ValueError:
        raise ProviderFailure("invalid_request_limits", retryable=False, may_have_sent=False) from None
    return ProviderRequest(run.id, step.id, step.stage, step.role_slot_id, brief, evidence, peers, frozenset(references),
        settings.max_output_tokens, timeout, step.calls > 0 and step.error_code in {"schema_invalid", "malformed_response", "invalid_reference"},
        tuple(calculations), tuple(claims), cost_as_of=cost_as_of.isoformat(),
        repair_diagnostics=tuple(control.get("repair_diagnostics", [])), open_objections=tuple(issues),
        assessments=tuple(assessments), reasoning_effort=settings.reasoning_effort, stream=settings.stream,
        truncation_retry=truncation_retry, real_model_policy=context_policy, advisory_policy=advisory_policy,
        deadline_monotonic=window_sampled_at + timeout)


def _execution_lease_seconds(configuration, provider, stage):
    if inference_settings(configuration, provider, stage).timeout_seconds > ORDINARY_REQUEST_SECONDS:
        return FINAL_LEASE_SECONDS
    return ORDINARY_LEASE_SECONDS


def _send_window_open(deadline, lease_cutoff, minimum_seconds=0):
    return (deadline - time.monotonic() >= minimum_seconds
            and (lease_cutoff - utcnow()).total_seconds() >= minimum_seconds)


def _queue_progress(session, run, *, kind="advance", reason=None, progress=None):
    payload = {"run_id": run.id}
    execution_fence = recovery_generation = None
    if kind == "finalize":
        execution_fence, recovery_generation = run.execution_fence, run.recovery_generation
        payload.update(execution_fence=execution_fence, recovery_generation=recovery_generation)
    if reason is not None:
        payload["reason"] = reason
    enqueue(session, run, kind, payload=payload)
    if progress is not None:
        progress.append((run.id, kind, reason, execution_fence, recovery_generation))


def _recover_progress(session, run, progress):
    """Recover only intentions visible with a freshly confirmed receipt."""
    work = session.scalars(select(Outbox).where(Outbox.run_id == run.id,
        Outbox.kind.in_(["advance", "finalize"]), Outbox.status.in_(["pending", "published"]))
        .order_by(Outbox.kind.desc(), Outbox.due_at, Outbox.id))
    for item in work:
        progress.append((run.id, item.kind, item.payload.get("reason"),
            item.payload.get("execution_fence"), item.payload.get("recovery_generation")))


def _finalization_matches(run, execution_fence, recovery_generation):
    return (type(execution_fence) is int and type(recovery_generation) is int
        and execution_fence == run.execution_fence and recovery_generation == run.recovery_generation)


def _progress_committed_run(run_id, kind, reason, *, session_factory, execution_fence=None, recovery_generation=None):
    """Eagerly consume a durable intention only after its transaction closed."""
    try:
        with session_factory() as session, session.begin():
            run = lock_work_run(session, run_id)
            if run:
                if kind == "finalize" and not _finalization_matches(run, execution_fence, recovery_generation):
                    return
                with guard_run_progress(session, run):
                    if kind == "finalize":
                        finalize_run(session, run, reason=None if run.status in {"cancel_requested", "cancelled"} else reason)
                    else:
                        advance_run(session, run)
    except (SQLAlchemyError, BudgetDenied):
        # The committed outbox intention remains recoverable. Do not repeat a
        # provider call or claim that this progress transaction was confirmed.
        pass


def _settle_failure(session, run, step, failure, *, request=None, progress=None):
    step.error_code = failure.code
    controls = dict(run.configuration.get("step_dispatch", {}))
    old = controls.get(step.id, {})
    final_failover = final_role_failover_enabled(run.configuration) and step.stage in {"synthesis", "audit"}
    if final_failover:
        # A circuit refusal has no Attempt, so remember it before changing
        # ownership. Preserve this history even when recovery is terminal.
        old = {**old, "failed_providers": sorted(set(old.get("failed_providers", [])) | {step.provider})}
        old.pop("inference_retry", None)
        controls[step.id] = old
        run.configuration = {**run.configuration, "step_dispatch": controls}
    recovery_failure = failure
    token_limit = (request is not None and failure.code == "truncated"
                   and failure.token_limit and inference_enabled(run.configuration))
    if token_limit and not final_failover:
        candidate = None
        if not request.truncation_retry:
            candidate = next_inference_retry(run.configuration, step.provider, step.stage, request, failure.usage)
        old = {**old, "inference_retry": candidate}
        controls[step.id] = old
        run.configuration = {**run.configuration, "step_dispatch": controls}
        if candidate is None:
            recovery_failure = ProviderFailure(failure.code)
    logical_steps = read_saved_steps(session, select(Step).where(Step.run_id == run.id, Step.stage == step.stage, Step.round == step.round, Step.role_slot_id == step.role_slot_id))
    if final_failover:
        inputs = final_role_recovery_inputs(session, run, step, steps=logical_steps)
        old = {**old, "failed_providers": sorted(inputs["failed_providers"])}
        controls[step.id] = old
        run.configuration = {**run.configuration, "step_dispatch": controls}
    else:
        inputs = {
            "synthesizer": session.scalar(select(Step.provider).where(Step.run_id == run.id, Step.stage == "synthesis", Step.status == "succeeded").order_by(Step.stage_iteration.desc()).limit(1)),
            "logical_calls": sum(prior.calls for prior in logical_steps),
            "logical_claims": sum(prior.infrastructure_claims for prior in logical_steps),
        }
    recovery = plan_recovery(run, step, recovery_failure, **inputs,
        capacity_delay_seconds=capacity_delay_seconds(session, exclude_run_id=run.id))
    step.lease_owner, step.lease_expires_at = None, None
    if recovery.retry:
        step.status = "pending"
        due = utcnow() + timedelta(seconds=recovery.delay_seconds)
        diagnostics = getattr(failure, "diagnostics", ())
        dispatch = {"generation": old.get("generation", 0) + 1, "not_before": due.isoformat(),
                    "repair_diagnostics": list(diagnostics)[:12] or [{"code": failure.code, "path": "$"}]}
        if final_failover:
            dispatch["failed_providers"] = old["failed_providers"]
        elif token_limit:
            dispatch["inference_retry"] = old["inference_retry"]
        controls[step.id] = dispatch
        run.configuration = {**run.configuration, "step_dispatch": controls}
        if recovery.fallback_provider:
            original = step.provider
            step.provider = recovery.fallback_provider
            append_event(session, run, "role.reassigned", {"step_id": step.id, "original_provider": original, "provider": step.provider, "reason": failure.code})
        enqueue(session, run, "execute", step_id=step.id, due_at=due)
        append_event(session, run, "step.retry_scheduled", {"step_id": step.id, "error_code": failure.code, "calls_used": step.calls, "retry_after_seconds": recovery.delay_seconds})
    else:
        step.status = "failed"
        append_event(session, run, "step.failed", {"step_id": step.id, "stage": step.stage, "provider": step.provider, "error_code": failure.code})
        if recovery.clock_regressed:
            # The current interval cannot be measured honestly even if wall
            # time catches up before finalization. Retain only counted time.
            run.active_started_at = None
            run.configuration = {**run.configuration, "active_clock_invalid": True}
            _queue_progress(session, run, kind="finalize", reason="clock_regression", progress=progress)
        else:
            _queue_progress(session, run, progress=progress)


class _StepIdentityChanged(Exception):
    """A post-send step no longer has the authorization-bound identity."""


class _AuthorizationWindowExpired(Exception):
    """Roll back the outer transaction after its authorization savepoint released."""


def _heartbeat(step_id, token, session_factory, stop, lease_seconds=None):
    while not stop.wait(10):
        try:
            with session_factory() as session, ExitStack() as commit_guard, session.begin():
                snapshot = read_saved_step(session, select(Step).where(Step.id == step_id))
                if not snapshot:
                    return
                run = lock_work_run(session, snapshot.run_id)
                if not run:
                    return
                step = read_saved_step(session, select(Step).where(Step.id == step_id, Step.run_id == run.id).with_for_update().execution_options(populate_existing=True))
                if not step or step.lease_owner != token or step.status != "authorized" or run.status != "running":
                    return
                check_eligible(session, run)
                commit_guard.enter_context(guard_authorization_commit(session))
                duration = lease_seconds or _execution_lease_seconds(run.configuration, step.provider, step.stage)
                step.lease_expires_at = utcnow() + timedelta(seconds=duration)
        except (SQLAlchemyError, BudgetDenied, SavedStateUnreadable):
            # Failure to prove authority must not extend a lease.
            return


def _wait_for_receipt_cutoff(session_info, deadline):
    """Observe marker publication or writer release outside the receipt transaction."""
    from round_robin.configuration import settings
    from round_robin.operations.durability import control_path, marker_cutoff_snapshot

    directory = control_path(session_info.get("artifact_directory", settings.artifact_directory),
                             session_info.get("durability_control_directory"))
    while time.monotonic() < deadline:
        try:
            _, _, cutoff_pending = marker_cutoff_snapshot(directory, database_gate=True)
        except (ValueError, OSError, TypeError, KeyError):
            return
        # A durable marker can still be ahead of the previous wall sample.
        time.sleep(max(0, min(0.25, deadline - time.monotonic())))
        if not cutoff_pending:
            return


def execute_step(step_id: str, *, session_factory=SessionLocal, adapter_registry=None, dispatch_generation=None):
    progress = []
    outcome = _execute_step(step_id, session_factory=session_factory, adapter_registry=adapter_registry,
                            dispatch_generation=dispatch_generation, progress=progress)
    # These outcomes returned through an acknowledged transaction commit. In
    # particular, neither authorization nor receipt uncertainty may advance.
    if outcome["status"] in {"provider_blocked", "cancelled", "policy_skipped", "policy_blocked", "persisted", "late_result_fenced", "already_persisted", "late_usage_reconciled"}:
        for run_id, kind, reason, execution_fence, recovery_generation in dict.fromkeys(progress):
            _progress_committed_run(run_id, kind, reason, session_factory=session_factory,
                execution_fence=execution_fence, recovery_generation=recovery_generation)
    return outcome


def _execute_step(step_id: str, *, session_factory, adapter_registry, dispatch_generation, progress):
    task_started = time.monotonic()
    token, attempt_id = new_id("lease"), new_id("attempt")
    provider = request = None
    work_run_id = None
    try:
        with session_factory() as session, ExitStack() as commit_guard, session.begin():
            snapshot = read_saved_step(session, select(Step).where(Step.id == step_id))
            if snapshot is None:
                return {"status": "missing"}
            work_run_id = snapshot.run_id
            run = lock_work_run(session, snapshot.run_id)
            if not run:
                return {"status": "settled"}
            step = read_saved_step(session, select(Step).where(Step.id == step_id, Step.run_id == run.id).with_for_update().execution_options(populate_existing=True))
            if not step:
                return {"status": "scope_unavailable"}
            if step.status in {"succeeded", "failed", "skipped"}:
                return {"status": "settled"}
            if step.status in {"claimed", "authorized"}:
                return {"status": "already_claimed"}
            control = run.configuration.get("step_dispatch", {}).get(step.id, {})
            if dispatch_generation is not None and dispatch_generation != control.get("generation", 0):
                return {"status": "stale_dispatch_generation"}
            if control.get("not_before") and aware(datetime.fromisoformat(control["not_before"])) > utcnow():
                return {"status": "retry_wait", "not_before": control["not_before"]}
            try:
                configuration_expiry = check_eligible(session, run, require_resolved_cutoff=True)
                if run.status != "running":
                    return {"status": "admission_wait"}
                if step.generation != run.recovery_generation:
                    return {"status": "stale_generation"}
                if step.stage_iteration != run.configuration.get("stage_iteration", 0):
                    return {"status": "stale_iteration"}
                expected_stage = "proposal" if run.stage == "proposals" else run.stage
                if expected_stage != step.stage:
                    return {"status": "wrong_stage"}
                if step.stage == "proposal" and run.configuration.get("research_state") in {"pending", "running"}:
                    enqueue(session, run, "execute", step_id=step.id, due_at=utcnow() + timedelta(seconds=2))
                    return {"status": "research_wait"}
                logical_role_steps = list(session.scalars(select(Step).where(Step.run_id == run.id, Step.stage == step.stage, Step.round == step.round, Step.role_slot_id == step.role_slot_id)))
                if sum(prior.infrastructure_claims for prior in logical_role_steps) >= 3:
                    raise BudgetDenied("infrastructure_claim_limit")
                if not provider_capacity_available(session, step.provider, mandatory=step.stage in {"synthesis", "audit"}):
                    enqueue(session, run, "execute", step_id=step.id, due_at=utcnow() + timedelta(seconds=2))
                    return {"status": "capacity_wait"}
                if step.stage == "audit":
                    synthesizer = session.scalar(select(Step.provider).where(Step.run_id == run.id, Step.stage == "synthesis", Step.status == "succeeded", Step.stage_iteration == step.stage_iteration).limit(1))
                    if synthesizer is None or step.provider == synthesizer:
                        raise BudgetDenied("independent_auditor_unavailable")
                step.infrastructure_claims += 1
                step.status, step.lease_owner = "claimed", token
                lease_seconds = _execution_lease_seconds(run.configuration, step.provider, step.stage)
                claimed_at = time.monotonic()
                step.lease_expires_at = utcnow() + timedelta(seconds=lease_seconds)
                lease_cutoff = step.lease_expires_at - timedelta(seconds=PERSISTENCE_MARGIN_SECONDS)
                request = build_request(session, run, step)
                observed = time.monotonic()
                request_deadline = min(request.deadline_monotonic,
                                       task_started + TASK_SOFT_LIMIT_SECONDS - PERSISTENCE_MARGIN_SECONDS,
                                       claimed_at + lease_seconds - PERSISTENCE_MARGIN_SECONDS)
                useful_seconds = useful_deadline_seconds(run.configuration, step.stage)
                if not _send_window_open(request_deadline, lease_cutoff, useful_seconds):
                    raise BudgetDenied("finish_time_reserve")
                if lease_seconds == FINAL_LEASE_SECONDS:
                    request = replace(request, timeout_seconds=min(request.timeout_seconds, request_deadline - observed))
                provider = adapter_registry[step.provider] if adapter_registry is not None else configured_provider(step.provider, run.configuration)
                bound = provider.conservative_bound(request)
                # A denied authorization must not commit a phantom half-open
                # probe or any partial ledger changes made while checking it.
                with session.begin_nested():
                    if not _send_window_open(request_deadline, lease_cutoff, useful_seconds):
                        raise BudgetDenied("finish_time_reserve")
                    before_attempt(session, run, step.provider, execution_lease_seconds=lease_seconds)
                    if not _send_window_open(request_deadline, lease_cutoff, useful_seconds):
                        raise BudgetDenied("finish_time_reserve")
                    operation = authorize_operation(session, run, attempt_id, "model", bound, step=step,
                        finish_role=step.stage if step.stage in {"synthesis", "audit"} else None,
                        execution_lease_seconds=lease_seconds if lease_seconds == FINAL_LEASE_SECONDS else None)
                    if not _send_window_open(request_deadline, lease_cutoff, useful_seconds):
                        raise BudgetDenied("finish_time_reserve")
                step.status = "authorized"
                authorized_request = deepcopy(request.packet())
                authorized_request_digest = _saved_packet_digest(authorized_request)
                if authorized_request_digest is None:
                    raise BudgetDenied("invalid_saved_request")
                authorized_configuration = {"execution_fence": run.execution_fence, "model": provider.model, "mode": run.configuration.get("mode", "simulated"), "pricing_version": run.configuration.get("pricing", {}).get(step.provider, {}).get("version"), "round": step.round, "stage_iteration": step.stage_iteration}
                if inference_enabled(run.configuration):
                    authorized_configuration.update(max_output_tokens=request.max_output_tokens,
                        timeout_seconds=request.timeout_seconds, reasoning_effort=request.reasoning_effort,
                        stream=request.stream, truncation_retry=request.truncation_retry)
                if request.real_model_policy is not None:
                    authorized_configuration["real_model_policy"] = request.real_model_policy
                if request.advisory_policy is not None:
                    authorized_configuration["advisory_policy"] = request.advisory_policy
                if final_role_failover_enabled(run.configuration):
                    authorized_configuration["final_role_policy"] = run.configuration["final_role_policy"]
                if configuration_expiry is not None:
                    authorized_configuration.update(
                        operator_configuration_hash=run.configuration["operator_configuration_hash"],
                        operator_configuration_expires_at=configuration_expiry.isoformat(),
                    )
                authorized_configuration_digest = _saved_packet_digest(authorized_configuration)
                if authorized_configuration_digest is None:
                    raise BudgetDenied("invalid_saved_request")
                attempt = Attempt(id=attempt_id, run_id=run.id, step_id=step.id, provider=step.provider, status="authorized", authorization_epoch=run.deployment_epoch, recovery_generation=run.recovery_generation, lease_owner=token, reserved_usd=str(bound), usage_certainty="reserved", request_json=authorized_request, configuration=authorized_configuration)
                if lease_seconds == FINAL_LEASE_SECONDS:
                    attempt.authorized_at = operation.authorized_at
                    step.lease_expires_at = aware(operation.authorized_at) + timedelta(seconds=lease_seconds)
                session.add(attempt)
                authorization_identity = (run.id, run.owner_id, step.id, step.provider, str(bound), run.execution_fence, run.deployment_epoch, run.recovery_generation, token, step.stage_iteration, step.round)
                append_event(session, run, "attempt.authorized", {"attempt_id": attempt_id, "step_id": step.id, "provider": step.provider, "reserved_usd": str(bound), "calls_used": step.calls})
                commit_guard.enter_context(guard_authorization_commit(session))
                session.flush()
                if not _send_window_open(request_deadline, lease_cutoff, useful_seconds):
                    raise _AuthorizationWindowExpired
            except ProviderFailure as failure:
                with guard_authorization_commit(session):
                    _settle_failure(session, run, step, failure, progress=progress)
                # Recovery planning also reads the active clock. A newly
                # pending cutoff can invalidate the plan before it commits.
                commit_guard.enter_context(guard_authorization_commit(session))
                return {"status": "provider_blocked", "code": failure.code}
            except BudgetDenied as exc:
                code = str(exc)
                if run.status == "cancel_requested":
                    _queue_progress(session, run, kind="finalize", progress=progress)
                    return {"status": "cancelled"}
                if code in PAUSE_REASONS:
                    # Roll back the entire unsent preparation, including a
                    # partial claim or finishing-hold transfer. Capture the
                    # pause separately only after that rollback is complete.
                    raise
                if code in {"active_deadline_exceeded", "finish_time_reserve"}:
                    # Preparation may have crossed the time boundary while a
                    # writer was defining the earlier outage cutoff.
                    commit_guard.enter_context(guard_authorization_commit(session))
                if step.stage == "proposal" and (
                    code in {"finish_call_reserve", "finish_time_reserve", "run_budget_exhausted",
                             "owner_daily_budget_exhausted", "owner_monthly_budget_exhausted",
                             "deployment_daily_budget_exhausted", "deployment_monthly_budget_exhausted"}
                    or isinstance(exc, OperatorConfigurationReadFailed)
                ):
                    step.status, step.error_code = "skipped", code
                    step.lease_owner, step.lease_expires_at = None, None
                    append_event(session, run, "step.skipped", {"step_id": step.id, "stage": step.stage, "provider": step.provider, "error_code": code})
                    _queue_progress(session, run, progress=progress)
                    return {"status": "policy_skipped", "code": code}
                step.status, step.error_code = "failed", code
                step.lease_owner, step.lease_expires_at = None, None
                _queue_progress(session, run, kind="finalize", reason=code, progress=progress)
                return {"status": "policy_blocked", "code": code}
        # COMMIT has acknowledged immutable authorization before this boundary.
    except _AuthorizationWindowExpired:
        return {"status": "authorization_expired"}
    except BudgetDenied as error:
        if str(error) not in PAUSE_REASONS:
            raise
        try:
            with session_factory() as session, session.begin():
                paused_run = lock_work_run(session, work_run_id)
                if paused_run:
                    from round_robin.orchestration.pauses import sync_durability_pause
                    sync_durability_pause(session, paused_run)
        except SQLAlchemyError:
            # The independent marker still blocks dispatch. Recovery captures
            # its original cutoff when database writes are available again.
            pass
        return {"status": "dispatch_paused"}
    except SavedStateUnreadable:
        return {"status": "saved_state_unavailable"}
    except SQLAlchemyError:
        return {"status": "authorization_unconfirmed"}
    stop = threading.Event()
    heartbeat = threading.Thread(target=_heartbeat, args=(step_id, token, session_factory, stop, lease_seconds), daemon=True)
    result, failure = None, None
    heartbeat_started = False
    try:
        try:
            heartbeat.start()
            heartbeat_started = True
        except RuntimeError:
            raise ProviderFailure("worker_heartbeat_unavailable", may_have_sent=False)
        timeout = request_deadline - time.monotonic()
        if not _send_window_open(request_deadline, lease_cutoff, useful_seconds):
            raise ProviderFailure("timeout", retryable=True, may_have_sent=False)
        provider_timeout = min(request.timeout_seconds, timeout) if lease_seconds == FINAL_LEASE_SECONDS else request.timeout_seconds
        request = replace(request, timeout_seconds=provider_timeout,
                          deadline_monotonic=request_deadline,
                          send_window_open=lambda: _send_window_open(request_deadline, lease_cutoff, useful_seconds))
        result = provider.generate(request)
    except ProviderFailure as exc:
        failure = exc
    except BaseException as exc:
        # Soft task limits/unclassified adapter errors do not imply a free call.
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        failure = ProviderFailure("unclassified_provider_failure")
    finally:
        stop.set()
        if heartbeat_started:
            heartbeat.join(timeout=1)
    persistence_deadline = time.monotonic() + 18
    persistence_failures = 0
    # Receipt evidence survives content admission, rejection and SAVEPOINT
    # rollback. The authorized alias never supplies a reported model.
    provenance = receipt_provenance(result if result else failure,
                                    requested_model=authorized_configuration.get("model"))
    while True:
        # A failed transaction must not leak a rolled-back intention into a
        # later successful attempt that follows a different receipt path.
        progress.clear()
        try:
            with session_factory() as session, ExitStack() as receipt_commit, session.begin():
                snapshot = session.get(Attempt, attempt_id)
                if snapshot is None or snapshot.run_id != authorization_identity[0]:
                    return {"status": "persistence_unconfirmed", "attempt_id": attempt_id}
                run = lock_work_run(session, snapshot.run_id)
                step_identity = session.execute(select(Step.id, Step.run_id).where(Step.id == step_id, Step.run_id == authorization_identity[0]).with_for_update()).one_or_none()
                attempt = session.scalar(select(Attempt).where(Attempt.id == attempt_id).with_for_update().execution_options(populate_existing=True))
                ledger = session.scalar(select(BudgetOperation).where(BudgetOperation.id == attempt_id).with_for_update().execution_options(populate_existing=True))
                run_id, owner_id, saved_step_id, saved_provider, saved_bound, fence, epoch, generation, lease, iteration, saved_round = authorization_identity
                meeting = session.get(Meeting, run.meeting_id) if run else None
                deletion = session.get(DeletionRecord, run.meeting_id) if run else None
                deleted_redacted = bool(
                    run and meeting and deletion and meeting.owner_id == owner_id and meeting.deleted_at
                    and deletion.owner_id == owner_id and deletion.meeting_id == meeting.id
                    and deletion.execution_fence == meeting.execution_fence and deletion.status in {"pending", "purged"}
                    and run.status == "cancelled" and run.stop_reason == "meeting_deleted"
                    and run.execution_fence > fence and isinstance(run.configuration, dict) and run.configuration.get("deleted") is True
                    and attempt and attempt.request_json == {} and attempt.configuration == {} and attempt.response_json is None
                )
                if (not run or run.id != run_id or run.owner_id != owner_id or not step_identity or step_identity.id != saved_step_id or step_identity.run_id != run_id
                        or not attempt or attempt.run_id != run_id or attempt.step_id != saved_step_id or attempt.provider != saved_provider
                        or attempt.reserved_usd != saved_bound or attempt.authorization_epoch != epoch
                        or attempt.recovery_generation != generation or attempt.lease_owner != lease
                        or (not deleted_redacted and (_saved_packet_digest(attempt.configuration) != authorized_configuration_digest
                            or attempt.configuration.get("execution_fence") != fence or _saved_packet_digest(attempt.request_json) != authorized_request_digest))
                        or not ledger or ledger.run_id != run_id or ledger.owner_id != owner_id or ledger.kind != "model"
                        or ledger.reserved_usd != saved_bound or ledger.status not in {"reserved", "unknown", "settled"}):
                    return {"status": "persistence_unconfirmed", "attempt_id": attempt_id}
                cost = result.cost_usd if result else failure.cost_usd
                certainty = "reported" if cost is not None else "proven_not_sent" if failure and not failure.may_have_sent else "unknown"
                if attempt.completed_at:
                    _recover_progress(session, run, progress)
                    retained_request_id = attempt.provider_request_id or provenance.get("provider_request_id")
                    # Never rewrite an accepted contribution independently of
                    # its matching Step or backfill an immutable saved report.
                    # A late receipt can enrich a non-content settlement only.
                    if not deleted_redacted and (attempt.response_json is None
                            or isinstance(attempt.response_json, dict) and "output" not in attempt.response_json):
                        previous = receipt_provenance(attempt.response_json,
                            requested_model=authorized_configuration.get("model"))
                        # Preserve the first valid observation, including zero;
                        # a later missing or different value cannot replace it.
                        enrichment = {key: previous.get(key) if previous.get(key) is not None else value
                                      for key, value in provenance.items()}
                        column_request_id = receipt_provenance(
                            {"provider_request_id": attempt.provider_request_id},
                            requested_model=authorized_configuration.get("model"),
                        ).get("provider_request_id")
                        previous_request_id = previous.get("provider_request_id")
                        retained_request_id = column_request_id or previous_request_id or provenance.get("provider_request_id")
                        # A source describes its request ID, not another late
                        # receipt. A legacy column can supply the saved ID.
                        previous_source_id = previous_request_id or column_request_id
                        request_id_source = (previous.get("provider_request_id_source")
                            if previous_source_id is not None and previous_source_id == retained_request_id else None)
                        if (request_id_source is None and provenance.get("provider_request_id") is not None
                                and provenance.get("provider_request_id") == retained_request_id):
                            request_id_source = provenance.get("provider_request_id_source")
                        enrichment.update(provider_request_id=retained_request_id,
                                          provider_request_id_source=request_id_source)
                        retained_response = {"content_discarded": True} if attempt.response_json is None else attempt.response_json
                        attempt.response_json = {**retained_response, **enrichment}
                    if attempt.usage_certainty == "unknown" and certainty != "unknown":
                        reconcile_operation(session, attempt_id, cost, certainty)
                        attempt.settled_usd, attempt.usage_certainty = str(cost) if cost is not None else "0", certainty
                        attempt.provider_request_id = retained_request_id
                        return {"status": "late_usage_reconciled"}
                    return {"status": "already_persisted"}
                reconcile_operation(session, attempt_id, cost, certainty)
                attempt.settled_usd = str(cost) if cost is not None else "0" if certainty == "proven_not_sent" else None
                attempt.usage_certainty = certainty
                attempt.provider_request_id = result.provider_request_id if result else failure.provider_request_id
                attempt.completed_at = utcnow()
                attempt.status = "succeeded" if result else "unknown" if certainty == "unknown" else "failed"
                if deleted_redacted:
                    # Deletion intentionally erased the packet and config. The
                    # remaining committed identity supports usage only; never
                    # restore deleted request, response or contribution data.
                    return {"status": "late_result_fenced"}
                try:
                    with session.begin_nested():
                        step = read_saved_step(session, select(Step).where(Step.id == saved_step_id, Step.run_id == run_id).with_for_update().execution_options(populate_existing=True))
                        if step is None:
                            raise _StepIdentityChanged()
                        # A contribution must not extend an unreadable journal.
                        # Usage is already reconciled outside this SAVEPOINT;
                        # the existing unreadable-state handler retains only
                        # the receipt and fences execution if any row is bad.
                        read_saved_steps(session, select(Step).where(Step.run_id == run_id))
                        policy_eligible = True
                        invalid_saved_state = False
                        denial_reason = None
                        try:
                            observed_at = check_eligible(
                                session, run, receipt_commit=receipt_commit, receipt_clock=utcnow,
                                authorized_configuration_hash=authorized_configuration.get("operator_configuration_hash"),
                                authorized_configuration_expires_at=authorized_configuration.get("operator_configuration_expires_at"),
                            )
                        except BudgetDenied as error:
                            if isinstance(error, ReceiptCutoffPending) and time.monotonic() < persistence_deadline:
                                raise
                            denial_reason = str(error)
                            invalid_saved_state = denial_reason in {"invalid_frozen_inputs", "discussion_integrity_failed", "ledger_integrity_failed", "finish_money_reserve"}
                            policy_eligible = False
                        except AttributeError:
                            policy_eligible = False
                        current_authorization = bool(
                            run and meeting and meeting.owner_id == owner_id and not meeting.deleted_at
                            and run.status == "running" and isinstance(run.configuration, dict)
                            and step.status == "authorized" and step.lease_owner == lease == token
                            and step.provider == saved_provider and step.stage == request.stage
                            and step.role_slot_id == request.role_slot and step.round == saved_round
                            and step.stage == ("proposal" if run.stage == "proposals" else run.stage)
                            and step.stage_iteration == iteration == run.configuration.get("stage_iteration", 0)
                            and step.generation == run.recovery_generation == generation
                            and run.deployment_epoch == epoch and run.execution_fence == fence
                        )
                        try:
                            eligible = bool(policy_eligible and current_authorization
                                and step.lease_expires_at and aware(step.lease_expires_at) > utcnow()
                                and remaining_active(run, now=observed_at) > 0)
                        except BudgetDenied as error:
                            if str(error) != "clock_regression":
                                raise
                            eligible, denial_reason = False, "clock_regression"
                        content_active = None
                        if eligible and result:
                            try:
                                content_active = active_elapsed(run, now=observed_at)
                            except BudgetDenied as error:
                                if str(error) != "clock_regression":
                                    raise
                                eligible, denial_reason = False, "clock_regression"
                        if denial_reason == "clock_regression" and run and run.status in {"running", "cancel_requested"}:
                            # The already reconciled receipt must commit even when a
                            # later wall-clock read is untrustworthy. Discard content,
                            # fence future work and never schedule a fallback.
                            run.active_started_at = None
                            run.configuration = {**run.configuration, "active_clock_invalid": True}
                            step.status, step.error_code = "failed", failure.code if failure else "clock_regression"
                            step.lease_owner, step.lease_expires_at = None, None
                            attempt.response_json = {**({"error_code": failure.code} if failure else {"content_discarded": True, "usage": result.usage}), **provenance}
                            append_event(session, run, "step.failed", {"step_id": step.id, "stage": step.stage, "provider": step.provider, "error_code": step.error_code})
                            _queue_progress(session, run, kind="finalize", reason=None if run.status == "cancel_requested" else "clock_regression", progress=progress)
                            return {"status": "persisted", "attempt_id": attempt_id}
                        if not eligible:
                            # Late content is not retained on a deleted or fenced run.
                            attempt.response_json = {"content_discarded": True, "usage": result.usage if result and meeting and not meeting.deleted_at else {}, **provenance}
                            # A receipt may finish while new dispatch is paused or
                            # briefly unverifiable. Settle only the original live
                            # authorization; a denied receipt never schedules a retry.
                            if current_authorization:
                                step.status, step.error_code = "failed", denial_reason or "late_result_fenced"
                                step.lease_owner, step.lease_expires_at = None, None
                                append_event(session, run, "step.failed", {"step_id": step.id, "stage": step.stage, "provider": step.provider, "error_code": step.error_code})
                                if not invalid_saved_state:
                                    _queue_progress(session, run, progress=progress)
                            if invalid_saved_state and run and run.status in {"running", "cancel_requested"}:
                                _queue_progress(session, run, kind="finalize", reason=None if run.status == "cancel_requested" else denial_reason, progress=progress)
                            return {"status": "late_result_fenced"}
                        if result:
                            from round_robin.research.reuse import persist_claims
                            from round_robin.research.claims import ClaimRejected
                            try:
                                # Claims and discussion obligations are one contribution.
                                # A rejected obligation cannot leave orphan claim rows.
                                with session.begin_nested():
                                    committed_output = persist_claims(session, run, step, result.output.model_dump(mode="json"), allowed_reference_ids=set(request.allowed_reference_ids), as_of=date.fromisoformat(request.cost_as_of))
                                    from round_robin.research.discussion import persist_discussion
                                    committed_output = persist_discussion(session, run, step, committed_output, allowed_reference_ids=set(request.allowed_reference_ids))
                            except ClaimRejected:
                                failure = ProviderFailure("claim_integrity_failed", cost_usd=result.cost_usd,
                                    usage=result.usage, **provenance)
                                result = None
                                attempt.status = "unknown" if certainty == "unknown" else "failed"
                        if result:
                            record_outcome(session, run, step.provider)
                            step.status, step.error_code = "succeeded", None
                            step.result_json = {"output": committed_output, "usage": result.usage, "simulated": result.simulated, "actual_provider": result.actual_provider, "actual_model": result.actual_model, "attempt_id": attempt_id, **provenance}
                            if result.advisories:
                                step.result_json = {**step.result_json, "advisories": list(result.advisories)}
                                append_event(session, run, "content.advisories_retained", {
                                    "step_id": step.id, "count": len(result.advisories),
                                    "codes": sorted({item["code"] for item in result.advisories}),
                                })
                            attempt.response_json = step.result_json
                            step.lease_owner, step.lease_expires_at = None, None
                            qualifying = bool(not result.simulated and step.stage in {"proposal", "synthesis"} and any(constraint.basis_refs and constraint.reason for constraint in result.output.constraints))
                            try:
                                seal_step(session, run, step, {
                                    "stage": step.stage, "provider": result.actual_provider, "simulated": result.simulated,
                                    "active_seconds": content_active, "qualifying_content": qualifying,
                                })
                            except ValueError:
                                raise SavedStateUnreadable("Committed contribution could not be authenticated") from None
                            _queue_progress(session, run, progress=progress)
                        else:
                            record_outcome(session, run, step.provider, failure)
                            response = {"error_code": failure.code, **provenance}
                            if failure.token_limit and inference_enabled(run.configuration):
                                response["token_limit"] = True
                                response["usage"] = {
                                    key: failure.usage[key] for key in ("output_tokens", "reasoning_tokens")
                                    if type(failure.usage.get(key)) is int and 0 <= failure.usage[key] <= 2 ** 63 - 1
                                }
                            if (inference_enabled(run.configuration) and saved_provider == "openai"
                                    and failure.incomplete_reason in ("max_output_tokens", "content_filter")):
                                response["incomplete_reason"] = failure.incomplete_reason
                            attempt.response_json = response
                            # A retry intention survives a durability pause.
                            # Later execution must pass fresh authorization.
                            _settle_failure(session, run, step, failure, request=request, progress=progress)
                except SavedStateUnreadable:
                    from round_robin.orchestration.controller import fence_unreadable_saved_state
                    fence_unreadable_saved_state(session, run)
                    safe_codes = {"refusal", "authentication", "credit_exhausted", "model_unavailable", "rate_limit", "transient", "provider_rejected_request", "connection_failure", "timeout", "transport_failure", "malformed_response", "schema_invalid", "invalid_reference", "response_limit", "truncated", "unclassified_provider_failure"}
                    provider_code = failure.code if failure and failure.code in safe_codes else "provider_failure" if failure else None
                    attempt.response_json = {"content_discarded": True, "error_code": "saved_state_integrity_failed", "provider_error_code": provider_code, **provenance}
                    return {"status": "receipt_persisted_state_unavailable", "attempt_id": attempt_id}
            return {"status": "persisted", "attempt_id": attempt_id}
        except _StepIdentityChanged:
            return {"status": "persistence_unconfirmed", "attempt_id": attempt_id}
        except ReceiptCutoffPending:
            # The receipt transaction has unwound, so the writer can acquire policy.
            _wait_for_receipt_cutoff(session.info, persistence_deadline)
        except SQLAlchemyError:
            persistence_failures += 1
            remaining = persistence_deadline - time.monotonic()
            if persistence_failures >= 3 or remaining <= 0:
                return {"status": "persistence_unconfirmed", "attempt_id": attempt_id}
            time.sleep(min(0.25 * persistence_failures, remaining))


@celery_app.task(name="round_robin.execute", acks_late=True, soft_time_limit=TASK_SOFT_LIMIT_SECONDS,
                 time_limit=TASK_HARD_LIMIT_SECONDS)
def execute_task(step_id):
    if isinstance(step_id, dict):
        return execute_step(step_id["step_id"], dispatch_generation=step_id["dispatch_generation"])
    return execute_step(step_id)


@celery_app.task(name="round_robin.advance", acks_late=True)
def advance_task(run_id):
    try:
        with SessionLocal() as session, session.begin():
            run = lock_work_run(session, run_id)
            if run:
                with guard_run_progress(session, run):
                    advance_run(session, run)
        return {"status": "advanced"}
    except SQLAlchemyError:
        # Celery must not log SQL parameter bodies containing private briefs.
        return {"status": "database_outcome_unconfirmed"}
    except BudgetDenied:
        return {"status": "policy_outcome_unconfirmed"}


@celery_app.task(name="round_robin.finalize", acks_late=True)
def finalize_task(run_id):
    reason = None
    payload = run_id if isinstance(run_id, dict) else None
    if payload is not None:
        reason = payload.get("reason")
        run_id = payload.get("run_id")
        if not isinstance(run_id, str):
            return {"status": "stale_finalization"}
    try:
        with SessionLocal() as session, session.begin():
            run = lock_work_run(session, run_id)
            if run:
                if payload is not None and not _finalization_matches(run,
                        payload.get("execution_fence"), payload.get("recovery_generation")):
                    return {"status": "stale_finalization"}
                with guard_run_progress(session, run):
                    finalize_run(session, run, reason=None if run.status in {"cancel_requested", "cancelled"} else reason)
        return {"status": "finalized"}
    except SQLAlchemyError:
        return {"status": "database_outcome_unconfirmed"}
    except BudgetDenied:
        return {"status": "policy_outcome_unconfirmed"}
