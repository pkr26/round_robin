"""Retained executable discussion policies. Changes require a new version."""

from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Callable


def _v2_next_stage(policy, current, successful_providers=(), *, profile,
                   confirmation_required=False, material_findings=False, correction_admitted=False):
    successful = len(set(successful_providers))
    if current == "intake":
        return "publication" if not successful else "awaiting_input" if confirmation_required else "proposals"
    if current in {"proposal", "proposals"}:
        selected = policy["profiles"][profile]
        return selected["after_proposals"] if successful >= selected["minimum_proposals"] else "publication"
    if current == "critique" and profile == "bounded_debate":
        return "evidence_review"
    if current == "evidence_review" and profile == "bounded_debate":
        return "revision" if material_findings else "synthesis"
    if current == "revision" and profile == "bounded_debate":
        return "synthesis"
    if current == "synthesis":
        return "audit" if successful else "publication"
    if current == "audit":
        return "synthesis" if correction_admitted else "publication"
    raise ValueError("Unsupported discussion stage")


def _v2_mandatory_tail_seconds(policy, stage, reserved_seconds=190):
    tail = max(190.0, float(reserved_seconds))
    return 0.0 if stage == "audit" else tail / 2 if stage == "synthesis" else tail


def _v2_request_window_seconds(policy, *, stage, remaining_seconds, reserved_finish_seconds=190,
                               wait_seconds=0, capacity_delay_seconds=0):
    protected = (_v2_mandatory_tail_seconds(policy, stage, reserved_finish_seconds)
                 + policy["persistence_margin_seconds"]
                 + max(0.0, wait_seconds) + max(0.0, capacity_delay_seconds))
    return remaining_seconds - protected


def _v2_recovery_fits(policy, *, stage, remaining_seconds, wait_seconds, request_seconds=90,
                      reserved_finish_seconds=190, capacity_delay_seconds=0):
    return _v2_request_window_seconds(policy, stage=stage, remaining_seconds=remaining_seconds,
        reserved_finish_seconds=reserved_finish_seconds, wait_seconds=wait_seconds,
        capacity_delay_seconds=capacity_delay_seconds) > max(0.0, request_seconds)


def _v2_optional_cutoff_reached(policy, *, remaining_seconds, reserved_finish_seconds=190,
                               capacity_delay_seconds=0):
    return (remaining_seconds <= _v2_mandatory_tail_seconds(policy, "proposal", reserved_finish_seconds)
            + max(0.0, capacity_delay_seconds) + policy["persistence_margin_seconds"])


def _v2_correction_required(policy, *, audit_passed, critical_defects=(), iteration=0, open_objections=()):
    if iteration >= policy["maximum_corrections"]:
        return False
    unresolved = any(item.get("severity") in {"material", "critical"}
                     and item.get("status", "open") in {"open", "answered_pending_review"}
                     for item in open_objections)
    target = bool(critical_defects) or unresolved
    return target and (audit_passed is not True or bool(critical_defects) or unresolved)


@dataclass(frozen=True)
class PolicyEngine:
    next_stage: Callable
    mandatory_tail_seconds: Callable
    request_window_seconds: Callable
    recovery_fits: Callable
    optional_cutoff_reached: Callable
    correction_required: Callable


BOUNDED_REVIEW_V2_ENGINE = PolicyEngine(
    next_stage=_v2_next_stage,
    mandatory_tail_seconds=_v2_mandatory_tail_seconds,
    request_window_seconds=_v2_request_window_seconds,
    recovery_fits=_v2_recovery_fits,
    optional_cutoff_reached=_v2_optional_cutoff_reached,
    correction_required=_v2_correction_required,
)


@dataclass(frozen=True)
class PolicyVersion:
    version: str
    canonical_policy: str
    profile_scoped: bool
    engine: PolicyEngine

    def __post_init__(self):
        policy = self.policy
        if (type(self.version) is not str or type(self.canonical_policy) is not str
                or type(self.profile_scoped) is not bool or type(policy) is not dict
                or policy.get("version") != self.version or type(policy.get("profiles")) is not dict
                or not isinstance(self.engine, PolicyEngine)):
            raise ValueError("Invalid registered discussion policy")

    @property
    def policy(self):
        # Return a private working copy, never mutable registered state.
        return json.loads(self.canonical_policy)

    def descriptor(self, profile):
        policy = self.policy
        if type(profile) is not str or profile not in policy["profiles"]:
            raise ValueError("Unsupported discussion policy profile")
        if self.profile_scoped:
            selected = policy["profiles"][profile]
            policy = {key: value for key, value in policy.items() if key != "profiles"}
            payload = {"policy": policy, "profile": profile, "profile_policy": selected}
        else:
            payload = {"policy": policy, "profile": profile}
        return {"version": self.version, "profile": profile,
                "sha256": sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()}


LEGACY_POLICY_VERSION = "bounded-independent-review-v2"
PROFILE_POLICY_VERSION = "bounded-independent-review-v3"

# Preserve the exact historical body for existing v2 descriptors. Several keys
# are disclosures only; this registry does not expand the legacy algorithm.
_V2_POLICY_JSON = json.dumps({
    "version": LEGACY_POLICY_VERSION,
    "stages": ["intake", "proposals", "synthesis", "audit", "publication"],
    "independent_proposals": 3,
    "minimum_proposals": 2,
    "maximum_corrections": 1,
    "maximum_logical_calls": 2,
    "maximum_infrastructure_claims": 3,
    "request_bound_seconds": 90,
    "persistence_margin_seconds": 25,
    "retry_not_before": True,
    "correction_requires_material_target": True,
    "profiles": {
        "independent_review": {"minimum_proposals": 2, "after_proposals": "synthesis"},
        "single_provider": {"minimum_proposals": 1, "after_proposals": "synthesis"},
        "bounded_debate": {"minimum_proposals": 2, "after_proposals": "critique"},
    },
}, sort_keys=True, separators=(",", ":"))
_v3_policy = json.loads(_V2_POLICY_JSON)
_v3_policy["version"] = PROFILE_POLICY_VERSION

BOUNDED_REVIEW_V2 = PolicyVersion(LEGACY_POLICY_VERSION, _V2_POLICY_JSON, False, BOUNDED_REVIEW_V2_ENGINE)
BOUNDED_REVIEW_V3 = PolicyVersion(PROFILE_POLICY_VERSION,
    json.dumps(_v3_policy, sort_keys=True, separators=(",", ":")), True, BOUNDED_REVIEW_V2_ENGINE)
del _v3_policy
