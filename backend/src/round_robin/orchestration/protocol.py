"""Pure, versioned decisions shared by durable and experimental executors.

The graph is deliberately finite. Resource bounds protect an opportunity for
mandatory review; they cannot promise provider availability or factual truth.
"""
from hashlib import sha256
import json
import math


POLICY = {
    "version": "bounded-independent-review-v2",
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
}


def policy_descriptor(profile="independent_review"):
    if profile not in POLICY["profiles"]:
        raise ValueError("Unsupported discussion policy profile")
    return {"version": POLICY["version"], "profile": profile,
            "sha256": sha256(json.dumps({"policy": POLICY, "profile": profile}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()}


def verify_policy(configuration):
    # Legacy accepted runs retain their finite graph/counters. Safety repairs
    # do not add calls or renew their allowance. Unknown identities fail closed.
    frozen = configuration.get("discussion_policy")
    return frozen is None or frozen == policy_descriptor()


def next_stage(current, successful_providers=(), *, profile="independent_review",
               confirmation_required=False, material_findings=False, correction_admitted=False):
    """Transition after a settled barrier; executor separately proves admission.

    Distinct successful identities, rather than response count, satisfy quorum.
    Experiments explicitly select their ablation profile; production uses only
    independent_review. All profiles terminate after the separately bounded
    correction decision.
    """
    if profile not in POLICY["profiles"]:
        raise ValueError("Unsupported discussion policy profile")
    successful = len(set(successful_providers))
    if current == "intake":
        return "publication" if not successful else "awaiting_input" if confirmation_required else "proposals"
    if current in {"proposal", "proposals"}:
        selected = POLICY["profiles"][profile]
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


def mandatory_tail_seconds(stage, reserved_seconds=190):
    # The configured tail may be larger, never smaller than two bounded calls
    # plus five seconds of per-stage persistence. Retry/fallback is contingent
    # unless separately admitted against the original remaining allowance.
    tail = max(190.0, float(reserved_seconds))
    return 0.0 if stage == "audit" else tail / 2 if stage == "synthesis" else tail


def recovery_fits(*, stage, remaining_seconds, wait_seconds, request_seconds=90,
                  reserved_finish_seconds=190, capacity_delay_seconds=0):
    required = (max(0.0, wait_seconds) + max(0.0, request_seconds)
                + mandatory_tail_seconds(stage, reserved_finish_seconds)
                + max(0.0, capacity_delay_seconds) + POLICY["persistence_margin_seconds"])
    return remaining_seconds > required


def optional_cutoff_reached(*, remaining_seconds, reserved_finish_seconds=190, capacity_delay_seconds=0):
    # An infinite, undefined or negative capacity estimate (capacity that cannot be inspected) is no evidence that the
    # mandatory tail lacks time, and skipping optional work frees no capacity, so it never skips optional work: it counts
    # as no delay (budget-admission-2; docs/adr/0005). Retries and corrections still refuse on it (recovery_fits).
    delay = capacity_delay_seconds if math.isfinite(capacity_delay_seconds) and capacity_delay_seconds > 0 else 0.0
    return remaining_seconds <= mandatory_tail_seconds("proposal", reserved_finish_seconds) + delay + POLICY["persistence_margin_seconds"]


#: The statuses of a proposal whose call was not sent: the finish cutoff may skip these, and only these. A step that is
#: ``authorized`` may already have been sent and paid for, so it is never skipped (orchestration-control-2; docs/adr/0009).
UNSENT_STATUSES = frozenset({"pending", "claimed"})


def unsent_proposals_cut(*, remaining_seconds, reserved_finish_seconds=190, capacity_delay_seconds=0, sent_providers=(),
                         profile="independent_review"):
    """Whether the proposal stage's finish cutoff skips its unsent proposals now (orchestration-control-2; docs/adr/0009).

    The cutoff never skips a sent proposal: its deadline already ends before the mandatory tail (worker/tasks.py
    build_request), so the stage's barrier waits for its result. ``sent_providers`` are the distinct providers whose
    proposal succeeded or is in flight. Once the remaining time leaves no room before the tail for another proposal call
    (the threshold without any capacity delay, where the worker would refuse to send it with finish_time_reserve), the
    unsent proposals are skipped. Before that, a capacity delay skips them only while the sent ones can still reach the
    quorum: a cut below quorum ends the meeting without the finish that the cutoff exists to protect.
    """
    if not optional_cutoff_reached(remaining_seconds=remaining_seconds, reserved_finish_seconds=reserved_finish_seconds,
                                   capacity_delay_seconds=capacity_delay_seconds):
        return False
    if optional_cutoff_reached(remaining_seconds=remaining_seconds, reserved_finish_seconds=reserved_finish_seconds):
        return True
    return len(set(sent_providers)) >= POLICY["profiles"][profile]["minimum_proposals"]


def minimum_active_seconds(reserved_finish_seconds=190):
    """The least active time a meeting can be configured with (orchestration-control-2; docs/adr/0009).

    It holds the stages before the mandatory finish at their full request timeouts (providers/base.py STAGE_REQUESTS:
    intake, then the proposals, which run side by side), then the mandatory tail with the persistence margin that every
    pre-finish deadline keeps (worker/tasks.py build_request). With less, a slow intake leaves the proposals less than
    their own timeout, or none at all.
    """
    from round_robin.providers.base import STAGE_REQUESTS
    return (STAGE_REQUESTS["intake"].timeout_seconds + STAGE_REQUESTS["proposal"].timeout_seconds
            + mandatory_tail_seconds("proposal", reserved_finish_seconds) + POLICY["persistence_margin_seconds"])


def correction_required(*, audit_passed, critical_defects=(), iteration=0, open_objections=()):
    if iteration >= POLICY["maximum_corrections"]:
        return False
    unresolved = any(item.get("severity") in {"material", "critical"}
                     and item.get("status", "open") in {"open", "answered_pending_review"}
                     for item in open_objections)
    # A negative boolean alone does not supply an actionable correction target.
    target = bool(critical_defects) or unresolved
    return target and (audit_passed is not True or bool(critical_defects) or unresolved)
