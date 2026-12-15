"""Deploying a protocol release in a test (orchestration-control-8; docs/adr/0013).

With the policy registry (orchestration/protocol.py) a release adds a new version and makes it current: preflight pins it
for new meetings, while every released version, and so every meeting already admitted, queued or awaiting the owner's
answers, stays as it was. A change to the opening rules (research/discussion.py OPENING_RULES) is a new rule set that the
new version names.

``deploy_protocol_release(patch)`` deploys the audit's release: the experiment-only bounded_debate profile now needs three
proposals (the kit's probe_policy_hash_deploy.py and probe_f8_policy_deploy_api.py), and, unless ``openings`` is False,
the opening rules open one more obligation for every contribution (golden_support.extra_openings: the kit's
probe_policy_drift.py scenario B). ``patch(target, name, value)`` replaces an attribute for the test only (pytest's
``monkeypatch.setattr`` or the Tier 0 chaos runner's ``ChaosContext.patch``).

Before the registry existed, the audited code could release a protocol change only by editing its single ``POLICY`` dict
and its one ``_openings`` function in place, which is what the audit's probes did; on such a checkout the same call does
exactly that, so a registered check shows the defect on the parent commit. ``changed_production_release`` releases a
version whose production limits differ too, so a test can tell which version a meeting executed.
"""

from __future__ import annotations

import copy
import json
from types import MappingProxyType

RELEASED_VERSION = "bounded-independent-review-v3-release"
RELEASED_OPENING_RULES = "objections-release-n-plus-1"
#: The edited experiment-only profile of the audit's release.
RELEASED_DEBATE_PROFILE = {"minimum_proposals": 3, "after_proposals": "critique"}


def registry_available() -> bool:
    from round_robin.orchestration import protocol
    return hasattr(protocol, "POLICY_VERSIONS")


#: The keys only bounded-independent-review-v2 keeps (orchestration/protocol.py _RETIRED_KEYS): the unused request bound
#: (docs/adr/0010) and the top-level quorum, which each profile now states.
RETIRED_KEYS = ("request_bound_seconds", "minimum_proposals")


def successor_document(base_document: dict, version: str, **changes) -> dict:
    """A new version's document: ``base_document`` with ``changes``, renamed, identified by its selected profile, and
    without the keys only bounded-independent-review-v2 keeps (RETIRED_KEYS; docs/adr/0013)."""
    from round_robin.orchestration import protocol
    document = {key: value for key, value in copy.deepcopy(base_document).items() if key not in RETIRED_KEYS}
    document.update(copy.deepcopy(changes), version=version, identity=protocol.SELECTED_PROFILE_IDENTITY)
    return document


def release_version(patch, document: dict, *, opening_rules: dict | None = None):
    """Register ``document`` as a new version, with any new ``opening_rules`` ({name: rules}), and make it current. A
    document the executor cannot run is refused (ValueError) before anything changes."""
    from round_robin.orchestration import protocol
    from round_robin.research import discussion
    released = protocol.PolicyVersion(protocol.canonical_document(document))
    if opening_rules:
        known = set(opening_rules) & set(discussion.OPENING_RULES)
        assert not known, f"opening rules {sorted(known)} are already released"
        patch(discussion, "OPENING_RULES", MappingProxyType({**discussion.OPENING_RULES, **opening_rules}))
    patch(protocol, "POLICY_VERSIONS", protocol.registry_with(protocol.POLICY_VERSIONS, released))
    patch(protocol, "CURRENT_POLICY_VERSION", released.version)
    return released


def deploy_protocol_release(patch, *, version: str = RELEASED_VERSION, openings: bool = True):
    """Deploy the audit's protocol release (see the module docstring). Returns the released version, or None on the
    audited code, where the release edits the protocol in place."""
    from backend.tests.golden.reports.golden_support import extra_openings
    from round_robin.orchestration import protocol
    from round_robin.research import discussion
    if not registry_available():
        edited = copy.deepcopy(protocol.POLICY)
        edited["profiles"]["bounded_debate"] = dict(RELEASED_DEBATE_PROFILE)
        patch(protocol, "POLICY", edited)
        if openings:
            patch(discussion, "_openings", extra_openings(discussion._openings))
        return None
    current = protocol.current_policy()
    base = json.loads(current.document)
    document = successor_document(base, version, profiles={**base["profiles"], "bounded_debate": dict(RELEASED_DEBATE_PROFILE)},
                                  **({"opening_rules": RELEASED_OPENING_RULES} if openings else {}))
    rules = {RELEASED_OPENING_RULES: extra_openings(discussion.OPENING_RULES[current.opening_rules])} if openings else None
    return release_version(patch, document, opening_rules=rules)


def changed_production_release(patch, *, version: str = "bounded-independent-review-v3-limits", maximum_corrections: int = 0,
                               persistence_margin_seconds: int = 40, minimum_finish_seconds: float = 230.0,
                               minimum_proposals: int = 3):
    """Release a version whose production profile and limits differ from the current version's: no correction, a longer
    margin and finishing time, and a quorum of three proposals. Registry only. A version the executor cannot run (two
    corrections, say) is refused with ValueError and nothing is released."""
    from round_robin.orchestration import protocol
    base = json.loads(protocol.current_policy().document)
    profiles = {**base["profiles"], "independent_review": {"minimum_proposals": minimum_proposals, "after_proposals": "synthesis"}}
    document = successor_document(base, version, profiles=profiles, maximum_corrections=maximum_corrections,
                                  persistence_margin_seconds=persistence_margin_seconds, minimum_finish_seconds=minimum_finish_seconds)
    return release_version(patch, document)
