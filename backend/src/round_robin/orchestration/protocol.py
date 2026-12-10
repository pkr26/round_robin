"""Pure discussion decisions selected by each run's retained policy identity.

The graph is deliberately finite. Resource bounds protect an opportunity for
mandatory review; they cannot promise provider availability or factual truth.
"""
from dataclasses import dataclass
from types import MappingProxyType

from .protocol_versions import (
    BOUNDED_REVIEW_V2, BOUNDED_REVIEW_V3, LEGACY_POLICY_VERSION,
    PROFILE_POLICY_VERSION, PolicyEngine, PolicyVersion,
)


CURRENT_POLICY_VERSION = PROFILE_POLICY_VERSION
POLICY_REGISTRY = MappingProxyType({
    BOUNDED_REVIEW_V2.version: BOUNDED_REVIEW_V2,
    BOUNDED_REVIEW_V3.version: BOUNDED_REVIEW_V3,
})
# Historical authoring/probe compatibility. Neither identity nor execution reads
# this mutable copy; deployed changes add a named immutable registry entry.
POLICY = BOUNDED_REVIEW_V2.policy


@dataclass(frozen=True)
class ResolvedPolicy:
    version: PolicyVersion
    profile: str


def policy_descriptor(profile="independent_review", *, version=None):
    selected = CURRENT_POLICY_VERSION if version is None else version
    if type(selected) is not str or selected not in POLICY_REGISTRY:
        raise ValueError("Unsupported discussion policy version")
    return POLICY_REGISTRY[selected].descriptor(profile)


def resolve_policy(configuration=None, *, profile=None, production=False):
    if configuration is not None and type(configuration) is not dict:
        raise ValueError("Invalid discussion policy configuration")
    frozen = None if configuration is None else configuration.get("discussion_policy")
    if frozen is None:
        # A missing historical marker never follows the current-version pointer.
        selected = POLICY_REGISTRY[LEGACY_POLICY_VERSION]
        selected_profile = "independent_review" if profile is None else profile
        selected.descriptor(selected_profile)
    else:
        if (type(frozen) is not dict or set(frozen) != {"version", "profile", "sha256"}
                or any(type(frozen[key]) is not str for key in ("version", "profile", "sha256"))):
            raise ValueError("Invalid discussion policy descriptor")
        selected = POLICY_REGISTRY.get(frozen["version"])
        if selected is None or frozen != selected.descriptor(frozen["profile"]):
            raise ValueError("Unsupported discussion policy identity")
        selected_profile = frozen["profile"]
        if profile is not None and profile != selected_profile:
            raise ValueError("Discussion policy profile mismatch")
    if production and selected_profile != "independent_review":
        raise ValueError("Unsupported production discussion profile")
    return ResolvedPolicy(selected, selected_profile)


def verify_policy(configuration):
    try:
        resolve_policy(configuration, production=True)
        return True
    except (ValueError, TypeError, KeyError):
        return False


def next_stage(current, successful_providers=(), *, profile=None, configuration=None,
               confirmation_required=False, material_findings=False, correction_admitted=False):
    """Transition after a settled barrier using the selected executable version."""
    selected = resolve_policy(configuration, profile=profile)
    return selected.version.engine.next_stage(selected.version.policy, current, successful_providers,
        profile=selected.profile, confirmation_required=confirmation_required,
        material_findings=material_findings, correction_admitted=correction_admitted)


def finish_reserve_seconds(configuration):
    from round_robin.providers.inference import minimum_finish_seconds

    disclosed = configuration.get("finish_policy", {}).get("reserved_active_seconds", 190)
    return max(float(disclosed), minimum_finish_seconds(configuration))


def mandatory_tail_seconds(stage, reserved_seconds=190, configuration=None, *, profile=None):
    selected = resolve_policy(configuration, profile=profile)
    return selected.version.engine.mandatory_tail_seconds(selected.version.policy, stage, reserved_seconds)


def request_window_seconds(*, stage, remaining_seconds, reserved_finish_seconds=190,
                           wait_seconds=0, capacity_delay_seconds=0, configuration=None, profile=None):
    selected = resolve_policy(configuration, profile=profile)
    return selected.version.engine.request_window_seconds(selected.version.policy,
        stage=stage, remaining_seconds=remaining_seconds, reserved_finish_seconds=reserved_finish_seconds,
        wait_seconds=wait_seconds, capacity_delay_seconds=capacity_delay_seconds)


def recovery_fits(*, stage, remaining_seconds, wait_seconds, request_seconds=90,
                  reserved_finish_seconds=190, capacity_delay_seconds=0, configuration=None, profile=None):
    selected = resolve_policy(configuration, profile=profile)
    return selected.version.engine.recovery_fits(selected.version.policy,
        stage=stage, remaining_seconds=remaining_seconds, wait_seconds=wait_seconds,
        request_seconds=request_seconds, reserved_finish_seconds=reserved_finish_seconds,
        capacity_delay_seconds=capacity_delay_seconds)


def optional_cutoff_reached(*, remaining_seconds, reserved_finish_seconds=190,
                            capacity_delay_seconds=0, configuration=None, profile=None):
    selected = resolve_policy(configuration, profile=profile)
    return selected.version.engine.optional_cutoff_reached(selected.version.policy,
        remaining_seconds=remaining_seconds, reserved_finish_seconds=reserved_finish_seconds,
        capacity_delay_seconds=capacity_delay_seconds)


def correction_required(*, audit_passed, critical_defects=(), iteration=0, open_objections=(),
                        configuration=None, profile=None):
    selected = resolve_policy(configuration, profile=profile)
    return selected.version.engine.correction_required(selected.version.policy,
        audit_passed=audit_passed, critical_defects=critical_defects,
        iteration=iteration, open_objections=open_objections)
