"""The policy registry: every run executes the protocol version it pinned (orchestration-control-8; docs/adr/0013).

The registered check (backend/tests/register/test_register_runtime.py
test_deploy_compatibility_every_meeting_finishes_the_protocol_version_it_pinned) drives meetings that are queued, mid-call
and awaiting the owner's answers across a release. These tests hold the registry's rules: bounded-independent-review-v2
stays verifiable byte for byte, a released version never changes (every released document is pinned by its sha256), a
version states only what the executor can run, a release never changes an existing descriptor, an unknown or tampered
identity fails closed, and every decision, and the opening rules, read the version a run pinned.
backend/tests/test_protocol_pinned_limits.py holds that every production caller passes the run's pinned version.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import hashlib
import json
from types import MappingProxyType, SimpleNamespace
from uuid import uuid4

from hypothesis import HealthCheck, given, settings, strategies as st
import pytest
from sqlalchemy import select

from backend.tests.protocol_releases import (RELEASED_OPENING_RULES, RELEASED_VERSION, changed_production_release, deploy_protocol_release,
                                             release_version, successor_document)
from backend.tests.register.register_support import PatchedSimulated, api_client, drain, factory, meeting_brief, seed  # noqa: F401 - factory is a fixture
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Run, Step
from round_robin.orchestration import protocol
from round_robin.orchestration.admission import check_eligible, lock_work_run
from round_robin.orchestration.budget import BudgetDenied
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import ProviderFailure
from round_robin.research import discussion
from round_robin.research.claims import ClaimRejected

V2 = "bounded-independent-review-v2"
#: bounded-independent-review-v2's document, exactly as protocol.POLICY held it until the registry (fix #18).
V2_DOCUMENT = {
    "version": V2,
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
#: The descriptors runs froze before the registry: the audit kit recorded e9b3252887ee6d3a for independent_review
#: (probe_policy_hash_deploy.out) and all three (probe_f8_policy_deploy_api.out). They must verify forever.
V2_DIGESTS = {"independent_review": "e9b3252887ee6d3a6f524565425ba6f06d90bdbaefc58158a98bc330e26415b4",
              "single_provider": "d331b025b71a56bfa61a54e1098a7fda7d0ea2da3f454279e1f75dff56b25db9",
              "bounded_debate": "9db36c6e59d5925f988669e3658a9cbf69fecdfd66e335f4b5a43c4afc5c7cd8"}
#: The limits every version keeps because the executor applies them as fixed code constants, not per run (budget.py
#: authorize_operation, controller.py, policies.py). A version that changes one needs the executor to read it first.
EXECUTOR_CONSTANTS = {"independent_proposals": 3, "maximum_logical_calls": 2, "maximum_infrastructure_claims": 3,
                      "retry_not_before": True, "correction_requires_material_target": True}
#: The sha256 of every released version's canonical document. A release adds its version's line here on purpose; a
#: released version is never edited, so no line ever changes (docs/adr/0013).
RELEASED_DOCUMENT_SHA256 = {V2: "e30a1a91f1d015a9a59086a7bea46b04ecac192d8e477f3e2ca1d1d1c02d14b1"}


def _set(monkeypatch):
    return monkeypatch.setattr


# --- bounded-independent-review-v2 is verifiable byte for byte ---------------------------------------------------------

def test_bounded_independent_review_v2_keeps_its_document_and_every_descriptor_byte_for_byte():
    version = protocol.POLICY_VERSIONS[V2]
    assert json.loads(version.document) == V2_DOCUMENT
    assert version.identity == protocol.WHOLE_POLICY_IDENTITY
    for profile, digest in V2_DIGESTS.items():
        legacy = hashlib.sha256(json.dumps({"policy": V2_DOCUMENT, "profile": profile}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        assert legacy == digest
        assert protocol.policy_descriptor(profile, version=V2) == {"version": V2, "profile": profile, "sha256": digest}
    assert protocol.LEGACY_POLICY_VERSION == V2
    with pytest.raises(ValueError, match="Unknown discussion policy version"):
        protocol.policy_descriptor(version="bounded-independent-review-v9")
    # What v2 executed while its tail and opening rules were code: the document defaults.
    assert (version.maximum_corrections, version.persistence_margin_seconds, version.minimum_finish_seconds, version.opening_rules) == (1, 25, 190.0, "objections-v1")


def test_a_run_frozen_before_the_registry_still_verifies_and_executes_v2(factory):
    frozen = {"version": V2, "profile": "independent_review", "sha256": V2_DIGESTS["independent_review"]}
    run_id = seed(factory, suffix="frozen_v2", config={**run_configuration(Settings(), "simulated"), "discussion_policy": frozen})
    drain(factory)
    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stop_reason) == ("completed", "protocol_complete")
        assert protocol.pinned_policy(run.configuration) is protocol.POLICY_VERSIONS[V2]


# --- a released version never changes -----------------------------------------------------------------------------------

def test_released_versions_are_immutable_and_never_replaced():
    version = protocol.current_policy()
    with pytest.raises(TypeError):
        protocol.POLICY_VERSIONS[V2] = version  # type: ignore[index]
    with pytest.raises(FrozenInstanceError):
        version.maximum_corrections = 5  # type: ignore[misc]
    with pytest.raises(TypeError):
        version.profiles["bounded_debate"] = protocol.PolicyProfile(3, "critique")  # type: ignore[index]
    edited = protocol.PolicyVersion(protocol.canonical_document({**V2_DOCUMENT, "persistence_margin_seconds": 30}))
    with pytest.raises(ValueError, match="already released"):
        protocol.registry_with(protocol.POLICY_VERSIONS, edited)
    added = protocol.PolicyVersion(protocol.canonical_document(successor_document(V2_DOCUMENT, "bounded-independent-review-v3-test")))
    grown = protocol.registry_with(protocol.POLICY_VERSIONS, added)
    assert set(grown) == set(protocol.POLICY_VERSIONS) | {added.version} and added.version not in protocol.POLICY_VERSIONS
    assert grown[V2] is protocol.POLICY_VERSIONS[V2]


def test_every_released_version_is_complete_and_executable():
    assert protocol.CURRENT_POLICY_VERSION in protocol.POLICY_VERSIONS and protocol.LEGACY_POLICY_VERSION in protocol.POLICY_VERSIONS
    for name, version in protocol.POLICY_VERSIONS.items():
        document = json.loads(version.document)
        assert version.version == name and protocol.canonical_document(document) == version.document
        assert version.opening_rules in discussion.OPENING_RULES, name
        assert protocol.EXECUTABLE_PROFILES <= set(version.profiles), name
        assert {key: document[key] for key in EXECUTOR_CONSTANTS} == EXECUTOR_CONSTANTS, name
        assert all(type(document[key]) is type(value) for key, value in EXECUTOR_CONSTANTS.items()), name
        assert document["stages"] == V2_DOCUMENT["stages"], f"{name}: the executor runs only v2's stages; a new graph needs executor code first"
        assert (version.identity == protocol.WHOLE_POLICY_IDENTITY) == (name == V2), name
        # What the executor can run, as literals rather than the product's own constants (controller._reserve_correction
        # funds one correction; the production profile goes to the synthesis and needs at most the three proposals sent;
        # the finishing time and margin never fall below v2's), and nothing retired outside v2.
        production = document["profiles"]["independent_review"]
        assert production["after_proposals"] == "synthesis" and 1 <= production["minimum_proposals"] <= 3, name
        assert type(document["maximum_corrections"]) is int and document["maximum_corrections"] in (0, 1), name
        assert document.get("minimum_finish_seconds", 190.0) >= 190 and document["persistence_margin_seconds"] >= 25, name
        assert name == V2 or not {"request_bound_seconds", "minimum_proposals"} & set(document), name


def _document_digests(registry):
    return {name: hashlib.sha256(version.document.encode()).hexdigest() for name, version in registry.items()}


def test_every_released_version_document_is_pinned_by_the_manifest():
    assert _document_digests(protocol.POLICY_VERSIONS) == RELEASED_DOCUMENT_SHA256
    # The manifest refuses a released version edited in place, even into a valid document, and a release without its line.
    edited = protocol.PolicyVersion(protocol.canonical_document({**V2_DOCUMENT, "persistence_margin_seconds": 30}))
    assert _document_digests(MappingProxyType({**protocol.POLICY_VERSIONS, V2: edited})) != RELEASED_DOCUMENT_SHA256
    added = protocol.PolicyVersion(protocol.canonical_document(successor_document(V2_DOCUMENT, "bounded-independent-review-v3-test")))
    assert _document_digests(protocol.registry_with(protocol.POLICY_VERSIONS, added)) != RELEASED_DOCUMENT_SHA256


# --- a version states only what the executor can run (docs/adr/0013) -----------------------------------------------------

@pytest.mark.parametrize("change, message", [
    # controller._reserve_correction funds one correction, from iteration 0 only.
    ({"maximum_corrections": 2}, "at most one correction"),
    # controller.advance_run has no critique stage, and only three proposals are ever sent.
    ({"profiles": {**V2_DOCUMENT["profiles"], "independent_review": {"minimum_proposals": 2, "after_proposals": "critique"}}}, "never a critique stage"),
    ({"profiles": {**V2_DOCUMENT["profiles"], "independent_review": {"minimum_proposals": 4, "after_proposals": "synthesis"}}}, "quorum cannot exceed the 3 proposals"),
    ({"profiles": {name: value for name, value in V2_DOCUMENT["profiles"].items() if name != "independent_review"}}, "defines the independent_review profile"),
    # The executor constants, stated exactly, their type included.
    ({"maximum_logical_calls": 3}, "applies maximum_logical_calls as code"),
    ({"maximum_infrastructure_claims": 4}, "applies maximum_infrastructure_claims as code"),
    ({"independent_proposals": 4}, "applies independent_proposals as code"),
    ({"independent_proposals": 3.0}, "applies independent_proposals as code"),
    ({"retry_not_before": False}, "applies retry_not_before as code"),
    ({"retry_not_before": 1}, "applies retry_not_before as code"),
    ({"correction_requires_material_target": False}, "applies correction_requires_material_target as code"),
    ({"stages": ["intake", "proposals", "critique", "synthesis", "audit", "publication"]}, "applies stages as code"),
    # A version may lengthen the finishing time and the margin, never shorten them.
    ({"persistence_margin_seconds": 24}, "persistence margin, never shorten it below 25 seconds"),
    ({"minimum_finish_seconds": 189.5}, "finishing time, never shorten it below 190 seconds"),
    # Retired: only v2 keeps them.
    ({"request_bound_seconds": 90}, "retired"),
    ({"minimum_proposals": 2}, "retired"),
])
def test_a_version_the_executor_cannot_run_is_refused(change, message):
    document = successor_document(V2_DOCUMENT, "bounded-independent-review-v3-test")
    accepted = protocol.PolicyVersion(protocol.canonical_document(document))
    assert (accepted.maximum_corrections, accepted.minimum_finish_seconds, accepted.persistence_margin_seconds) == (1, 190.0, 25)
    with pytest.raises(ValueError, match=message):
        protocol.PolicyVersion(protocol.canonical_document({**document, **change}))
    # The executor's own bounds are accepted: no correction, a longer finishing time and margin, a quorum of all three.
    longest = {**document, "maximum_corrections": 0, "minimum_finish_seconds": 560.0, "persistence_margin_seconds": 60,
               "profiles": {**document["profiles"], "independent_review": {"minimum_proposals": 3, "after_proposals": "synthesis"}}}
    assert protocol.PolicyVersion(protocol.canonical_document(longest)).maximum_corrections == 0


def test_a_release_with_two_corrections_is_refused(monkeypatch):
    """The review's reproduction: a release stating two corrections, which the executor would cut to one (it ran audits at
    iterations 0 and 1 only and ended independent_audit_incomplete_or_negative). Now nothing is released."""
    registry = protocol.POLICY_VERSIONS
    with pytest.raises(ValueError, match="one correction"):
        changed_production_release(_set(monkeypatch), version="two", maximum_corrections=2, persistence_margin_seconds=25,
                                   minimum_finish_seconds=190.0, minimum_proposals=2)
    assert protocol.CURRENT_POLICY_VERSION == V2 and protocol.POLICY_VERSIONS is registry


@pytest.mark.parametrize("change, message", [
    ({"version": "bounded-independent-review-v3-test"}, "whole document"),
    ({"identity": "whole-policy", "version": "bounded-independent-review-v3-test"}, "whole document"),
    ({"identity": "selected-profile-v1"}, "whole document"),
    ({"identity": "unknown-identity"}, "whole document"),
    ({"unknown_limit": 1}, "missing or unknown keys"),
    ({"profiles": {}}, "profiles are invalid"),
    ({"profiles": {"independent_review": {"minimum_proposals": 0, "after_proposals": "synthesis"}}}, "profiles are invalid"),
    ({"profiles": {"independent_review": {"minimum_proposals": 2, "after_proposals": "debate"}}}, "profiles are invalid"),
    ({"profiles": {"independent_review": {"minimum_proposals": 2, "after_proposals": "synthesis", "extra": 1}}}, "profiles are invalid"),
    ({"maximum_corrections": -1}, "whole number"),
    ({"maximum_corrections": True}, "whole number"),
    ({"persistence_margin_seconds": -1}, "seconds"),
    ({"minimum_finish_seconds": 0}, "seconds"),
    ({"opening_rules": ""}, "opening rules"),
    ({"version": ""}, "name"),
])
def test_a_version_document_is_refused_unless_complete_valid_and_identified_correctly(change, message):
    document = {**V2_DOCUMENT, **change}
    with pytest.raises(ValueError, match=message):
        protocol.PolicyVersion(protocol.canonical_document(document))
    missing = {key: value for key, value in V2_DOCUMENT.items() if key != "maximum_corrections"}
    with pytest.raises(ValueError, match="missing or unknown keys"):
        protocol.PolicyVersion(protocol.canonical_document(missing))
    with pytest.raises(ValueError, match="canonical JSON"):
        protocol.PolicyVersion(json.dumps(V2_DOCUMENT, indent=1))


# --- releasing a version never changes an existing descriptor ----------------------------------------------------------

PROFILE = st.fixed_dictionaries({"minimum_proposals": st.integers(1, 4), "after_proposals": st.sampled_from(sorted(protocol._AFTER_PROPOSALS))})
#: The production profile as the executor can run it: to the synthesis, with a quorum of at most the three proposals.
EXECUTABLE = st.fixed_dictionaries({"minimum_proposals": st.integers(1, 3), "after_proposals": st.just("synthesis")})
#: Any release the executor can run (test_a_version_the_executor_cannot_run_is_refused holds the bounds).
EDIT = st.fixed_dictionaries({
    "profiles": st.fixed_dictionaries({"independent_review": EXECUTABLE, "single_provider": PROFILE, "bounded_debate": PROFILE}),
    "maximum_corrections": st.integers(0, 1),
    "persistence_margin_seconds": st.integers(25, 60),
    "minimum_finish_seconds": st.integers(190, 300),
})


@settings(max_examples=60, deadline=None)
@given(edits=st.lists(EDIT, min_size=1, max_size=4))
def test_releasing_versions_never_changes_an_existing_descriptor_and_every_pinned_run_still_verifies(edits):
    registry, current = protocol.POLICY_VERSIONS, protocol.CURRENT_POLICY_VERSION
    seen = {(name, profile): version.descriptor(profile) for name, version in registry.items() for profile in version.profiles}
    try:
        for index, edit in enumerate(edits):
            released = protocol.PolicyVersion(protocol.canonical_document(successor_document(V2_DOCUMENT, f"release-{index}", **edit)))
            protocol.POLICY_VERSIONS = protocol.registry_with(protocol.POLICY_VERSIONS, released)
            protocol.CURRENT_POLICY_VERSION = released.version
            for (name, profile), descriptor in seen.items():
                assert protocol.POLICY_VERSIONS[name].descriptor(profile) == descriptor
                if profile in protocol.EXECUTABLE_PROFILES:
                    assert protocol.verify_policy({"discussion_policy": dict(descriptor)})
                    assert protocol.pinned_policy({"discussion_policy": dict(descriptor)}) is protocol.POLICY_VERSIONS[name]
            seen.update({(released.version, profile): released.descriptor(profile) for profile in released.profiles})
            assert protocol.policy_descriptor() == released.descriptor("independent_review")
            assert protocol.pinned_policy({}) is protocol.POLICY_VERSIONS[V2]
        assert len({descriptor["sha256"] for descriptor in seen.values()}) == len(seen)
    finally:
        protocol.POLICY_VERSIONS, protocol.CURRENT_POLICY_VERSION = registry, current


@settings(max_examples=60, deadline=None)
@given(edit=EDIT, edited=st.sampled_from(["independent_review", "single_provider", "bounded_debate"]), data=st.data())
def test_an_edit_to_one_profile_never_changes_another_profiles_descriptor(edit, edited, data):
    profile = data.draw(EXECUTABLE if edited in protocol.EXECUTABLE_PROFILES else PROFILE, label="profile")
    before = protocol.PolicyVersion(protocol.canonical_document(successor_document(V2_DOCUMENT, "release-profiles", **edit)))
    profiles = {**edit["profiles"], edited: profile}
    after = protocol.PolicyVersion(protocol.canonical_document(successor_document(V2_DOCUMENT, "release-profiles", **{**edit, "profiles": profiles})))
    for name in before.profiles:
        if name != edited:
            assert after.descriptor(name) == before.descriptor(name)
    assert (after.descriptor(edited) == before.descriptor(edited)) == (profile == edit["profiles"][edited])


DESCRIPTOR_KEY = st.sampled_from(["version", "profile", "sha256"])
JUNK = st.one_of(st.none(), st.booleans(), st.integers(), st.text(max_size=70), st.lists(st.integers(), max_size=2), st.dictionaries(st.text(max_size=3), st.integers(), max_size=2))


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(key=DESCRIPTOR_KEY, value=JUNK, extra=st.booleans(), drop=st.booleans())
def test_an_unknown_or_tampered_identity_fails_closed(key, value, extra, drop):
    descriptor = protocol.policy_descriptor()
    changed = dict(descriptor)
    if drop:
        del changed[key]
    else:
        changed[key] = value
    if extra:
        changed["note"] = "anything"
    if changed == descriptor:
        return
    assert not protocol.verify_policy({"discussion_policy": changed})
    for experiment in ("single_provider", "bounded_debate"):
        assert not protocol.verify_policy({"discussion_policy": protocol.policy_descriptor(experiment)})
    for invalid in ([], "", 0, False, "unknown", {}):
        assert not protocol.verify_policy({"discussion_policy": invalid})


def test_the_pinned_version_follows_the_frozen_descriptor(monkeypatch):
    released = deploy_protocol_release(_set(monkeypatch))
    assert protocol.pinned_policy({}) is protocol.POLICY_VERSIONS[V2]
    assert protocol.pinned_policy({"discussion_policy": None}) is protocol.POLICY_VERSIONS[V2]
    assert protocol.pinned_policy(None) is protocol.POLICY_VERSIONS[V2]
    v2 = protocol.policy_descriptor(version=V2)
    assert protocol.pinned_policy({"discussion_policy": v2}) is protocol.POLICY_VERSIONS[V2]
    # A tampered digest still names its version: only its finalization reads it, after verify_policy refused new work.
    assert protocol.pinned_policy({"discussion_policy": {**v2, "sha256": "0" * 64}}) is protocol.POLICY_VERSIONS[V2]
    assert protocol.pinned_policy({"discussion_policy": protocol.policy_descriptor()}) is released
    for unknown in ({**v2, "version": "bounded-independent-review-v9"}, {"version": ["list"]}, "text", 3):
        assert protocol.pinned_policy({"discussion_policy": unknown}) is released


# --- every decision reads the version a run pinned ---------------------------------------------------------------------

def test_every_decision_reads_the_limits_of_the_version_it_is_given(monkeypatch):
    v2 = protocol.POLICY_VERSIONS[V2]
    v3 = changed_production_release(_set(monkeypatch))
    assert protocol.current_policy() is v3
    # Quorum: two distinct successful proposals are enough under v2, not under v3's three.
    assert protocol.next_stage("proposals", ["openai", "google"], policy=v2) == "synthesis"
    assert protocol.next_stage("proposals", ["openai", "google"], policy=v3) == "publication"
    assert protocol.next_stage("proposals", ["openai", "google"]) == "publication"  # the current version without a pin
    # Corrections: v2 allows one, v3 none.
    material = {"audit_passed": False, "critical_defects": ["A material gap."], "iteration": 0}
    assert protocol.correction_required(**material, policy=v2) and not protocol.correction_required(**material, policy=v3)
    # The tail and margin.
    assert protocol.mandatory_tail_seconds("proposal", 190, policy=v2) == 190.0 and protocol.mandatory_tail_seconds("proposal", 190, policy=v3) == 230.0
    assert protocol.mandatory_tail_seconds("synthesis", 190, policy=v3) == 115.0 and protocol.mandatory_tail_seconds("audit", 190, policy=v3) == 0.0
    assert protocol.deadline_budget_seconds("proposal", 400, policy=v2) == 400 - 190 - 25
    assert protocol.deadline_budget_seconds("proposal", 400, policy=v3) == 400 - 230 - 40
    assert protocol.optional_cutoff_reached(remaining_seconds=250, policy=v3) and not protocol.optional_cutoff_reached(remaining_seconds=250, policy=v2)
    assert protocol.recovery_fits(stage="proposal", remaining_seconds=300, wait_seconds=0, policy=v2)
    assert not protocol.recovery_fits(stage="proposal", remaining_seconds=300, wait_seconds=0, policy=v3)
    assert protocol.unsent_proposals_cut(remaining_seconds=260, capacity_delay_seconds=50, sent_providers=["openai", "google"], policy=v2)
    assert not protocol.unsent_proposals_cut(remaining_seconds=300, capacity_delay_seconds=50, sent_providers=["openai", "google"], policy=v3)
    assert protocol.minimum_active_seconds(policy=v2) == 120 + 240 + 190 + 25
    assert protocol.minimum_active_seconds(policy=v3) == 120 + 240 + 230 + 40


def _failing_google_proposal(provider, request, n):
    return ProviderFailure("refusal") if provider == "google" and request.stage == "proposal" else None


def _material_first_audit():
    """Every meeting's first audit finds a material defect, so its run may schedule its one correction."""
    failed = set()

    def script(provider, request, n):
        if request.stage != "audit" or request.run_id in failed:
            return None
        failed.add(request.run_id)
        return {"audit_passed": False, "critical_defects": ["The upfront cost misses the delivery charge."]}
    return script


