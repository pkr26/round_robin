"""Pure, versioned decisions shared by durable and experimental executors.

The graph is deliberately finite. Resource bounds protect an opportunity for
mandatory review; they cannot promise provider availability or factual truth.

Every run executes the protocol version it pinned (orchestration-control-8; docs/adr/0013). ``POLICY_VERSIONS`` holds
every released version, each immutable and identified by a digest of its own document. Preflight freezes the current
version's descriptor into a new run (``policy_descriptor``), every new authorization checks it (``verify_policy``), and
the decisions below read their limits from the version the run pinned (``pinned_policy``), never from the newest one. A
protocol change is released as a new version: it never changes a released version or any descriptor, so meetings that
are queued, running or awaiting the owner's answers when it is deployed finish under the version they started with.

Each decision takes the version as ``policy=``. Without it a decision reads the current version, which only checks made
for a new run (an operator file at preflight) and the retired study runner rely on: every production call passes the
run's pinned version, and backend/tests/test_protocol_pinned_limits.py fails on any call that does not.
"""
from collections.abc import Mapping
from dataclasses import dataclass, field
from hashlib import sha256
import json
import math
from types import MappingProxyType


#: How a version's descriptor digests its document. bounded-independent-review-v2 is identified by its whole document,
#: every profile included, exactly as policy_descriptor() hashed the single POLICY dict before the registry, so the
#: descriptors that runs froze then still verify byte for byte. Every later version is identified by its document with
#: only the selected profile, so an edit to one profile (an experiment arm, say) never changes another's descriptor.
WHOLE_POLICY_IDENTITY = "whole-policy"
SELECTED_PROFILE_IDENTITY = "selected-profile-v1"
_WHOLE_POLICY_VERSIONS = frozenset({"bounded-independent-review-v2"})
#: A version's document. A version states only what the executor can run, and PolicyVersion refuses any other document,
#: so no version can claim a limit the executor does not apply (orchestration-control-8; docs/adr/0013). Relaxing one of
#: these rules needs the executor to run the new value first, in the same change: the Council's debate stages, say
#: (IMPROVEMENT_PLAN 3.5; rd-23).
#:
#: - Read per run, from the version the run pinned (pinned_policy): ``profiles``, each profile's quorum and the stage after
#:   its proposals (next_stage, unsent_proposals_cut); ``maximum_corrections`` (correction_required), at most
#:   EXECUTABLE_MAXIMUM_CORRECTIONS; ``minimum_finish_seconds`` and ``persistence_margin_seconds``, the mandatory finishing
#:   time and the margin kept before it (mandatory_tail_seconds and every decision built on it), never below
#:   MINIMUM_FINISH_SECONDS and MINIMUM_PERSISTENCE_MARGIN_SECONDS; and ``opening_rules``, the rules that open discussion
#:   obligations (research/discussion.py OPENING_RULES). bounded-independent-review-v2 predates ``minimum_finish_seconds``
#:   and ``opening_rules``; their defaults are what it executed. Every profile the executor runs (EXECUTABLE_PROFILES) must
#:   be present, move to the synthesis after its proposals and need no more of them than ``independent_proposals``.
#: - Executor constants, which every version states with exactly the executor's values (EXECUTOR_LIMITS): ``stages``,
#:   ``independent_proposals``, ``maximum_logical_calls``, ``maximum_infrastructure_claims``, ``retry_not_before`` and
#:   ``correction_requires_material_target``.
#: - Retired, and kept only by bounded-independent-review-v2, whose whole-document identity needs them: the unused
#:   ``request_bound_seconds`` (docs/adr/0010) and the top-level ``minimum_proposals``, which no code reads (each profile
#:   states its own quorum). A later version that states either is refused.
_REQUIRED_KEYS = frozenset({"version", "stages", "independent_proposals", "maximum_corrections", "maximum_logical_calls",
                            "maximum_infrastructure_claims", "persistence_margin_seconds", "retry_not_before",
                            "correction_requires_material_target", "profiles"})
_DEFAULTS = {"identity": WHOLE_POLICY_IDENTITY, "minimum_finish_seconds": 190.0, "opening_rules": "objections-v1",
             "request_bound_seconds": None, "minimum_proposals": None}
