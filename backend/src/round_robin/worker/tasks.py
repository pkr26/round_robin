"""One upstream call per task, with immutable authorization committed first.

The receipt of a call (attempt, usage and ledger settlement, the step's result and an advance intention in the outbox)
commits in its own transaction before the run moves on. The advance that follows (T3) runs in a transaction of its
own, so its failure can never roll a paid receipt back and stops only its own run (IMPROVEMENT_PLAN 3.4; docs/adr/0003).
"""

from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta
import hashlib
import json
import logging
import math
import re
import threading
import time

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from round_robin.configuration import run_uses_real_model_v0
from round_robin.database.models import Attempt, BudgetOperation, DeletionRecord, EvidenceRecord, Meeting, Run, Step, utcnow
from round_robin.database.services import append_event, enqueue, new_id
from round_robin.database.session import SessionLocal, bound_lock_waits
from round_robin.errors import ENVIRONMENT_ERRORS
from round_robin.orchestration.saved_state import SavedStateUnreadable, read_saved_step, read_saved_steps
from round_robin.orchestration.admission import PAUSES, capacity_delay_seconds, check_eligible, lock_work_run, provider_capacity_available
from round_robin.orchestration.budget import BudgetDenied, active_elapsed, amount, authorize_operation, aware, reconcile_operation, remaining_active
from round_robin.orchestration.controller import advance_run, finalize_cancelled_safely, finalize_run, intake_evidence_view, isolate_transition, validated_evidence
from round_robin.orchestration.circuits import before_attempt, record_outcome
from round_robin.orchestration.council_steps import kept_minutes, kept_opening, minutes_request, opening_request, simulated_advisers
from round_robin.orchestration.council_store import MINUTES, CouncilRunState, is_council
from round_robin.orchestration.policies import plan_recovery, truncation_rung
from round_robin.providers.base import (LEGACY_OUTPUT_TOKENS, LEGACY_TIMEOUT_SECONDS, MAX_OUTPUT_TOKENS_CEILING, REASONING_EFFORTS, STAGE_REQUESTS,
                                        ProviderFailure, ProviderRequest, contribution_footprint, default_effort)
from round_robin.providers.http import configured_provider
from round_robin.providers.scripted_council import CouncilRequest
from round_robin.reports import integrity
from .app import (CLEANUP_SECONDS, MINIMUM_CALL_SECONDS, MODEL_CALL_SOFT_TIME_LIMIT, MODEL_CALL_TIME_LIMIT, ORDINARY_SOFT_TIME_LIMIT,
                  ORDINARY_TIME_LIMIT, PERSISTENCE_SECONDS, WORKER_LOCK_TIMEOUT_SECONDS, celery_app)

logger = logging.getLogger(__name__)

#: A worker's soft time limit says nothing about the run: its transition is retried later, never quarantined.
WORKER_RETRIED = (SoftTimeLimitExceeded,)
#: Rejected content whose retry is a repair that carries the rejection's diagnostics, never the same request again.
REPAIR_CODES = frozenset({"schema_invalid", "malformed_response", "invalid_reference", "missing_audit_result"})
#: Seconds an authorized step's lease runs from its authorization and from each heartbeat beat that renews it. A call may
#: take longer (its stage timeout is up to 240 seconds), so the heartbeat renews the lease while the call is in flight;
#: the lease is not stretched to cover the call, because the capacity estimate counts it (docs/adr/0007).
LEASE_SECONDS = 150
#: Seconds between two heartbeat beats while a call is in flight.
HEARTBEAT_SECONDS = 10
#: The denials that skip a proposal, unsent and unpaid, instead of ending its meeting (worker-dispatch-3;
#: docs/adr/0014). Each concerns this one call only: its reservation does not fit what its run has left, or what its
#: owner or the deployment has left for the day or the month; it would take calls or time protected for the finish; its
#: deadline would be under its stage's minimum viable one (docs/adr/0010); or the operator file could not be read just
#: now. The proposals already sent keep their paid results, unless the operator file stays unreadable: the advance that
#: follows reads it again and then ends the meeting. Otherwise the stage's barrier decides: the synthesis with two or
#: more proposals, insufficient_independent_proposals with fewer. Any other denial except a pause (PAUSES), and any of
#: these at a mandatory step (the intake, the synthesis or the audit), still ends the meeting; a step of OPTIONAL_STAGES
#: is skipped instead.
PROPOSAL_SKIP_DENIALS = frozenset({
    "finish_call_reserve", "finish_time_reserve", "deadline_infeasible", "run_budget_exhausted",
    "deployment_daily_budget_exhausted", "deployment_monthly_budget_exhausted", "owner_daily_budget_exhausted",
    "owner_monthly_budget_exhausted", "frozen_configuration_unavailable",
})
#: The stages whose calls a denial in PROPOSAL_SKIP_DENIALS skips: the legacy proposals and the Council's openings
#: (orchestration/council.py), each a parallel wave of independent calls.
SKIPPED_STAGES = frozenset({"proposal", "opening"})
#: The stages whose calls any denial but a pause (PAUSES) skips while their run is running: the council clerk's minutes,
#: which are asked for once the decision is stored (docs/adr/0030). The advance that follows ends the run when the denial
#: holds for all of it.
OPTIONAL_STAGES = frozenset({MINUTES})


class TaskTimeExhausted(Exception):
    """Too little of this task's own time is left for a call and its receipt: the step is yielded without sending."""


def sending_floor(stage):
    """The least of this task's own time a call of ``stage`` is sent with, at the claim and again just before sending:
    the task's minimum call time, or the stage's minimum viable deadline when that is longer (worker-dispatch-5)."""
    from round_robin.orchestration.protocol import minimum_viable_seconds
    return max(MINIMUM_CALL_SECONDS, minimum_viable_seconds(stage))


def _saved_packet_digest(value):
    """Compare JSON identity without exposing packet contents in diagnostics."""
    try:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, UnicodeEncodeError, RecursionError):
        return None
    return hashlib.sha256(encoded).digest()


