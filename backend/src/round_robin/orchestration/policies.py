import math
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select

from round_robin.database.models import BudgetOperation, Step, utcnow

from .budget import BudgetDenied, aware, checked_finish_hold, validate_run_ledger, remaining_active
from .circuits import POLICY as CIRCUIT_POLICY

#: The failures of a synthesis or audit step that its owner's manual Retry may send again. Each is a code the product sets
#: (backend/tests/providers/test_circuit_half_open.py keeps it so; orchestration-control-11).
MANUAL_RETRY_CODES = {"connection_failure", "timeout", "rate_limit", "transient", "transport_failure", "response_limit", "schema_invalid", "invalid_reference", "missing_audit_result", "malformed_response", "truncated", "empty", "worker_lost_after_authorization", "lease_expired"}
#: The roles that move to a fallback provider when theirs is unavailable; any other role (a proposal) never switches.
MODERATOR_STAGES = frozenset({"intake", "synthesis", "audit"})
#: The fences of a run: each says that something its result rests on failed a check, or that its own transition raised
#: (report_publication_blocked, controller.quarantine_run). A fenced run is not reopened by a Retry, and a council meeting's
#: decision is not computed again on it (docs/adr/0031). The finding reuse-lineage-assessments-3 arose where two such lists
#: differed, so there is one.
FENCES = ("invalid_frozen_inputs", "discussion_integrity_failed", "ledger_integrity_failed", "saved_state_unavailable", "report_publication_blocked")


def fenced(run):
    """Whether one of FENCES is set in the run's configuration."""
    return any(run.configuration.get(name) is True for name in FENCES)


def retryable_steps(session, run, *, steps=None):
    """One eligibility policy for visible Retry and retained finish money."""
    if run.status not in {"failed", "completed_with_limitations"}:
        return []
    if fenced(run):
        return []
    from .configuration import verify_frozen_briefs, verify_saved_discussion
    try:
        verify_frozen_briefs(run)
        verify_saved_discussion(session, run)
    except BudgetDenied:
        return []
    if run.configuration.get("retry_abandoned"):
        return []
    from .protocol import verify_policy
    if not verify_policy(run.configuration):
        # The running release lacks the protocol version this run pinned (after a rollback), or its descriptor was altered:
        # the worker would refuse the retried call (discussion_policy_incompatible), so no Retry is offered and no finish
        # money is kept for one (orchestration-control-8; docs/adr/0013).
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
    from .protocol import pinned_policy, recovery_fits
    policy = pinned_policy(run.configuration)
    result = []
    for step in steps:
        if step.stage not in {"synthesis", "audit"} or step.stage_iteration != iteration or step.status != "failed" or step.error_code not in MANUAL_RETRY_CODES:
            continue
        if step.stage == "synthesis" and any(other.stage == "audit" and other.status == "succeeded" for other in steps):
            # Legacy/inconsistent history cannot reuse an audit that never saw
            # a replacement synthesis. A linked run provides a new full review.
            continue
        logical = [other for other in steps if (other.stage, other.round, other.role_slot_id) == (step.stage, step.round, step.role_slot_id)]
        protected = len(roles) - int(step.stage in roles)
        # Retry is offered only when the worker would send the retried call now: with at least its stage's minimum viable
        # deadline before the stage's mandatory tail, which holds the protected roles (worker-dispatch-5; docs/adr/0010).
        if (sum(other.infrastructure_claims for other in logical) < 3 and sum(other.calls for other in logical) < call_limit
                and calls + 1 + protected <= maximum_requests
                and recovery_fits(stage=step.stage, remaining_seconds=remaining, wait_seconds=0, reserved_finish_seconds=finish_seconds,
                                  policy=policy)):
            result.append(step)
    return result


@dataclass(frozen=True)
class Recovery:
    retry: bool
    delay_seconds: float = 0
    fallback_provider: str | None = None
    clock_regressed: bool = False