_RETIRED_KEYS = frozenset({"request_bound_seconds", "minimum_proposals"})
#: The limits the executor applies as code, not per run. Every version states each with exactly this value, its JSON type
#: included (``true`` is not ``1``); the stages as a list.
EXECUTOR_LIMITS = MappingProxyType({
    # The stage graph controller.advance_run executes; any other stage is unsupported_stage.
    "stages": ("intake", "proposals", "synthesis", "audit", "publication"),
    # One proposal per provider (controller._ensure_steps; providers/base.py PROVIDERS).
    "independent_proposals": 3,
    # Two calls per logical step (budget.authorize_operation, policies.retryable_steps and plan_recovery,
    # controller._reserve_correction).
    "maximum_logical_calls": 2,
    # Three infrastructure claims per logical step (policies.retryable_steps and plan_recovery, controller._reserve_correction).
    "maximum_infrastructure_claims": 3,
    # An automatic retry waits for its saved not_before time (worker/tasks.py).
    "retry_not_before": True,
    # A correction needs a critical defect or an unresolved material objection (correction_required).
    "correction_requires_material_target": True,
})
#: The corrections the executor can fund: controller._reserve_correction schedules one only from iteration 0, moves the run
#: to iteration 1 and funds exactly one more synthesis and audit, within each final role's two calls.
EXECUTABLE_MAXIMUM_CORRECTIONS = 1
#: A version may lengthen the mandatory finishing time and the margin before it, never shorten them below
#: bounded-independent-review-v2's: 190 s holds both final calls at their minimum viable deadlines with their handovers
#: (docs/adr/0010), and 25 s the worker's persistence and cleanup after a call's deadline (worker/app.py
#: PERSISTENCE_SECONDS and CLEANUP_SECONDS).
MINIMUM_FINISH_SECONDS = 190.0
MINIMUM_PERSISTENCE_MARGIN_SECONDS = 25
#: The stages a profile may move to after the proposals (next_stage). Production executes only the synthesis after them;
#: ``critique`` is an experiment arm's (experiments/study_runner.py).
_AFTER_PROPOSALS = frozenset({"synthesis", "critique"})
_EXECUTED_AFTER_PROPOSALS = "synthesis"
PRODUCTION_PROFILE = "independent_review"
#: The profiles the durable executor runs. The others are experiment arms (experiments/study_runner.py): production has no
#: stages for them, so a run frozen with one is refused.
EXECUTABLE_PROFILES = frozenset({PRODUCTION_PROFILE})


def canonical_document(document) -> str:
    """The canonical JSON a version is stored and identified by: sorted keys and no spaces, as the descriptor always was."""
    return json.dumps(document, sort_keys=True, separators=(",", ":"))


def _number(value, *, positive=False):
    return (type(value) in {int, float} and math.isfinite(value) and (value > 0 if positive else value >= 0))


def _stated(value):
    """A document's value as EXECUTOR_LIMITS holds it: a JSON list as a tuple."""
    return tuple(value) if type(value) is list else value


@dataclass(frozen=True)
class PolicyProfile:
    """One profile of a version: the distinct successful proposals that make quorum, and the stage that follows them."""

    minimum_proposals: int
    after_proposals: str