def _admitted(factory, suffix):
    run_id = seed(factory, suffix=suffix)
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
    with factory() as session:
        assert session.get(Run, run_id).status == "running"
    return run_id


def _ended(factory, run_id):
    with factory() as session:
        run = session.get(Run, run_id)
        stages = sorted((step.stage, step.stage_iteration, step.provider, step.status) for step in session.scalars(select(Step).where(Step.run_id == run_id)))
        return run.status, run.stop_reason, run.configuration["discussion_policy"]["version"], stages


def test_a_meeting_admitted_before_a_release_keeps_its_quorum_while_a_new_meeting_runs_the_new_one(factory, monkeypatch):
    before = _admitted(factory, "quorum_before")
    released = changed_production_release(_set(monkeypatch))
    after = seed(factory, suffix="quorum_after")
    drain(factory, {provider: PatchedSimulated(provider, _failing_google_proposal) for provider in ("openai", "anthropic", "google")})
    # v2's quorum is two: the meeting goes on to its synthesis and audit without the refused proposal, and is limited only
    # by that missing contribution.
    status, reason, pinned, stages = _ended(factory, before)
    assert (status, reason, pinned) == ("completed_with_limitations", "protocol_complete", V2)
    assert ("proposal", 0, "google", "failed") in stages and [stage[0] for stage in stages].count("audit") == 1
    # The release's quorum is three: the same two proposals end the new meeting before its synthesis.
    status, reason, pinned, stages = _ended(factory, after)
    assert (status, reason, pinned) == ("completed_with_limitations", "insufficient_independent_proposals", released.version)
    assert ("proposal", 0, "google", "failed") in stages and not [stage for stage in stages if stage[0] in {"synthesis", "audit"}]