@dataclass(frozen=True)
class TruncationRung:
    """The request a truncated answer is retried with on the same provider: a lower effort or a larger cap, never the same."""
    max_output_tokens: int
    reasoning_effort: str | None
    rung: str


def truncation_rung(*, max_output_tokens, reasoning_effort, accepted_efforts, token_ceiling, output_tokens=None, reasoning_tokens=None):
    """The truncation ladder (IMPROVEMENT_PLAN 4.3; providers/base.py TRUNCATION_LADDER; docs/adr/0007).

    ``max_output_tokens`` and ``reasoning_effort`` are what the truncated request was sent with (the effort is None when
    the model takes no reasoning control, so changing it would change nothing that is sent); ``accepted_efforts`` are the
    model's; ``token_ceiling`` is the largest cap the provider may be sent, the lower of the ceiling and the operator's
    billable bound. When the vendor reported that reasoning took at least 60% of the output, the effort drops one
    accepted level; otherwise the cap grows by half up to the ceiling; if the preferred change is impossible the other is
    tried. Returns None when neither can change the request: then only another provider can (plan_recovery).
    """
    from round_robin.providers.base import REASONING_EFFORTS, TRUNCATION_LADDER
    lower = None
    if reasoning_effort in REASONING_EFFORTS:
        below = [value for value in REASONING_EFFORTS[:REASONING_EFFORTS.index(reasoning_effort)] if value in accepted_efforts]
        lower = below[-1] if below else None
    raised = min(token_ceiling, math.ceil(max_output_tokens * TRUNCATION_LADDER["cap_growth"]))
    raise_cap = TruncationRung(raised, reasoning_effort, "raise_cap") if raised > max_output_tokens else None
    lower_effort = TruncationRung(max_output_tokens, lower, "lower_effort") if lower else None
    reasoning_heavy = (type(output_tokens) is int and type(reasoning_tokens) is int and output_tokens > 0
                       and reasoning_tokens / output_tokens >= TRUNCATION_LADDER["lower_effort_when_reasoning_share_at_least"])
    preferred = (lower_effort, raise_cap) if reasoning_heavy else (raise_cap, lower_effort)
    return next((rung for rung in preferred if rung is not None), None)