@dataclass(frozen=True)
class PolicyVersion:
    """A released protocol version: its canonical document, exactly as released, and the values the executor reads from it.

    It is built from the document alone, so the two never disagree, and it cannot change after it is built. A document
    the executor cannot run as stated is refused (see _REQUIRED_KEYS).
    """

    document: str
    version: str = field(init=False)
    identity: str = field(init=False)
    maximum_corrections: int = field(init=False)
    persistence_margin_seconds: float = field(init=False)
    minimum_finish_seconds: float = field(init=False)
    opening_rules: str = field(init=False)
    profiles: Mapping[str, PolicyProfile] = field(init=False, compare=False)

    def __post_init__(self):
        body = json.loads(self.document)
        if not isinstance(body, dict) or canonical_document(body) != self.document:
            raise ValueError("A policy version is its canonical JSON document")
        if not _REQUIRED_KEYS <= set(body) or set(body) - _REQUIRED_KEYS - set(_DEFAULTS):
            raise ValueError("A policy version's document has missing or unknown keys")
        values = {**_DEFAULTS, **body}
        if not isinstance(values["version"], str) or not values["version"]:
            raise ValueError("A policy version needs a name")
        if values["identity"] not in {WHOLE_POLICY_IDENTITY, SELECTED_PROFILE_IDENTITY} or (
                (values["identity"] == WHOLE_POLICY_IDENTITY) != (values["version"] in _WHOLE_POLICY_VERSIONS)):
            raise ValueError("Only bounded-independent-review-v2 is identified by its whole document")
        if type(values["maximum_corrections"]) is not int or values["maximum_corrections"] < 0:
            raise ValueError("maximum_corrections must be a whole number")
        if not _number(values["persistence_margin_seconds"]) or not _number(values["minimum_finish_seconds"], positive=True):
            raise ValueError("A policy version's times must be finite, non-negative seconds")
        if not isinstance(values["opening_rules"], str) or not values["opening_rules"]:
            raise ValueError("A policy version names its opening rules")
        profiles = values["profiles"]
        if not isinstance(profiles, dict) or not profiles or any(
                not isinstance(item, dict) or set(item) != {"minimum_proposals", "after_proposals"}
                or type(item["minimum_proposals"]) is not int or item["minimum_proposals"] < 1
                or item["after_proposals"] not in _AFTER_PROPOSALS for item in profiles.values()):
            raise ValueError("A policy version's profiles are invalid")
        # What the executor can run (see _REQUIRED_KEYS): each rule refuses on its own, naming itself.
        for key, executed in EXECUTOR_LIMITS.items():
            if type(_stated(values[key])) is not type(executed) or _stated(values[key]) != executed:
                raise ValueError(f"The executor applies {key} as code: a policy version states exactly {executed!r}")
        if values["maximum_corrections"] > EXECUTABLE_MAXIMUM_CORRECTIONS:
            raise ValueError(f"The executor funds at most one correction: maximum_corrections is 0 or {EXECUTABLE_MAXIMUM_CORRECTIONS}")
        if values["minimum_finish_seconds"] < MINIMUM_FINISH_SECONDS:
            raise ValueError(f"A policy version may lengthen the mandatory finishing time, never shorten it below {MINIMUM_FINISH_SECONDS:g} seconds")
        if values["persistence_margin_seconds"] < MINIMUM_PERSISTENCE_MARGIN_SECONDS:
            raise ValueError(f"A policy version may lengthen the persistence margin, never shorten it below {MINIMUM_PERSISTENCE_MARGIN_SECONDS} seconds")
        if values["version"] not in _WHOLE_POLICY_VERSIONS and _RETIRED_KEYS & set(body):
            raise ValueError("request_bound_seconds and the top-level minimum_proposals are retired: only bounded-independent-review-v2 keeps them")
        for name in sorted(EXECUTABLE_PROFILES):
            if name not in profiles:
                raise ValueError(f"A policy version defines the {name} profile, which the executor runs")
            if profiles[name]["after_proposals"] != _EXECUTED_AFTER_PROPOSALS:
                raise ValueError(f"The executor follows the {name} proposals with the {_EXECUTED_AFTER_PROPOSALS}, never a {profiles[name]['after_proposals']} stage")
            if profiles[name]["minimum_proposals"] > values["independent_proposals"]:
                raise ValueError(f"The {name} quorum cannot exceed the {values['independent_proposals']} proposals the executor sends")
        for name in ("version", "identity", "maximum_corrections", "persistence_margin_seconds", "minimum_finish_seconds", "opening_rules"):
            object.__setattr__(self, name, values[name])
        object.__setattr__(self, "profiles", MappingProxyType({name: PolicyProfile(**item) for name, item in profiles.items()}))

    def descriptor(self, profile=PRODUCTION_PROFILE):
        """What a run of ``profile`` under this version freezes: the version, the profile and the sha256 of the version's
        document for that profile. A released version's descriptors never change."""
        if profile not in self.profiles:
            raise ValueError("Unsupported discussion policy profile")
        body = json.loads(self.document)
        if self.identity == SELECTED_PROFILE_IDENTITY:
            body["profiles"] = {profile: body["profiles"][profile]}
        return {"version": self.version, "profile": profile,
                "sha256": sha256(canonical_document({"policy": body, "profile": profile}).encode()).hexdigest()}