def request_limits(run, step):
    """The output cap, reasoning effort and timeout ceiling of this step's next request, from the limits its run froze.

    Every later send of a truncated step on the same provider uses the ladder's rung saved for the step
    (``truncation_ladder`` in its dispatch controls, written by _settle_failure): an automatic retry and an owner's manual
    Retry alike. A run frozen before per-stage limits keeps the former caps and the 90-second bound until it ends, and
    its effort is the stage default; a saved rung changes only its effort, never above its frozen cap. A live one never
    gets this far, because its frozen request contract no longer matches (orchestration/configuration.py,
    frozen_request_contract_changed).
    """
    frozen = run.configuration.get("stage_requests")
    if frozen is None:
        cap, effort, timeout = LEGACY_OUTPUT_TOKENS.get(step.stage, 2048), None, LEGACY_TIMEOUT_SECONDS
        ceiling = cap
    else:
        try:
            entry = frozen["stages"][step.stage]
            cap, effort, timeout = entry["max_output_tokens"], entry["effort"], entry["timeout_seconds"]
            valid = (type(cap) is int and 1 <= cap <= MAX_OUTPUT_TOKENS_CEILING and effort in REASONING_EFFORTS
                     and type(timeout) in (int, float) and 0 < timeout <= STAGE_REQUESTS[step.stage].timeout_seconds)
        except (KeyError, TypeError):
            valid = False
        if not valid:
            raise BudgetDenied("invalid_frozen_inputs")
        ceiling = MAX_OUTPUT_TOKENS_CEILING
    controls = run.configuration.get("step_dispatch", {})
    control = controls.get(step.id, {}) if isinstance(controls, dict) else {}
    ladder = control.get("truncation_ladder") if isinstance(control, dict) else None
    if isinstance(ladder, dict) and ladder.get("provider") == step.provider:
        if type(ladder.get("max_output_tokens")) is int and 1 <= ladder["max_output_tokens"] <= ceiling:
            cap = ladder["max_output_tokens"]
        if ladder.get("reasoning_effort") in REASONING_EFFORTS:
            effort = ladder["reasoning_effort"]
    return cap, effort, float(timeout)


def build_request(session, run, step, *, task_deadline=None):
    """The provider request for ``step``.

    Its deadline is the least of the stage's timeout, the run's remaining active time less its mandatory tail and
    persistence margin, and what is left of this task's own time (``task_deadline``, a monotonic time that already leaves
    the receipt's persistence and cleanup; FAILURE_HANDLING.md "Ordinary model-call deadline"). No call is authorized
    with a deadline under its stage's minimum viable deadline (protocol.minimum_viable_seconds; worker-dispatch-5,
    docs/adr/0010): when the run has no time left before its tail (BudgetDenied finish_time_reserve) or too little for
    that minimum (BudgetDenied deadline_infeasible), and when the task has too little left (TaskTimeExhausted: the caller
    yields the step, and a fresh task takes it with its full time).
    """
    brief = run.configuration.get("resolved_brief", run.input_snapshot)
    evidence = validated_evidence(session, run)
    if step.stage == "intake" and not run.configuration.get("evidence_prepared"):
        brief, evidence = intake_evidence_view(session, run)
    from round_robin.research.reuse import claim_packet
    try:
        claims = claim_packet(session, run, imported_only=step.stage == "proposal")
    except ValueError:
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
    from round_robin.orchestration.protocol import deadline_budget_seconds, minimum_viable_seconds, pinned_policy
    max_output_tokens, effort, timeout_ceiling = request_limits(run, step)
    # The tail and margin of the protocol version the run pinned, which check_eligible verified first (docs/adr/0013).
    active_time = deadline_budget_seconds(step.stage, remaining_active(run), run.configuration.get("finish_policy", {}).get("reserved_active_seconds", 190),
                                          policy=pinned_policy(run.configuration))
    if active_time <= 0:
        raise BudgetDenied("finish_time_reserve")
    # A call that could only get less than its stage's minimum viable deadline is never authorized, so it reserves no
    # money and uses none of its step's calls (worker-dispatch-5). The run's own time is short, so the caller skips or
    # fails the step; a short task only yields it, because a fresh task has its full time.
    minimum = minimum_viable_seconds(step.stage)
    if active_time < minimum:
        raise BudgetDenied("deadline_infeasible")
    task_time = math.inf if task_deadline is None else task_deadline - time.monotonic()
    if task_time < sending_floor(step.stage):
        raise TaskTimeExhausted()
    timeout = min(timeout_ceiling, active_time, task_time)
    issues = [] if step.stage in {"proposal", "intake"} else open_objection_packet(session, run)
    return ProviderRequest(run.id, step.id, step.stage, step.role_slot_id, brief, evidence, peers, frozenset(references), max_output_tokens, timeout, step.calls > 0 and step.error_code in REPAIR_CODES, tuple(calculations), tuple(claims), cost_as_of=cost_as_of.isoformat(),
        repair_diagnostics=tuple(run.configuration.get("step_dispatch", {}).get(step.id, {}).get("repair_diagnostics", [])),
        open_objections=tuple(issues), assessments=tuple(current_assessments(run, {item["id"]: item for item in evidence}, now=dispatched_at)),
        real_model_v0=run_uses_real_model_v0(run.configuration), reasoning_effort=effort)


def _council_adapter(state, run, provider, adapter_registry):
    if adapter_registry is not None:
        return adapter_registry[provider]
    return simulated_advisers(provider) if state.simulated else configured_provider(provider, run.configuration)


def _opening_claim(session, run, step, adapter_registry, limits):
    try:
        state = CouncilRunState.load(session, run)
        seat = state.seat(step.role_slot_id)
    except ValueError:
        raise BudgetDenied("invalid_frozen_inputs") from None
    if step.provider != seat.vendor:
        raise BudgetDenied("invalid_frozen_inputs")
    return _council_adapter(state, run, step.provider, adapter_registry), opening_request(state, run, step, **limits)


def _clerk_claim(session, run, step, adapter_registry, limits):
    try:
        state = CouncilRunState.load(session, run)
        return _council_adapter(state, run, step.provider, adapter_registry), minutes_request(session, state, run, step, **limits)
    except (BudgetDenied, ProviderFailure, SavedStateUnreadable, SQLAlchemyError, *ENVIRONMENT_ERRORS, *WORKER_RETRIED):
        raise
    except Exception as error:  # noqa: BLE001 - the decision is stored, so a fault here costs the clerk's call alone
        logger.warning("Council run %s: the clerk's call is refused, because its request could not be built (%s)", run.id, type(error).__name__)
        raise BudgetDenied("invalid_frozen_inputs") from None