def plan_recovery(run, step, failure, *, synthesizer=None, logical_calls=None, logical_claims=None, capacity_delay_seconds=0, resend_allowed=True):
    """The recovery for one failed call: a retry on the same provider, a moderator fallback, or none.

    ``resend_allowed`` is False when the same request may not be sent again (a truncated answer whose ladder can change
    nothing, worker/tasks.py), and ``failure.retry_declined`` is set when the vendor said not to retry it (``x-should-retry:
    false``, providers/error_classifier.py): either way a moderator role moves to its next fallback provider at once, and
    any other role stops.

    A retry waits as long as the vendor asked (``failure.retry_after``, never capped; providers/error_classifier.py), or
    2.5 seconds when it named no wait, and is scheduled only when the call it sends still gets its stage's minimum viable
    deadline after that wait (protocol.recovery_fits). When the vendor's wait does not fit, a moderator role moves to its
    fallback provider at once and any other role makes no second call, rather than retrying sooner than the vendor allows
    (real-llm-robustness-10; docs/adr/0019).
    """
    calls = step.calls if logical_calls is None else logical_calls
    claims = step.infrastructure_claims if logical_claims is None else logical_claims
    call_limit = min(2, int(run.configuration.get("limits", {}).get("max_calls_per_step", 2)))
    if claims >= 3 or calls >= call_limit:
        return Recovery(False)

    def fits(wait):
        from .protocol import pinned_policy, recovery_fits
        try:
            remaining = remaining_active(run)
        except BudgetDenied as error:
            if str(error) != "clock_regression":
                raise
            return None
        return recovery_fits(stage=step.stage, remaining_seconds=remaining, wait_seconds=wait,
                             reserved_finish_seconds=run.configuration.get("finish_policy", {}).get("reserved_active_seconds", 190),
                             capacity_delay_seconds=capacity_delay_seconds, policy=pinned_policy(run.configuration))

    def fallback():
        # A moderator role's next fallback provider, sent at once; any other role, or no fallback that fits, stops here.
        if step.stage in MODERATOR_STAGES:
            for provider in run.configuration.get("fallbacks", {}).get(step.stage, []):
                if provider != step.provider and provider in {"openai", "anthropic", "google"} and (step.stage != "audit" or provider != synthesizer):
                    permitted = fits(0)
                    if permitted is None:
                        return Recovery(False, clock_regressed=True)
                    if not permitted:
                        return Recovery(False)
                    return Recovery(True, 0, provider)
        return Recovery(False)

    if failure.code == "circuit_open" and step.stage not in MODERATOR_STAGES:
        # A proposal has no fallback provider, so it waits out a short open circuit, for the time the circuit named
        # (orchestration/circuits.py Verdict) and at most its first open period, when the call it then sends still gets
        # its stage's minimum viable deadline; otherwise it makes no call. A longer wait is a reopened circuit, whose
        # provider just failed a probe, or another attempt's probe in flight: unlike a vendor's named wait (ADR 0019), it
        # promises nothing, and waiting would hold the deployment's one admission slot for minutes and then probe into the
        # outage. Nothing was sent, so the wait uses none of its calls (orchestration-control-11; docs/adr/0020). A
        # moderator role moves to its fallback provider at once, below.
        wait = failure.retry_after
        if type(wait) not in (int, float) or not math.isfinite(wait) or wait < 0 or wait > CIRCUIT_POLICY.open_seconds:
            return Recovery(False)
        permitted = fits(wait)
        if permitted is None:
            return Recovery(False, clock_regressed=True)
        return Recovery(True, wait) if permitted else Recovery(False)
    if not failure.retryable or not resend_allowed:
        # Moderator transport/config unavailability can use only the existing
        # second call. Refusal never falls back to evade refusal. A truncated answer that its own provider could only be
        # sent unchanged again moves to another provider instead, whose request differs. An account the vendor limited or
        # disabled (Gemini PUP_LIMITED_DISABLED, providers/http.py STOP_REASONS) is unavailable like a refused key, and so
        # is an exhausted credit or quota, including any 429 that does not name a rate limit (providers/error_classifier.py).
        # A failure whose retry the vendor declined (x-should-retry: false) is not sent to that provider again either, so a
        # moderator role moves on at once, as for any request its provider would only refuse again (real-llm-robustness-10).
        # So does a vendor's refusal of the output schema itself (provider_schema_rejected, which only a run frozen with
        # ROUND_ROBIN_REAL_MODEL_V0 records; providers/http.py): its provider would refuse the same schema again, while the
        # fallback provider is sent its own vendor's schema (gap-vendor-schema-1 and -2; docs/adr/0021).
        permanent_unavailable = failure.code in {"authentication", "credit_exhausted", "model_unavailable", "capability_unverified", "provider_configuration_invalid", "circuit_open", "account_restricted",
                                                 "provider_schema_rejected"}
        if permanent_unavailable or getattr(failure, "retry_declined", False) or failure.retryable and not resend_allowed:
            return fallback()
        return Recovery(False)
    wait = failure.retry_after if failure.retry_after is not None else 2.5
    if not math.isfinite(wait) or wait < 0:
        wait = 2.5
    permitted = fits(wait)
    if permitted is None:
        return Recovery(False, clock_regressed=True)
    if not permitted:
        # The wait the vendor asked for does not fit the time left before the stage's tail: never retry sooner than it
        # allows. A moderator role moves to its fallback provider at once; a failure that named no wait stops as before.
        return fallback() if failure.retry_after is not None else Recovery(False)
    return Recovery(True, wait)
