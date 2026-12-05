import math
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select

from round_robin.database.models import Attempt, BudgetOperation, Step, utcnow
from round_robin.providers.base import PROVIDERS, ProviderFailure
from round_robin.providers.final_roles import final_role_failover_enabled
from round_robin.providers.inference import (
    ORDINARY_REQUEST_SECONDS,
    inference_enabled,
    inference_settings,
)

from .budget import BudgetDenied, aware, checked_finish_hold, validate_run_ledger, remaining_active
from .circuits import provider_eligible
from .protocol import finish_reserve_seconds, recovery_fits

MANUAL_RETRY_CODES = {"connection_failure", "timeout", "rate_limited", "rate_limit", "provider_unavailable", "server_error", "transient", "transport_failure", "response_limit", "schema_invalid", "invalid_reference", "missing_audit_result", "malformed_response", "truncated", "empty", "worker_lost", "worker_lost_after_authorization", "lease_expired", "persistence_failed"}


def final_role_recovery_inputs(session, run, step, *, steps=None):
    """Retain failed ownership and caps across rows of one logical role.

    Attempts preserve paid ownership after Step.provider is reassigned. The
    dispatch history also remembers failures refused before authorization.
    """
    if steps is None:
        logical = list(session.scalars(select(Step).where(
            Step.run_id == run.id, Step.stage == step.stage, Step.round == step.round, Step.role_slot_id == step.role_slot_id)))
    else:
        logical = [other for other in steps if (other.stage, other.round, other.role_slot_id) == (step.stage, step.round, step.role_slot_id)]
    controls = run.configuration.get("step_dispatch", {})
    failed = {provider for other in logical for provider in controls.get(other.id, {}).get("failed_providers", []) if provider in PROVIDERS}
    failed.update(other.provider for other in logical if other.status == "failed" and other.provider in PROVIDERS)
    if logical:
        failed.update(session.scalars(select(Attempt.provider).where(
            Attempt.run_id == run.id, Attempt.step_id.in_([other.id for other in logical]), Attempt.status != "succeeded")))
    synthesizer = session.scalar(select(Step.provider).where(
        Step.run_id == run.id, Step.stage == "synthesis", Step.status == "succeeded").order_by(Step.stage_iteration.desc()).limit(1))
    return {
        "failed_providers": failed,
        "eligible_providers": {provider for provider in PROVIDERS if provider_eligible(session, run, provider)},
        "logical_calls": sum(other.calls for other in logical),
        "logical_claims": sum(other.infrastructure_claims for other in logical),
        "synthesizer": synthesizer,
    }


def manual_final_role_recovery(session, run, step, *, steps=None):
    from .admission import capacity_delay_seconds

    return plan_recovery(run, step, ProviderFailure(step.error_code, retryable=True),
                         **final_role_recovery_inputs(session, run, step, steps=steps),
                         capacity_delay_seconds=capacity_delay_seconds(session, exclude_run_id=run.id))


def retryable_steps(session, run, *, steps=None):
    """One eligibility policy for visible Retry and retained finish money."""
    if run.status not in {"failed", "completed_with_limitations"}:
        return []
    if (run.configuration.get("invalid_frozen_inputs") is True
            or run.configuration.get("discussion_integrity_failed") is True
            or run.configuration.get("ledger_integrity_failed") is True
            or run.configuration.get("saved_state_unavailable") is True
            or run.configuration.get("report_publication_blocked") is True):
        return []
    from .configuration import verify_frozen_briefs, verify_saved_discussion
    try:
        verify_frozen_briefs(run)
        verify_saved_discussion(session, run)
    except BudgetDenied:
        return []
    if run.configuration.get("retry_abandoned"):
        return []
    if run.configuration.get("mode", "simulated") == "live":
        # Pausing freezes active execution time, not the immutable funding
        # authorization's wall-clock expiry. No later operator file can renew
        # the deadline of this already accepted run.
        try:
            if aware(datetime.fromisoformat(run.configuration["expires_at"])) <= utcnow():
                return []
        except (KeyError, TypeError, ValueError):
            return []
    try:
        remaining = remaining_active(run)
    except BudgetDenied:
        return []
    if remaining <= 25:
        return []
    steps = steps if steps is not None else list(session.scalars(select(Step).where(Step.run_id == run.id)))
    limits = run.configuration.get("limits", {})
    try:
        checked_finish_hold(session, run)
        ledger_calls = validate_run_ledger(list(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run.id))), simulated=run.configuration.get("mode", "simulated") == "simulated")
    except BudgetDenied:
        return []
    calls = max(sum(step.calls for step in steps), ledger_calls)
    maximum_requests = min(24, limits.get("max_requests", 24))
    if calls >= maximum_requests:
        return []
    call_limit = min(2, limits.get("max_calls_per_step", 2))
    iteration = run.configuration.get("stage_iteration", 0)
    hold = session.get(BudgetOperation, f"finish_{run.id}")
    roles = hold.metadata_json.get("roles_remaining", []) if hold else ["synthesis", "audit"]
    finish_seconds = run.configuration.get("finish_policy", {}).get("reserved_active_seconds", 190)
    reasoning = inference_enabled(run.configuration)
    try:
        final_failover = final_role_failover_enabled(run.configuration)
    except ValueError:
        return []
    if reasoning:
        finish_seconds = finish_reserve_seconds(run.configuration)
    dispatch = run.configuration.get("step_dispatch", {})
    result = []
    for step in steps:
        if step.stage not in {"synthesis", "audit"} or step.stage_iteration != iteration or step.status != "failed" or step.error_code not in MANUAL_RETRY_CODES:
            continue
        if reasoning and not final_failover and step.error_code == "truncated" and dispatch.get(step.id, {}).get("inference_retry", False) is None:
            continue
        if step.stage == "synthesis" and any(other.stage == "audit" and other.status == "succeeded" for other in steps):
            # Legacy/inconsistent history cannot reuse an audit that never saw
            # a replacement synthesis. A linked run provides a new full review.
            continue
        logical = [other for other in steps if (other.stage, other.round, other.role_slot_id) == (step.stage, step.round, step.role_slot_id)]
        protected = len(roles) - int(step.stage in roles)
        if final_failover:
            recovery = manual_final_role_recovery(session, run, step, steps=steps)
            fits_time = recovery.retry
        elif reasoning:
            request_seconds = inference_settings(run.configuration, step.provider, step.stage).timeout_seconds
            fits_time = recovery_fits(stage=step.stage, remaining_seconds=remaining, wait_seconds=0,
                                      request_seconds=request_seconds, reserved_finish_seconds=finish_seconds)
        else:
            request_time = finish_seconds / 2 + 25 if step.stage == "synthesis" else 25
            fits_time = remaining > request_time
        if (fits_time and remaining > finish_seconds * protected / 2 + 25
                and sum(other.infrastructure_claims for other in logical) < 3
                and sum(other.calls for other in logical) < call_limit
                and calls + 1 + protected <= maximum_requests):
            result.append(step)
    return result