def test_a_meeting_admitted_before_a_release_keeps_its_correction_while_a_new_meeting_has_none(factory, monkeypatch):
    before = _admitted(factory, "correction_before")
    released = changed_production_release(_set(monkeypatch), minimum_proposals=2)
    after = seed(factory, suffix="correction_after")
    script = _material_first_audit()
    drain(factory, {provider: PatchedSimulated(provider, script) for provider in ("openai", "anthropic", "google")})
    status, reason, pinned, stages = _ended(factory, before)
    assert pinned == V2 and [stage for stage in stages if stage[0] == "audit"][-1][1] == 1, stages
    with factory() as session:
        assert session.get(Run, before).configuration["stage_iteration"] == 1
    status, reason, pinned, stages = _ended(factory, after)
    assert pinned == released.version and [stage[1] for stage in stages if stage[0] == "audit"] == [0], stages
    assert (status, reason) == ("completed_with_limitations", "independent_audit_incomplete_or_negative")


def test_deploy_compatibility(factory, monkeypatch, tmp_path):
    """The plan's deploy-compatibility test, in process: a run admitted and left awaiting_input under
    bounded-independent-review-v2 stays eligible and finishes after a release registers a new version and edits the
    bounded_debate profile, and a frozen descriptor naming an unknown version or a wrong hash is still refused."""
    awaiting = seed(factory, brief=meeting_brief().model_copy(update={"horizon_months": None}), suffix="deploy_awaiting")
    drain(factory)
    released = deploy_protocol_release(_set(monkeypatch))
    assert released.profiles["bounded_debate"].minimum_proposals == 3 and protocol.CURRENT_POLICY_VERSION == RELEASED_VERSION
    with factory.begin() as session:
        run = lock_work_run(session, awaiting)
        assert run.status == "awaiting_input"
        check_eligible(session, run)
        version = run.version
    for label, descriptor in (("unknown", {**protocol.policy_descriptor(version=V2), "version": "bounded-independent-review-v9"}),
                              ("tampered", {**protocol.policy_descriptor(version=V2), "sha256": "f" * 64})):
        refused = seed(factory, suffix=f"deploy_{label}", config={**run_configuration(Settings(), "simulated"), "discussion_policy": descriptor})
        with factory.begin() as session, pytest.raises(BudgetDenied, match="discussion_policy_incompatible"):
            check_eligible(session, lock_work_run(session, refused))
    with api_client(factory, tmp_path) as client:
        answer = client.post(f"/api/runs/{awaiting}/clarifications", json={"command_id": str(uuid4()), "expected_run_version": version,
                                                                             "brief": meeting_brief().model_dump(mode="json")})
        assert answer.status_code == 200, answer.text
        drain(factory)
        assert client.get(f"/api/runs/{awaiting}/report").status_code == 200
    status, reason, pinned, _ = _ended(factory, awaiting)
    assert (status, reason, pinned) == ("completed", "protocol_complete", V2)