def registry_with(registry, *versions):
    """``registry`` with ``versions`` added, as a new immutable mapping. A released version is never replaced or removed:
    a change to the protocol is a new version."""
    entries = dict(registry)
    for version in versions:
        if version.version in entries:
            raise ValueError(f"Policy version {version.version} is already released; release a change as a new version")
        entries[version.version] = version
    return MappingProxyType(entries)


#: Every released version, by name. Never edit or remove one: in-flight runs verify against it and execute it.
POLICY_VERSIONS = registry_with({}, PolicyVersion(canonical_document({
    # The single protocol.POLICY dict, exactly as it stood until the registry (fix #18). Its minimum finishing time
    # (190 s) and its opening rules (objections-v1) were code then, and are the document defaults.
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
})))
#: The version preflight pins for a new run.
CURRENT_POLICY_VERSION = "bounded-independent-review-v2"
#: The version of a run accepted before preflight froze a descriptor: the one the code executed then.
LEGACY_POLICY_VERSION = "bounded-independent-review-v2"


def current_policy():
    """The version a run started now pins."""
    return POLICY_VERSIONS[CURRENT_POLICY_VERSION]


def policy_descriptor(profile=PRODUCTION_PROFILE, *, version=None):
    """The descriptor preflight freezes into a run: ``profile`` of the current version, or of the released ``version``."""
    selected = POLICY_VERSIONS.get(CURRENT_POLICY_VERSION if version is None else version)
    if selected is None:
        raise ValueError("Unknown discussion policy version")
    return selected.descriptor(profile)


def verify_policy(configuration):
    """Whether a run may still execute the protocol it pinned: its frozen descriptor names a released version and a profile
    production runs, with exactly that version's descriptor.

    A run accepted before descriptors were frozen keeps its finite graph and counters (LEGACY_POLICY_VERSION); safety
    repairs add no calls and renew no allowance. Only an unknown version, a profile production cannot run, or a digest
    that differs (a tampered identity) fails closed. A newer version, or an edit to another profile, never does.
    """
    frozen = configuration.get("discussion_policy")
    if frozen is None:
        return True
    if not isinstance(frozen, dict) or not isinstance(frozen.get("version"), str) or not isinstance(frozen.get("profile"), str):
        return False
    selected = POLICY_VERSIONS.get(frozen["version"])
    return (selected is not None and frozen["profile"] in EXECUTABLE_PROFILES and frozen["profile"] in selected.profiles
            and frozen == selected.descriptor(frozen["profile"]))


def pinned_policy(configuration):
    """The version a run executes: the released version its frozen descriptor names, or LEGACY_POLICY_VERSION for a run
    accepted before descriptors were frozen.

    Every new authorization first checks the descriptor itself (verify_policy). A run whose descriptor names no released
    version (one started by a newer release, after a rollback) is refused before any new work; only its finalization
    reads its saved work, against the current version, and a saved ledger those rules do not reproduce fails closed.
    """
    frozen = configuration.get("discussion_policy") if isinstance(configuration, Mapping) else None
    if frozen is None:
        return POLICY_VERSIONS[LEGACY_POLICY_VERSION]
    name = frozen.get("version") if isinstance(frozen, Mapping) else None
    return POLICY_VERSIONS[name] if isinstance(name, str) and name in POLICY_VERSIONS else current_policy()


def next_stage(current, successful_providers=(), *, profile=PRODUCTION_PROFILE, policy=None,
               confirmation_required=False, material_findings=False, correction_admitted=False):
    """Transition after a settled barrier; executor separately proves admission.

    Distinct successful identities, rather than response count, satisfy quorum.
    Experiments explicitly select their ablation profile; production uses only
    independent_review. All profiles terminate after the separately bounded
    correction decision. ``policy`` is the version the run pinned (pinned_policy);
    without one, the current version.
    """
    policy = policy or current_policy()
    if profile not in policy.profiles:
        raise ValueError("Unsupported discussion policy profile")
    successful = len(set(successful_providers))
    if current == "intake":
        return "publication" if not successful else "awaiting_input" if confirmation_required else "proposals"
    if current in {"proposal", "proposals"}:
        selected = policy.profiles[profile]
        return selected.after_proposals if successful >= selected.minimum_proposals else "publication"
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


