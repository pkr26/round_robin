"""One useful-deadline policy for new work, recovery and provider dispatch.

The 50-second p50 defaults are UNCALIBRATED planning assumptions pending the
owner-approved M1 measurements. A smaller declared estimate cannot lower the
45-second useful floor. This safety repair never changes wire or graph identity.
"""

from pydantic import ValidationError

from round_robin.providers.inference import OUTPUT_TOKENS, inference_settings
from round_robin.schemas.provider_configuration import LatencyConfiguration

from .budget import BudgetDenied
from .protocol import finish_reserve_seconds, recovery_fits, request_window_seconds, verify_policy


def useful_deadline_seconds(configuration, stage):
    try:
        configured = configuration.get("latency")
        latency = LatencyConfiguration.model_validate({} if configured is None else configured)
    except (ValidationError, TypeError, ValueError):
        raise BudgetDenied("frozen_request_contract_changed") from None
    return max(45.0, 1.2 * latency.stage_p50_seconds.get(stage, 50.0))


def request_timeout_seconds(configuration, stage, provider, remaining_seconds, *, retry=False,
                            wait_seconds=0, capacity_delay_seconds=0):
    """Return a useful bounded timeout, or refuse before any paid authorization.

    First calls can use an exact useful minimum. Recovery retains the existing
    stricter requirement that its entire 90/150-second request bound fits.
    """
    if not verify_policy(configuration):
        raise BudgetDenied("discussion_policy_incompatible")
    if stage not in OUTPUT_TOKENS:
        raise BudgetDenied("invalid_request_limits")
    hard_bound = inference_settings(configuration, provider, stage).timeout_seconds
    reserve = finish_reserve_seconds(configuration)
    available = request_window_seconds(stage=stage, remaining_seconds=remaining_seconds,
        reserved_finish_seconds=reserve, wait_seconds=wait_seconds,
        capacity_delay_seconds=capacity_delay_seconds, configuration=configuration)
    timeout = min(float(hard_bound), available)
    if (not timeout >= useful_deadline_seconds(configuration, stage)
            or retry and not recovery_fits(stage=stage, remaining_seconds=remaining_seconds,
                wait_seconds=wait_seconds, request_seconds=hard_bound,
                reserved_finish_seconds=reserve, capacity_delay_seconds=capacity_delay_seconds,
                configuration=configuration)):
        raise BudgetDenied("finish_time_reserve")
    return timeout


def minimum_active_seconds(configuration):
    """Time for one intake, a parallel proposal wave, and the protected tail.

    Validate only when accepting new work, never while saving an already-paid
    receipt against a previously accepted short operator configuration.
    """
    for stage in ("intake", "proposal", "synthesis", "audit"):
        if stage == "proposal":
            providers = ("openai", "anthropic", "google")
        elif stage in {"intake", "synthesis"}:
            # Initial moderator selection is independent of recovery ordering.
            providers = {configuration.get("moderators", {}).get(stage, "openai"),
                         *configuration.get("fallbacks", {}).get(stage, [])}
        else:
            providers = configuration.get("fallbacks", {}).get("audit", ["google", "anthropic", "openai"])
        if any(useful_deadline_seconds(configuration, stage)
               >= inference_settings(configuration, provider, stage).timeout_seconds
               for provider in providers):
            raise BudgetDenied("finish_time_reserve")
    return (useful_deadline_seconds(configuration, "intake")
            + useful_deadline_seconds(configuration, "proposal")
            + finish_reserve_seconds(configuration) + 50)