def council_claim(session, run, step, adapter_registry, *, task_deadline=None):
    """The adapter and the request of a council run's step (orchestration/council_steps.py opening_request, and
    minutes_request for the clerk's): the given adapter registry's, else the simulated advisers for a simulated run and the
    configured adapter for a live one. An opening whose state's load raises a ValueError, or that the state does not plan (its
    seat letter names no seat of the state, or its provider is not that seat's vendor), is BudgetDenied
    invalid_frozen_inputs, and so is a clerk's step at any error that has no path of its own, which is logged by its type; a
    task with less than the stage's sending floor left is TaskTimeExhausted, and the request's timeout is at most the task's
    own time left."""
    floor = sending_floor(step.stage)
    claim = _clerk_claim if step.stage == MINUTES else _opening_claim
    provider, request = claim(session, run, step, adapter_registry, {"margin": PERSISTENCE_SECONDS + CLEANUP_SECONDS, "floor": floor})
    task_time = math.inf if task_deadline is None else task_deadline - time.monotonic()
    if task_time < floor:
        raise TaskTimeExhausted()
    return provider, request if request.timeout_seconds <= task_time else replace(request, timeout_seconds=task_time)


def council_receipt(request, result):
    """The record a council answer commits and the salvage's record, the first None when the answer is not kept
    (orchestration/council_steps.py kept_opening, and kept_minutes for the clerk's). An Exception raised there is logged by
    its type and counts as an answer not kept, with an empty salvage record, so an error in salvage fails the step and not
    the receipt of the paid call."""
    try:
        return (kept_minutes if request.stage == MINUTES else kept_opening)(request, result)
    except Exception as error:  # noqa: BLE001 - an error in salvage fails the step, not the receipt of the paid call
        # kept_opening and kept_minutes raise CouncilStateError from the error itself (orchestration/council_store.py refusing).
        logger.warning("Council run %s: the answer of step %s is not kept, because checking it failed (%s)", request.run_id, request.step_id,
                       type(error.__cause__ or error).__name__)
        return None, {"rules": {}, "repair": "", "unsupported": [], "not_assessed": [], "tokens": 0, "target": 0}


def _queue_transition(session, run, kind, reason=None):
    """Record in the outbox that this run must move on, and return the transition for the caller to run once committed.

    The transition reads the run's saved steps, so they are read here first: a receipt commits a contribution only into
    a run whose saved steps can still be read. Otherwise SavedStateUnreadable keeps only the authenticated receipt and
    fences the run, exactly as when the transition ran inside the receipt.
    """
    read_saved_steps(session, select(Step).where(Step.run_id == run.id))
    enqueue(session, run)
    return kind, reason


def _transition(kind, reason=None):
    """The T3 transition a settled step asks for: ("advance", None), or ("finalize", stop reason)."""
    if kind == "finalize":
        return lambda session, run: finalize_run(session, run, reason=None if run.status == "cancel_requested" else reason)
    return advance_run


def _after_commit(session_factory, run_id, follow_up, *, where):
    """Run the transition a committed receipt or settlement queued, in its own transaction (IMPROVEMENT_PLAN 3.4, T3).

    The receipt and its advance intention in the outbox are already committed, so nothing here can roll them back. A
    database error, a budget denial, an environment error or the soft time limit leaves the transition to the advance
    task and the reconciler; any other error quarantines only this run. Returns isolate_transition's outcome.
    """
    try:
        with session_factory() as session, session.begin():
            run = lock_work_run(session, run_id)
            if run is None:
                return None
            return isolate_transition(session, run, _transition(*follow_up), where=where, retried=WORKER_RETRIED)
    except (SQLAlchemyError, BudgetDenied, *ENVIRONMENT_ERRORS, *WORKER_RETRIED):
        return "deferred"


def _truncation_rung(run, step, failure, request):
    """The truncation ladder's next request for this step's provider, or None when only another provider could differ.

    The adapter reports what the truncated request was sent with (ProviderFailure.truncation: the cap, its limit, the
    effort and the efforts the model accepts) and what the vendor reported; a failure raised without that report falls
    back on the request itself. A run frozen before per-stage limits keeps its frozen cap, so only its effort can change.
    """
    shape = failure.truncation if isinstance(failure.truncation, dict) else {}
    cap = shape.get("max_output_tokens") if type(shape.get("max_output_tokens")) is int else getattr(request, "max_output_tokens", None)
    if type(cap) is not int or cap < 1:
        return None
    if "reasoning_effort" in shape:
        effort = shape["reasoning_effort"]
    else:
        effort = (getattr(request, "reasoning_effort", None) or default_effort(step.stage)) if request is not None else None
    accepted = shape.get("reasoning_efforts")
    if not isinstance(accepted, list):
        capabilities = run.configuration.get("capabilities", {})
        capability = capabilities.get(step.provider) if isinstance(capabilities, dict) else None
        declared = capability.get("reasoning_efforts") if isinstance(capability, dict) else None
        accepted = list(REASONING_EFFORTS) if declared is None else declared if isinstance(declared, list) else []
    ceiling = shape.get("output_token_limit") if type(shape.get("output_token_limit")) is int else MAX_OUTPUT_TOKENS_CEILING
    ceiling = min(ceiling, MAX_OUTPUT_TOKENS_CEILING)
    if run.configuration.get("stage_requests") is None:
        ceiling = min(ceiling, cap)
    return truncation_rung(max_output_tokens=cap, reasoning_effort=effort, accepted_efforts=accepted, token_ceiling=ceiling,
                           output_tokens=shape.get("output_tokens"), reasoning_tokens=shape.get("reasoning_tokens"))


def _ladder_control(step, rung):
    """The truncation ladder's rung as saved in the step's dispatch control, which request_limits reads for every send."""
    return {"provider": step.provider, "max_output_tokens": rung.max_output_tokens, "reasoning_effort": rung.reasoning_effort, "rung": rung.rung}