def mandatory_tail_seconds(stage, reserved_seconds=190, *, policy=None):
    # The configured tail may be larger, never smaller than the pinned version's minimum finishing time (190 s in
    # bounded-independent-review-v2: two bounded calls plus five seconds of per-stage persistence). Retry/fallback is
    # contingent unless separately admitted against the original remaining allowance.
    tail = max(float((policy or current_policy()).minimum_finish_seconds), float(reserved_seconds))
    return 0.0 if stage == "audit" else tail / 2 if stage == "synthesis" else tail


#: The minimum viable deadline (worker-dispatch-5; IMPROVEMENT_PLAN 4.5 and 7.4 fix #14; docs/adr/0010). A model call is
#: authorized only when the deadline it would get is at least its stage's median latency times VIABLE_DEADLINE_FACTOR;
#: otherwise it is skipped or failed without sending, so it reserves no money and uses none of its step's calls. The
#: medians are priors from the plan's own latency model (IMPROVEMENT_PLAN 4.8: 70 to 165 output tokens a second and about
#: 3 s to the first token, for answers of about 2,000 tokens at intake and evidence review and 4,500 to 6,000 at the other
#: stages, reasoning included). The Phase 0b calibration replaces them with measured medians (A0b.5; the register's live
#: check LC-4). Each minimum is below its stage's timeout, and those of the synthesis and the audit fit within half of the
#: smallest mandatory tail, so a meeting whose earlier calls used their whole deadlines still sends both final calls.
STAGE_LATENCY_P50_SECONDS = {"intake": 25.0, "proposal": 50.0, "critique": 50.0, "evidence_review": 25.0, "revision": 50.0,
                             "synthesis": 50.0, "audit": 50.0}
VIABLE_DEADLINE_FACTOR = 1.2


def minimum_viable_seconds(stage):
    """The least deadline worth sending a call of ``stage`` with: its median latency times VIABLE_DEADLINE_FACTOR. A stage
    without a median of its own takes the largest one."""
    return STAGE_LATENCY_P50_SECONDS.get(stage, max(STAGE_LATENCY_P50_SECONDS.values())) * VIABLE_DEADLINE_FACTOR


def deadline_budget_seconds(stage, remaining_seconds, reserved_finish_seconds=190, *, policy=None):
    """The active time a call of ``stage`` may take now: what remains less the mandatory tail after the stage and the
    persistence margin, both of the version ``policy`` the run pinned. A call's deadline is the least of this, its stage's
    timeout and its task's own time (worker/tasks.py build_request); it is sent only when this is at least
    minimum_viable_seconds(stage)."""
    policy = policy or current_policy()
    return remaining_seconds - mandatory_tail_seconds(stage, reserved_finish_seconds, policy=policy) - policy.persistence_margin_seconds


def recovery_fits(*, stage, remaining_seconds, wait_seconds, reserved_finish_seconds=190, capacity_delay_seconds=0, policy=None):
    """Whether a call of ``stage`` sent after ``wait_seconds`` and the capacity delay still gets its stage's minimum viable
    deadline before the mandatory tail: the worker's own rule, so an automatic retry is scheduled, and a manual Retry
    offered (policies.retryable_steps), only when the worker would send it (worker-dispatch-5; docs/adr/0010). It replaces
    the former fixed 90 s request budget. An infinite capacity delay never fits."""
    delayed = remaining_seconds - max(0.0, wait_seconds) - max(0.0, capacity_delay_seconds)
    return deadline_budget_seconds(stage, delayed, reserved_finish_seconds, policy=policy) >= minimum_viable_seconds(stage)