# --- the opening rules follow the pinned version -----------------------------------------------------------------------

def _stand_in(configuration):
    return SimpleNamespace(id="run_rules", configuration=configuration), SimpleNamespace(id="step_rules")


def test_the_opening_rules_are_those_of_the_pinned_version(monkeypatch):
    output = {"objections": [], "critical_defects": ["A critical gap."], "dissent": ["A dissent."]}
    run_v2, step = _stand_in({"discussion_policy": protocol.policy_descriptor(version=V2)})
    before = list(discussion._openings(run_v2, step, output))
    assert before == list(discussion.OPENING_RULES["objections-v1"](run_v2, step, output))
    assert [(item["origin"], item["severity"]) for item in before] == [("critical_defect", "critical"), ("dissent", "minor")]
    released = deploy_protocol_release(_set(monkeypatch))
    assert released.opening_rules == RELEASED_OPENING_RULES and set(discussion.OPENING_RULES) == {"objections-v1", RELEASED_OPENING_RULES}
    assert list(discussion._openings(run_v2, step, output)) == before
    legacy, _ = _stand_in({})
    assert list(discussion._openings(legacy, step, output)) == before
    run_v3, _ = _stand_in({"discussion_policy": protocol.policy_descriptor()})
    after = list(discussion._openings(run_v3, step, output))
    assert [(item["origin"], item["severity"]) for item in after] == [("critical_defect", "critical"), ("dissent", "material"), ("dissent", "minor")]
    with pytest.raises(ValueError, match="already released"):
        release_version(_set(monkeypatch), successor_document(V2_DOCUMENT, RELEASED_VERSION))