def _fail_council_opening(session, run, step, failure):
    """Fail a council run's step whose call failed, an opening or the clerk's, and return the advance its run needs. The call
    is not sent again and moves to no other provider, even when its failure shows it was never sent (the released specs
    state one call per seat, and orchestration/council.py refusal refuses a spec that states an opening's repair or a
    failover); nothing is saved in the run's configuration. An opening's seat is left out of the decision; a clerk's answer
    that was not kept may be asked for once more, by a step of its own."""
    step.error_code = failure.code
    step.status, step.lease_owner, step.lease_expires_at = "failed", None, None
    append_event(session, run, "step.failed", {"step_id": step.id, "stage": step.stage, "provider": step.provider, "error_code": step.error_code})
    return _queue_transition(session, run, "advance")


def _settle_failure(session, run, step, failure, *, request=None):
    """Settle one failed call: schedule its retry, or fail the step and return the transition its run needs.

    It never runs that transition itself. It returns None after scheduling a retry, otherwise the
    (kind, reason) pair that _transition turns into the advance or finalization, with its outbox intention queued.
    A truncated answer is never sent again unchanged (prompt-context-engineering-1; docs/adr/0007). Its rung on the
    truncation ladder is saved with the step whether or not a retry is scheduled, so every later send of the step on
    its provider uses it: the automatic retry, and an owner's manual Retry when the automatic one did not fit (the Retry
    keeps the step's dispatch control, api/events.py retry). When no rung can change the request, a moderator role moves
    to its fallback provider; otherwise the step fails with truncated_at_limit, which no manual Retry reopens because
    the same request would be sent again.
    """
    step.error_code = failure.code
    rung, resend_allowed = None, True
    if failure.code == "truncated":
        rung = _truncation_rung(run, step, failure, request)
        resend_allowed = rung is not None
    synthesizer = session.scalar(select(Step.provider).where(Step.run_id == run.id, Step.stage == "synthesis", Step.status == "succeeded").order_by(Step.stage_iteration.desc()).limit(1))
    logical_steps = read_saved_steps(session, select(Step).where(Step.run_id == run.id, Step.stage == step.stage, Step.round == step.round, Step.role_slot_id == step.role_slot_id))
    # The run's own calls in flight, such as a failed proposal's siblings, are never its capacity delay (docs/adr/0009).
    recovery = plan_recovery(run, step, failure, synthesizer=synthesizer, logical_calls=sum(prior.calls for prior in logical_steps), logical_claims=sum(prior.infrastructure_claims for prior in logical_steps), capacity_delay_seconds=capacity_delay_seconds(session, run.id),
                             resend_allowed=resend_allowed)
    step.lease_owner, step.lease_expires_at = None, None
    if recovery.retry:
        step.status = "pending"
        due = utcnow() + timedelta(seconds=recovery.delay_seconds)
        controls = dict(run.configuration.get("step_dispatch", {}))
        old = controls.get(step.id, {})
        diagnostics = getattr(failure, "diagnostics", ())
        controls[step.id] = {"generation": old.get("generation", 0) + 1, "not_before": due.isoformat(),
                             "repair_diagnostics": list(diagnostics)[:12] or [{"code": failure.code, "path": "$"}]}
        details = {"step_id": step.id, "error_code": failure.code, "calls_used": step.calls, "retry_after_seconds": recovery.delay_seconds}
        if rung is not None and not recovery.fallback_provider:
            ladder = _ladder_control(step, rung)
            controls[step.id]["truncation_ladder"] = ladder
            details["truncation_ladder"] = {key: ladder[key] for key in ("rung", "max_output_tokens", "reasoning_effort")}
        run.configuration = {**run.configuration, "step_dispatch": controls}
        if recovery.fallback_provider:
            original = step.provider
            step.provider = recovery.fallback_provider
            append_event(session, run, "role.reassigned", {"step_id": step.id, "original_provider": original, "provider": step.provider, "reason": failure.code})
        enqueue(session, run, "execute", step_id=step.id, due_at=due)
        append_event(session, run, "step.retry_scheduled", details)
        return None
    controls = run.configuration.get("step_dispatch", {})
    if rung is not None and isinstance(controls, dict) and isinstance(controls.get(step.id, {}), dict):
        # No automatic retry was scheduled (it did not fit the run's time or the capacity estimate, or the step's calls are
        # used up), so the step fails with its rung saved: a manual Retry, offered while a call is left, sends the ladder's
        # request, never the truncated one again. The control's generation and retry timer stay as they were.
        control = {**controls.get(step.id, {}), "truncation_ladder": _ladder_control(step, rung)}
        run.configuration = {**run.configuration, "step_dispatch": {**controls, step.id: control}}
    call_limit = min(2, int(run.configuration.get("limits", {}).get("max_calls_per_step", 2)))
    if failure.code == "truncated" and not resend_allowed and sum(prior.calls for prior in logical_steps) < call_limit:
        # A call was left, but no request that differs from this one: the step must not be reopened by a manual Retry.
        step.error_code = "truncated_at_limit"
    step.status = "failed"
    append_event(session, run, "step.failed", {"step_id": step.id, "stage": step.stage, "provider": step.provider, "error_code": step.error_code})
    if recovery.clock_regressed:
        # The current interval cannot be measured honestly even if wall
        # time catches up before finalization. Retain only counted time.
        run.active_started_at = None
        run.configuration = {**run.configuration, "active_clock_invalid": True}
        return _queue_transition(session, run, "finalize", "clock_regression")
    return _queue_transition(session, run, "advance")


class _StepIdentityChanged(Exception):
    """A post-send step no longer has the authorization-bound identity."""


def _receipt_fence(run, meeting, step, attempt, token):
    """Why a verified post-send result cannot be committed to its step, beyond check_eligible: a reason code, or None.

    These are the receipt's own conditions. remaining_active comes last, so a regressed clock still raises
    BudgetDenied("clock_regression") only after every other condition has held.
    """
    if not meeting or meeting.deleted_at:
        return "meeting_deleted"
    if run.status != "running":
        return "run_terminal"
    if step.lease_owner != token or not step.lease_expires_at or aware(step.lease_expires_at) <= utcnow():
        # Another worker holds the step, or this worker's claim lapsed before its receipt.
        return "lease_expired"
    if step.stage_iteration != run.configuration.get("stage_iteration", 0):
        return "stale_iteration"
    if not step.generation == run.recovery_generation == attempt.recovery_generation:
        return "stale_generation"
    if run.deployment_epoch != attempt.authorization_epoch:
        return "execution_epoch_changed"
    if run.execution_fence != attempt.configuration["execution_fence"]:
        return "run_fenced"
    if remaining_active(run) <= 0:
        return "active_deadline_exceeded"
    return None