@dataclass(frozen=True)
class Recovery:
    retry: bool
    delay_seconds: float = 0
    fallback_provider: str | None = None
    clock_regressed: bool = False


def plan_recovery(run, step, failure, *, synthesizer=None, logical_calls=None, logical_claims=None, capacity_delay_seconds=0,
                  eligible_providers=None, failed_providers=()):
    calls = step.calls if logical_calls is None else logical_calls
    claims = step.infrastructure_claims if logical_claims is None else logical_claims
    call_limit = min(2, int(run.configuration.get("limits", {}).get("max_calls_per_step", 2)))
    if claims >= 3 or calls >= call_limit:
        return Recovery(False)

    def fits(wait, provider=None):
        try:
            remaining = remaining_active(run)
        except BudgetDenied as error:
            if str(error) != "clock_regression":
                raise
            return None
        request_seconds = ORDINARY_REQUEST_SECONDS
        if inference_enabled(run.configuration):
            request_seconds = inference_settings(run.configuration, provider or step.provider, step.stage).timeout_seconds
        return recovery_fits(stage=step.stage, remaining_seconds=remaining, wait_seconds=wait,
                             request_seconds=request_seconds, reserved_finish_seconds=finish_reserve_seconds(run.configuration),
                             capacity_delay_seconds=capacity_delay_seconds)

    permanent_unavailable = failure.code in {"authentication", "credit_exhausted", "model_unavailable", "capability_unverified", "provider_configuration_invalid", "circuit_open"}
    if final_role_failover_enabled(run.configuration) and step.stage in {"synthesis", "audit"}:
        if not failure.retryable and not permanent_unavailable:
            return Recovery(False)
        # The one remaining call goes to another circuit-eligible vendor.
        # This takes precedence over a provider-specific truncation ladder.
        for provider in run.configuration.get("fallbacks", {}).get(step.stage, []):
            if (provider not in PROVIDERS or provider == step.provider or provider in failed_providers
                    or eligible_providers is not None and provider not in eligible_providers
                    or step.stage == "audit" and provider == synthesizer):
                continue
            permitted = fits(0, provider)
            if permitted is None:
                return Recovery(False, clock_regressed=True)
            if permitted:
                return Recovery(True, 0, provider)
        return Recovery(False)

    if not failure.retryable:
        # Moderator transport/config unavailability can use only the existing
        # second call. Refusal never falls back to evade refusal.
        if step.stage in {"intake", "synthesis", "audit"} and permanent_unavailable:
            options = run.configuration.get("fallbacks", {}).get(step.stage, [])
            for provider in options:
                if provider != step.provider and provider in {"openai", "anthropic", "google"} and (step.stage != "audit" or provider != synthesizer):
                    permitted = fits(0, provider)
                    if permitted is None:
                        return Recovery(False, clock_regressed=True)
                    if permitted:
                        return Recovery(True, 0, provider)
        return Recovery(False)
    wait = failure.retry_after if failure.retry_after is not None else 2.5
    if not math.isfinite(wait) or wait < 0:
        wait = 2.5
    permitted = fits(wait)
    if permitted is None:
        return Recovery(False, clock_regressed=True)
    if not permitted:
        return Recovery(False)
    return Recovery(True, wait)