def test_a_meeting_verifies_its_saved_obligations_with_its_own_rules_after_a_release_and_refuses_a_changed_rule_set(factory, monkeypatch):
    awaiting = seed(factory, brief=meeting_brief().model_copy(update={"horizon_months": None}), suffix="rules_awaiting")
    drain(factory)
    deploy_protocol_release(_set(monkeypatch))
    with factory() as session:
        run = session.get(Run, awaiting)
        assert run.status == "awaiting_input" and run.configuration.get("discussion_policy_version") == "scoped_obligations_v1"
        discussion.verify_discussion_provenance(session, run)
        # A released rule set changed in place (never allowed: a change is a new rule set) no longer reproduces the
        # saved obligations, so the meeting fails closed instead of trusting them.
        original = discussion.OPENING_RULES["objections-v1"]
        monkeypatch.setattr(discussion, "OPENING_RULES", MappingProxyType({**discussion.OPENING_RULES,
                                                                           "objections-v1": lambda run, step, output: [*original(run, step, output), {
                                                                               "id": discussion._issue_id(run.id, step.id, "dissent", "in-place"),
                                                                               "concern": "Changed in place.", "severity": "minor", "origin": "dissent"}]}))
        with pytest.raises(ClaimRejected):
            discussion.verify_discussion_provenance(session, run)