def _extend_lease(step_id, token, session_factory):
    """One heartbeat beat: renew this worker's lease on its authorized step to LEASE_SECONDS from now.

    True when it renewed the lease. False when the step is no longer this worker's for good: it is gone, another claim
    holds it, it is no longer authorized, or its run is no longer running; the heartbeat then ends. None when this beat
    could not prove the worker's authority: a database error, or a denial the call's receipt would meet too (a beat
    checks exactly what the receipt checks, check_eligible with receipt=True). A deployment pause is no such denial: it
    stops new authorizations only, never a call already sent (docs/adr/0004, 0006). A beat that returns None renews
    nothing, and the next beat tries again, so one failed or refused beat never costs a call its result; the lease lapses
    only when no beat has proved the worker's authority for LEASE_SECONDS (FAILURE_HANDLING.md JOB-12).
    """
    try:
        with session_factory() as session, session.begin():
            snapshot = read_saved_step(session, select(Step).where(Step.id == step_id))
            if not snapshot:
                return False
            run = lock_work_run(session, snapshot.run_id)
            if not run:
                return False
            step = read_saved_step(session, select(Step).where(Step.id == step_id, Step.run_id == run.id).with_for_update().execution_options(populate_existing=True))
            if not step or step.lease_owner != token or step.status != "authorized" or run.status != "running":
                return False
            check_eligible(session, run, receipt=True)
            step.lease_expires_at = utcnow() + timedelta(seconds=LEASE_SECONDS)
            return True
    except (SQLAlchemyError, BudgetDenied, SavedStateUnreadable):
        # Authority not proved this time must not renew a lease; the lease still runs from the last beat that proved it.
        return None


def _heartbeat(step_id, token, session_factory, stop):
    # Every HEARTBEAT_SECONDS while the call is in flight, so a call longer than the lease keeps it. Only a step that is no
    # longer this worker's ends it; a pause, a database error or a refused beat does not (_extend_lease).
    while not stop.wait(HEARTBEAT_SECONDS):
        if _extend_lease(step_id, token, session_factory) is False:
            return


def _interrupted_request_identity(error):
    """The provider request ID an interrupted adapter attached to its interrupt (providers/http.py), when well formed."""
    value = getattr(error, "provider_request_id", None)
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._:/-]{1,256}", value) else None


def _request_shape(provider, request):
    """The output cap and reasoning effort the adapter sends ``request`` with, recorded with the authorized attempt."""
    cap = provider.output_tokens(request) if callable(getattr(provider, "output_tokens", None)) else request.max_output_tokens
    effort = provider.reasoning_effort(request) if callable(getattr(provider, "reasoning_effort", None)) else request.reasoning_effort or default_effort(request.stage)
    return {"max_output_tokens": cap, "reasoning_effort": effort}


