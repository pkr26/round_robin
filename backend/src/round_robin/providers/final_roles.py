"""Frozen recovery routing for the temporary real-model final roles."""

from .advisory import configured_advisory_policy


FINAL_ROLE_POLICY = "real-model-v0-final-role-failover-v1"


def final_role_failover_enabled(configuration: dict) -> bool:
    if "final_role_policy" not in configuration:
        return False
    policy = configuration["final_role_policy"]
    if type(policy) is not str or policy != FINAL_ROLE_POLICY:
        raise ValueError("Unsupported frozen final-role policy")
    if configured_advisory_policy(configuration) is None:
        raise ValueError("Frozen final-role policy requires its advisory policy")
    return True


def final_role_policy_descriptor() -> dict:
    return {
        "version": FINAL_ROLE_POLICY,
        "stages": ["synthesis", "audit"],
        "retryable_failure": "different-declared-eligible-provider",
        "selection": "saved-order-excluding-failed-providers-and-active-circuits",
        "health_scope": "deployment-provider-model-credential",
        "half_open_probe": "claimed-only-at-authorization",
        "independent_auditor": True,
        "no_eligible_provider": "terminal-limited-outcome",
        "cross_vendor_inference": "target-frozen-initial-profile",
        "same_vendor_truncation_ladder": False,
        "maximum_logical_calls": 2,
        "maximum_infrastructure_claims": 3,
        "original_funding_and_time_limits": True,
    }