def optional_cutoff_reached(*, remaining_seconds, reserved_finish_seconds=190, capacity_delay_seconds=0, policy=None):
    # An infinite, undefined or negative capacity estimate (capacity that cannot be inspected) is no evidence that the
    # mandatory tail lacks time, and skipping optional work frees no capacity, so it never skips optional work: it counts
    # as no delay (budget-admission-2; docs/adr/0005). Retries and corrections still refuse on it (recovery_fits).
    policy = policy or current_policy()
    delay = capacity_delay_seconds if math.isfinite(capacity_delay_seconds) and capacity_delay_seconds > 0 else 0.0
    return (remaining_seconds <= mandatory_tail_seconds("proposal", reserved_finish_seconds, policy=policy) + delay
            + policy.persistence_margin_seconds)


#: The statuses of a proposal whose call was not sent: the finish cutoff may skip these, and only these. A step that is
#: ``authorized`` may already have been sent and paid for, so it is never skipped (orchestration-control-2; docs/adr/0009).
UNSENT_STATUSES = frozenset({"pending", "claimed"})


def unsent_proposals_cut(*, remaining_seconds, reserved_finish_seconds=190, capacity_delay_seconds=0, sent_providers=(),
                         profile=PRODUCTION_PROFILE, policy=None):
    """Whether the proposal stage's finish cutoff skips its unsent proposals now (orchestration-control-2; docs/adr/0009).

    The cutoff never skips a sent proposal: its deadline already ends before the mandatory tail (worker/tasks.py
    build_request), so the stage's barrier waits for its result. ``sent_providers`` are the distinct providers whose
    proposal succeeded or is in flight. Once the remaining time leaves no room before the tail for another proposal call
    (the threshold without any capacity delay, where the worker would refuse to send it with finish_time_reserve), the
    unsent proposals are skipped. Before that, a capacity delay skips them only while the sent ones can still reach the
    quorum: a cut below quorum ends the meeting without the finish that the cutoff exists to protect. An unsent proposal
    claimed with less room than its minimum viable deadline is skipped by the worker itself (deadline_infeasible), never
    sent (worker-dispatch-5; docs/adr/0010). The tail, the margin and the quorum are those of the version ``policy`` the
    run pinned.
    """
    policy = policy or current_policy()
    if not optional_cutoff_reached(remaining_seconds=remaining_seconds, reserved_finish_seconds=reserved_finish_seconds,
                                   capacity_delay_seconds=capacity_delay_seconds, policy=policy):
        return False
    if optional_cutoff_reached(remaining_seconds=remaining_seconds, reserved_finish_seconds=reserved_finish_seconds, policy=policy):
        return True
    return len(set(sent_providers)) >= policy.profiles[profile].minimum_proposals


def minimum_active_seconds(reserved_finish_seconds=190, *, policy=None):
    """The least active time a meeting can be configured with (orchestration-control-2; docs/adr/0009).

    It holds the stages before the mandatory finish at their full request timeouts (providers/base.py STAGE_REQUESTS:
    intake, then the proposals, which run side by side), then the mandatory tail with the persistence margin that every
    pre-finish deadline keeps (worker/tasks.py build_request), of the version a new run pins unless ``policy`` says
    otherwise. With less, a slow intake leaves the proposals less than their own timeout, or none at all.
    """
    from round_robin.providers.base import STAGE_REQUESTS
    policy = policy or current_policy()
    return (STAGE_REQUESTS["intake"].timeout_seconds + STAGE_REQUESTS["proposal"].timeout_seconds
            + mandatory_tail_seconds("proposal", reserved_finish_seconds, policy=policy) + policy.persistence_margin_seconds)


def correction_required(*, audit_passed, critical_defects=(), iteration=0, open_objections=(), policy=None):
    """Whether the audit's findings call for the run's bounded correction: never beyond the pinned version's
    maximum_corrections, and only for a material target (a critical defect or an unresolved material objection)."""
    if iteration >= (policy or current_policy()).maximum_corrections:
        return False
    unresolved = any(item.get("severity") in {"material", "critical"}
                     and item.get("status", "open") in {"open", "answered_pending_review"}
                     for item in open_objections)
    # A negative boolean alone does not supply an actionable correction target.
    target = bool(critical_defects) or unresolved
    return target and (audit_passed is not True or bool(critical_defects) or unresolved)
