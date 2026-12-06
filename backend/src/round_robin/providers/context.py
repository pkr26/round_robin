"""Frozen, temporary context limits for the Phase-0 real-model path."""


REAL_MODEL_POLICY = "real-model-v0-context-v1"
REAL_MODEL_MAX_PACKET_BYTES = 400_000
REAL_MODEL_MAX_INITIAL_PACKET_BYTES = 200_000
REAL_MODEL_OUTPUT_INSTRUCTIONS = (
    " Preserve every material concern; provide complete assessments and objection responses "
    "within the declared schema."
)


def real_model_enabled(policy: str | None) -> bool:
    if policy is None:
        return False
    if type(policy) is not str or policy != REAL_MODEL_POLICY:
        raise ValueError("Unsupported frozen context policy")
    return True


def configured_context_policy(configuration: dict) -> str | None:
    if "real_model_policy" not in configuration:
        return None
    policy = configuration["real_model_policy"]
    if policy is None:
        raise ValueError("Unsupported frozen context policy")
    real_model_enabled(policy)
    return policy


def packet_byte_limits(policy: str | None) -> tuple[int, int]:
    if real_model_enabled(policy):
        return REAL_MODEL_MAX_PACKET_BYTES, REAL_MODEL_MAX_INITIAL_PACKET_BYTES
    # Legacy limits remain owned by the original request contract.
    from .base import MAX_INITIAL_PACKET_BYTES, MAX_PACKET_BYTES

    return MAX_PACKET_BYTES, MAX_INITIAL_PACKET_BYTES


def context_policy_descriptor() -> dict:
    return {
        "version": REAL_MODEL_POLICY,
        "max_packet_bytes": REAL_MODEL_MAX_PACKET_BYTES,
        "max_initial_packet_bytes": REAL_MODEL_MAX_INITIAL_PACKET_BYTES,
        "max_contribution_footprint": None,
        "output_instructions": REAL_MODEL_OUTPUT_INSTRUCTIONS,
        "wire_compaction": "deduplicated-claims-latest-answer-v1",
    }