def execute_step(step_id: str, *, session_factory=SessionLocal, adapter_registry=None, dispatch_generation=None, task_started=None):
    """Claim, authorize and send one step's call, then commit its receipt (module docstring).

    ``task_started`` is the monotonic time the task began (execute_task passes it); the call's deadline leaves what the
    task has already spent, so the soft time limit never lands inside the call or its receipt (docs-eng-failure-ops-7).
    """
    token, attempt_id = new_id("lease"), new_id("attempt")
    provider = request = None
    task_started = time.monotonic() if task_started is None else task_started
    task_deadline = task_started + MODEL_CALL_SOFT_TIME_LIMIT - PERSISTENCE_SECONDS - CLEANUP_SECONDS
    try:
        with session_factory() as session, session.begin():
            bound_lock_waits(session, WORKER_LOCK_TIMEOUT_SECONDS)
            snapshot = read_saved_step(session, select(Step).where(Step.id == step_id))
            if snapshot is None:
                return {"status": "missing"}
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
                check_eligible(session, run)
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
                step.lease_expires_at = utcnow() + timedelta(seconds=LEASE_SECONDS)
                if is_council(run.configuration):
                    provider, request = council_claim(session, run, step, adapter_registry, task_deadline=task_deadline)
                else:
                    provider = adapter_registry[step.provider] if adapter_registry is not None else configured_provider(step.provider, run.configuration)
                    request = build_request(session, run, step, task_deadline=task_deadline)
                bound = provider.conservative_bound(request)
                # The request and configuration to be saved with the attempt are checked before the circuit and the ledger
                # see it, so a request that cannot be saved denies the authorization before any probe or reservation exists
                # (orchestration-control-11; docs/adr/0020).
                authorized_request = deepcopy(request.packet())
                authorized_request_digest = _saved_packet_digest(authorized_request)
                if authorized_request_digest is None:
                    raise BudgetDenied("invalid_saved_request")
                authorized_configuration = {"execution_fence": run.execution_fence, "model": provider.model, "mode": run.configuration.get("mode", "simulated"), "pricing_version": run.configuration.get("pricing", {}).get(step.provider, {}).get("version"),
                                            "request": _request_shape(provider, request)}
                authorized_configuration_digest = _saved_packet_digest(authorized_configuration)
                if authorized_configuration_digest is None:
                    raise BudgetDenied("invalid_saved_request")
                # A denied authorization must not commit a phantom half-open
                # probe or any partial ledger changes made while checking it.
                with session.begin_nested():
                    before_attempt(session, run, step.provider, attempt_id=attempt_id)
                    authorize_operation(session, run, attempt_id, "model", bound, step=step, finish_role=step.stage if step.stage in {"synthesis", "audit"} else None)
                step.status = "authorized"
                # The lease runs from the authorization, not from the claim: the packet, the checks and their database
                # waits before it may take most of the task's pre-call allowance, and must not eat into the call's lease.
                step.lease_expires_at = utcnow() + timedelta(seconds=LEASE_SECONDS)
                session.add(Attempt(id=attempt_id, run_id=run.id, step_id=step.id, provider=step.provider, status="authorized", authorization_epoch=run.deployment_epoch, recovery_generation=run.recovery_generation, lease_owner=token, reserved_usd=str(bound), usage_certainty="reserved", request_json=authorized_request, configuration=authorized_configuration))
                authorization_identity = (run.id, run.owner_id, step.id, step.provider, str(bound), run.execution_fence, run.deployment_epoch, run.recovery_generation, token)
                append_event(session, run, "attempt.authorized", {"attempt_id": attempt_id, "step_id": step.id, "provider": step.provider, "reserved_usd": str(bound), "calls_used": step.calls})
            # Nothing has been sent yet, so the step's settlement and the transition it asks for still commit together;
            # the transition runs isolated, so its failure stops only this run instead of escaping the task.
            except ProviderFailure as failure:
                follow_up = _fail_council_opening(session, run, step, failure) if is_council(run.configuration) else _settle_failure(session, run, step, failure)
                if follow_up is not None:
                    isolate_transition(session, run, _transition(*follow_up), where="worker authorization", retried=WORKER_RETRIED)
                return {"status": "provider_blocked", "code": failure.code}
            except TaskTimeExhausted:
                # The claim used up this task's time (a stalled lock, a slow database): nothing was authorized or sent. The
                # step goes back to pending at once for a fresh task with its full time (docs-eng-failure-ops-7). The claim
                # stays counted, so a step that can never be claimed in time still ends at its three-claim limit.
                step.status, step.lease_owner, step.lease_expires_at = "pending", None, None
                enqueue(session, run, "execute", step_id=step.id, due_at=utcnow())
                return {"status": "task_time_wait"}
            except BudgetDenied as exc:
                if run.status == "cancel_requested":
                    isolate_transition(session, run, finalize_cancelled_safely, where="worker authorization", retried=WORKER_RETRIED)
                    return {"status": "cancelled"}
                if str(exc) in PAUSES:
                    # A pause (docs-eng-failure-ops-2): nothing was authorized or sent, and the run waits. The delivery is
                    # published again after the pause, as before for the dispatch lock.
                    return {"status": "dispatch_paused", "code": str(exc)}
                # A proposal refused by a denial in PROPOSAL_SKIP_DENIALS is skipped, unsent and unpaid, and the run
                # advances: the siblings already sent keep their results and the stage's barrier decides, unless the
                # advance meets an operator file that stays unreadable and ends the meeting (worker-dispatch-3,
                # docs/adr/0014). Any denial skips a step of OPTIONAL_STAGES, unless its run has ended: a deleted
                # meeting's journal is purged, and nothing is written into it.
                if step.stage in SKIPPED_STAGES and str(exc) in PROPOSAL_SKIP_DENIALS or step.stage in OPTIONAL_STAGES and run.status == "running":
                    step.status, step.error_code = "skipped", str(exc)
                    step.lease_owner, step.lease_expires_at = None, None
                    append_event(session, run, "step.skipped", {"step_id": step.id, "stage": step.stage, "provider": step.provider, "error_code": str(exc)})
                    isolate_transition(session, run, _transition("advance"), where="worker authorization", retried=WORKER_RETRIED)
                    return {"status": "policy_skipped", "code": str(exc)}
                step.status, step.error_code = "failed", str(exc)
                step.lease_owner, step.lease_expires_at = None, None
                isolate_transition(session, run, _transition("finalize", str(exc)), where="worker authorization", retried=WORKER_RETRIED)
                return {"status": "policy_blocked", "code": str(exc)}
        # COMMIT has acknowledged immutable authorization before this boundary.
    except SavedStateUnreadable:
        return {"status": "saved_state_unavailable"}
    except SQLAlchemyError:
        return {"status": "authorization_unconfirmed"}
    stop = threading.Event()
    heartbeat = threading.Thread(target=_heartbeat, args=(step_id, token, session_factory, stop), daemon=True)
    result, failure = None, None
    heartbeat_started = False
    try:
        try:
            heartbeat.start()
            heartbeat_started = True
        except RuntimeError:
            raise ProviderFailure("worker_heartbeat_unavailable", may_have_sent=False)
        # The deadline was set during the claim; whatever the commit took since comes off it too, so the call always
        # ends before the soft limit leaves the receipt short of time. With less than its sending floor left (the minimum
        # call time, or the stage's minimum viable deadline), it is not sent, as at the claim: the attempt settles as
        # proven not sent, and its retry, if one fits, runs in a fresh task.
        task_left = task_deadline - time.monotonic()
        if task_left < sending_floor(request.stage):
            raise ProviderFailure("task_time_exhausted", retryable=True, may_have_sent=False)
        if request.timeout_seconds > task_left:
            request = replace(request, timeout_seconds=task_left)
        result = provider.generate(request)
    except ProviderFailure as exc:
        failure = exc
    except BaseException as exc:
        # Soft task limits/unclassified adapter errors do not imply a free call. The adapter keeps the request ID the
        # provider already returned on the interrupt, so the attempt can still be reconciled (docs-eng-failure-ops-7).
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        failure = ProviderFailure("unclassified_provider_failure", provider_request_id=_interrupted_request_identity(exc))
    finally:
        stop.set()
        if heartbeat_started:
            heartbeat.join(timeout=1)
    started = time.monotonic()
    receipt = follow_up = None
    arrived = (result, failure)
    for persistence_try in range(3):
        # The receipt transaction (T2). It never advances or finalizes the run: it queues that transition in the
        # outbox and leaves the loop with `break` once committed, so the transition below cannot roll it back.
        follow_up = None
        # Each try saves the response that arrived (FAILURE_HANDLING.md JOB-02), not the failure that a rolled-back try may
        # have put in place of an answer it did not keep.
        result, failure = arrived
        try:
            with session_factory() as session, session.begin():
                # A lock wait that runs out fails this attempt of the receipt, which the loop retries within its budget.
                bound_lock_waits(session, WORKER_LOCK_TIMEOUT_SECONDS)
                snapshot = session.get(Attempt, attempt_id)
                if snapshot is None or snapshot.run_id != authorization_identity[0]:
                    return {"status": "persistence_unconfirmed", "attempt_id": attempt_id}
                run = lock_work_run(session, snapshot.run_id)
                step_identity = session.execute(select(Step.id, Step.run_id).where(Step.id == step_id, Step.run_id == authorization_identity[0]).with_for_update()).one_or_none()
                attempt = session.scalar(select(Attempt).where(Attempt.id == attempt_id).with_for_update().execution_options(populate_existing=True))
                ledger = session.scalar(select(BudgetOperation).where(BudgetOperation.id == attempt_id).with_for_update().execution_options(populate_existing=True))
                run_id, owner_id, saved_step_id, saved_provider, saved_bound, fence, epoch, generation, lease = authorization_identity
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
                # An error response the vendor's billing rules do not charge settles at zero as not billed, and a call that
                # provably never left settles as not sent; any other call without a reported cost stays unknown exposure,
                # which counts in its own day and month and against the open-liability cap (budget-admission-1).
                certainty = ("reported" if cost is not None else "not_billed" if failure and getattr(failure, "not_billed", False)
                             else "proven_not_sent" if failure and not failure.may_have_sent else "unknown")
                if attempt.completed_at:
                    # The reconciler settled this attempt first: a finished run's call past its 150-second capacity fallback,
                    # whose worker may still be live, or a lost worker's call (JOB-12). The call's real outcome still settles
                    # the half-open probe the attempt may still be, whichever branch follows, and is counted nowhere else
                    # (orchestration-control-11; docs/adr/0020).
                    record_outcome(session, run, saved_provider, None if result is not None else failure, attempt_id=attempt_id, probe_only=True)
                    if attempt.usage_certainty == "unknown" and certainty != "unknown":
                        reconcile_operation(session, attempt_id, cost, certainty)
                        attempt.settled_usd, attempt.usage_certainty = str(cost) if cost is not None else "0", certainty
                        attempt.provider_request_id = result.provider_request_id if result else failure.provider_request_id
                        return {"status": "late_usage_reconciled"}
                    return {"status": "already_persisted"}
                reconcile_operation(session, attempt_id, cost, certainty)
                attempt.settled_usd = str(cost) if cost is not None else "0" if certainty in {"proven_not_sent", "not_billed"} else None
                attempt.usage_certainty = certainty
                attempt.provider_request_id = result.provider_request_id if result else failure.provider_request_id
                attempt.completed_at = utcnow()
                attempt.status = "succeeded" if result else "unknown" if certainty == "unknown" else "failed"
                # The provider's circuit hears how the call ended here, where its attempt settles and before any fence,
                # whatever then happens to the result: kept, fenced, discarded or unreadable, it is still the provider's
                # answer, so a half-open probe always settles with it (orchestration-control-11; docs/adr/0020).
                record_outcome(session, run, saved_provider, None if result is not None else failure, attempt_id=attempt_id)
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
                        invalid_saved_state = False
                        denial_reason = None
                        try:
                            # A pause (the dispatch lock, a restore quarantine or the durability gate) stops new
                            # authorizations only: it never denies the receipt of a call that was already sent, so the
                            # verified result is kept in the healthy database (concurrency-durability-1, docs-eng-failure-ops-2).
                            check_eligible(session, run, receipt=True)
                        except BudgetDenied as error:
                            denial_reason = str(error)
                            invalid_saved_state = denial_reason in {"invalid_frozen_inputs", "discussion_integrity_failed", "ledger_integrity_failed", "finish_money_reserve"}
                        except AttributeError:
                            denial_reason = "eligibility_unavailable"
                        if denial_reason is None:
                            try:
                                denial_reason = _receipt_fence(run, meeting, step, attempt, token)
                            except BudgetDenied as error:
                                if str(error) != "clock_regression":
                                    raise
                                denial_reason = "clock_regression"
                        eligible = denial_reason is None
                        content_active = None
                        if eligible and result:
                            try:
                                content_active = active_elapsed(run)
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
                            attempt.response_json = {"error_code": failure.code} if failure else {"content_discarded": True, "usage": result.usage}
                            append_event(session, run, "step.failed", {"step_id": step.id, "stage": step.stage, "provider": step.provider, "error_code": step.error_code})
                            follow_up = _queue_transition(session, run, "finalize", "clock_regression")
                            receipt = {"status": "persisted", "attempt_id": attempt_id}
                            break
                        if not eligible:
                            # Late content is not retained on a deleted or fenced run.
                            attempt.response_json = {"content_discarded": True, "usage": result.usage if result and meeting and not meeting.deleted_at else {}}
                            # The receipt settles the step it still holds, in every branch (IMPROVEMENT_PLAN 3.4, T2). Left
                            # authorized after its attempt completed, the step would block its stage until its lease lapsed, and
                            # the run could hold the deployment's one admission slot past its deadline (concurrency-durability-1;
                            # docs/adr/0004). It fails with the denial, and the run moves on: it continues, or its next
                            # transition finalizes it. A cancelled or finished run's finalization skips it instead.
                            settled = run.status == "running" and step.status == "authorized" and step.lease_owner == token
                            if settled:
                                step.status, step.error_code = "failed", denial_reason
                                step.lease_owner, step.lease_expires_at = None, None
                                append_event(session, run, "step.failed", {"step_id": step.id, "stage": step.stage, "provider": step.provider, "error_code": step.error_code})
                            if invalid_saved_state and run.status in {"running", "cancel_requested"}:
                                follow_up = _queue_transition(session, run, "finalize", denial_reason)
                            elif settled:
                                follow_up = _queue_transition(session, run, "advance")
                            receipt = {"status": "late_result_fenced"}
                            break
                        council = isinstance(request, CouncilRequest)
                        salvaged = None
                        if result and council:
                            # The worker, not the adapter, salvages a council answer it commits (IMPROVEMENT_PLAN 4.4).
                            committed_output, salvaged = council_receipt(request, result)
                            if committed_output is None:
                                failure = ProviderFailure("answer_not_kept")
                                result = None
                                attempt.status = "unknown" if certainty == "unknown" else "failed"
                        elif result:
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
                                failure = ProviderFailure("claim_integrity_failed", cost_usd=result.cost_usd, provider_request_id=result.provider_request_id)
                                result = None
                                attempt.status = "unknown" if certainty == "unknown" else "failed"
                        if result:
                            step.status, step.error_code = "succeeded", None
                            contribution = {"output": committed_output, "usage": result.usage, "simulated": result.simulated, "actual_provider": result.actual_provider, "actual_model": result.actual_model, "attempt_id": attempt_id}
                            if council:
                                # A council answer commits the record salvage kept (orchestration/council_steps.py kept_opening, kept_minutes).
                                contribution = {**committed_output, "attempt_id": attempt_id}
                            elif request.real_model_v0:
                                # ROUND_ROBIN_REAL_MODEL_V0: the legacy footprint of the accepted answer is measured, not enforced.
                                contribution["measurements"] = {"contribution_footprint": contribution_footprint(result.output.model_dump(mode="json"))}
                            step.result_json = contribution
                            # The committed contribution is sealed (persistence-schema-5): its digest goes on the step and
                            # into its content.committed event, and the seal binds both (reports/integrity.py; ADR 0012).
                            step.result_sha256 = integrity.digest(contribution)
                            attempt.response_json = step.result_json
                            step.lease_owner, step.lease_expires_at = None, None
                            qualifying = bool(not result.simulated and step.stage in {"proposal", "synthesis"} and any(constraint.basis_refs and constraint.reason for constraint in result.output.constraints))
                            committed = append_event(session, run, "content.committed", {"step_id": step.id, "stage": step.stage, "provider": result.actual_provider, "simulated": result.simulated, "active_seconds": content_active, "qualifying_content": qualifying, "result_sha256": step.result_sha256})
                            integrity.seal_step_result(step, event=committed)
                            follow_up = _queue_transition(session, run, "advance")
                        else:
                            attempt.response_json = {"error_code": failure.code}
                            if salvaged is not None:
                                # What salvage found in a council answer that was not kept.
                                attempt.response_json = {**attempt.response_json, "salvage": salvaged}
                            if isinstance(failure.truncation, dict):
                                # The stop reason, the output and reasoning tokens, and the cap and effort the call was sent
                                # with: the record of why the retry differs (prompt-context-engineering-1).
                                attempt.response_json = {**attempt.response_json, "truncation": failure.truncation}
                            if failure.stop_reason:
                                # The vendor's own reason for any other stop, such as SPII behind a refusal (prompt-context-engineering-12).
                                attempt.response_json = {**attempt.response_json, "stop_reason": failure.stop_reason}
                            if getattr(failure, "vendor_message", None):
                                # The vendor's own words for refusing the output schema (provider_schema_rejected; gap-vendor-schema-1).
                                attempt.response_json = {**attempt.response_json, "vendor_message": failure.vendor_message}
                            follow_up = (_fail_council_opening(session, run, step, failure) if is_council(run.configuration)
                                         else _settle_failure(session, run, step, failure, request=request))
                except SavedStateUnreadable:
                    from round_robin.orchestration.controller import fence_unreadable_saved_state
                    fence_unreadable_saved_state(session, run)
                    safe_codes = {"refusal", "authentication", "credit_exhausted", "model_unavailable", "rate_limit", "transient", "provider_rejected_request", "connection_failure", "timeout", "transport_failure", "malformed_response", "schema_invalid", "invalid_reference", "response_limit", "truncated", "unclassified_provider_failure",
                                  "provider_stop", "account_restricted", "context_limit", "provider_schema_rejected"}
                    provider_code = failure.code if failure and failure.code in safe_codes else "provider_failure" if failure else None
                    attempt.response_json = {"content_discarded": True, "error_code": "saved_state_integrity_failed", "provider_error_code": provider_code}
                    return {"status": "receipt_persisted_state_unavailable", "attempt_id": attempt_id}
            receipt = {"status": "persisted", "attempt_id": attempt_id}
            break
        except _StepIdentityChanged:
            return {"status": "persistence_unconfirmed", "attempt_id": attempt_id}
        except SQLAlchemyError:
            if persistence_try == 2 or time.monotonic() - started >= 18:
                return {"status": "persistence_unconfirmed", "attempt_id": attempt_id}
            time.sleep(min(0.25 * (persistence_try + 1), max(0, 18 - (time.monotonic() - started))))
    else:
        return {"status": "persistence_unconfirmed"}
    # The receipt is committed with its advance intention (T2). Only now does the run move on (T3), in a transaction of
    # its own: a failure there leaves the paid receipt as it is and stops only this run (complexity-metrics-1).
    if follow_up is not None and _after_commit(session_factory, authorization_identity[0], follow_up, where="worker after the receipt") == "fenced":
        return {"status": "receipt_persisted_state_unavailable", "attempt_id": attempt_id}
    return receipt


