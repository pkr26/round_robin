"""Frozen routing of unconfirmed advice for the temporary real-model path."""

from .context import configured_context_policy


ADVISORY_POLICY = "real-model-v0-advisory-v1"
ADVISORY_OUTPUT_INSTRUCTIONS = (
    " Outside intake, return empty questions and proposed_changes arrays. "
    "Harmless returned questions or proposed changes are retained as unconfirmed "
    "next-evidence advice without changing the brief. During intake, propose only "
    "complete typed JSON values for the listed fields; every change requires user confirmation."
)


def advisory_enabled(policy: str | None) -> bool:
    if policy is None:
        return False
    if type(policy) is not str or policy != ADVISORY_POLICY:
        raise ValueError("Unsupported frozen advisory policy")
    return True


def configured_advisory_policy(configuration: dict) -> str | None:
    if "advisory_policy" not in configuration:
        return None
    policy = configuration["advisory_policy"]
    if policy is None:
        raise ValueError("Unsupported frozen advisory policy")
    advisory_enabled(policy)
    if configured_context_policy(configuration) is None:
        raise ValueError("Frozen advisory policy requires its context policy")
    return policy


def advisory_policy_descriptor() -> dict:
    return {
        "version": ADVISORY_POLICY,
        "output_instructions": ADVISORY_OUTPUT_INSTRUCTIONS,
        "routing": {"intake": "confirmation-required", "non_intake": "next-evidence-advisory"},
        "retention": {"questions": "verbatim", "proposed_changes": "verbatim",
            "confirmed": False, "changes_brief": False},
        "non_intake": {"normalized_questions": [], "normalized_proposed_changes": [],
            "typed_value_validation": False, "duplicate_change_fields": "retain",
            "substantive_schema_and_reference_checks": "preserved"},
        "intake": {"complete_typed_values_required": True, "confirmation_required": True,
            "invalid_change": "retain-unconfirmed", "duplicate_change_fields": "retain-all-unconfirmed"},
    }