@celery_app.task(name="round_robin.execute", acks_late=True, soft_time_limit=MODEL_CALL_SOFT_TIME_LIMIT, time_limit=MODEL_CALL_TIME_LIMIT)
def execute_task(step_id):
    # The soft limit's clock starts with the task, so the call's deadline is measured from here (docs-eng-failure-ops-7).
    started = time.monotonic()
    if isinstance(step_id, dict):
        return execute_step(step_id["step_id"], dispatch_generation=step_id["dispatch_generation"], task_started=started)
    return execute_step(step_id, task_started=started)


@celery_app.task(name="round_robin.advance", acks_late=True, soft_time_limit=ORDINARY_SOFT_TIME_LIMIT, time_limit=ORDINARY_TIME_LIMIT)
def advance_task(run_id):
    try:
        with SessionLocal() as session, session.begin():
            run = lock_work_run(session, run_id)
            if run:
                # T3: unreadable saved state fences the run and any other error stops only this run.
                isolate_transition(session, run, advance_run, where="advance task", retried=WORKER_RETRIED)
        return {"status": "advanced"}
    except SQLAlchemyError:
        # Celery must not log SQL parameter bodies containing private briefs.
        return {"status": "database_outcome_unconfirmed"}


@celery_app.task(name="round_robin.finalize", acks_late=True, soft_time_limit=ORDINARY_SOFT_TIME_LIMIT, time_limit=ORDINARY_TIME_LIMIT)
def finalize_task(run_id):
    try:
        with SessionLocal() as session, session.begin():
            run = lock_work_run(session, run_id)
            if run:
                transition = finalize_cancelled_safely if run.status == "cancel_requested" else finalize_run
                isolate_transition(session, run, transition, where="finalize task", retried=WORKER_RETRIED)
        return {"status": "finalized"}
    except SQLAlchemyError:
        return {"status": "database_outcome_unconfirmed"}
