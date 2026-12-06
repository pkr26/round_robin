"""Offline regression: an old study restart must not inspect new default arms."""
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from types import MappingProxyType
import sys

from backend.tests.test_study_runner import funded_study, mock_registry
from experiments.journal import Journal
from experiments.study_runner import FundedStudyRunner
from round_robin.orchestration import protocol


def test_retained_study_restarts_when_new_default_omits_unused_experimental_profiles(funded_study, monkeypatch):
    _, (approval, manifest, configuration) = funded_study
    providers, sent = mock_registry(configuration)
    with Journal(approval.journal_directory, mode="explicit_live_study") as journal:
        first = FundedStudyRunner(journal, approval, manifest, configuration, provider_registry=providers)
        accepted = deepcopy(first.configuration)
        accepted_hash = first.configuration_hash
        assert first.ledger._state()["batches"][approval.batch_id]["metadata"]["configuration_hash"] == accepted_hash
    entry = protocol.POLICY_REGISTRY[protocol.CURRENT_POLICY_VERSION]
    body = entry.policy
    body["version"] = "review-synthetic-production-only-next"
    body["profiles"] = {"independent_review": body["profiles"]["independent_review"]}
    next_default = replace(entry, version=body["version"], canonical_policy=json.dumps(body, sort_keys=True, separators=(",", ":")))
    monkeypatch.setattr(protocol, "POLICY_REGISTRY", MappingProxyType({**protocol.POLICY_REGISTRY, next_default.version: next_default}))
    monkeypatch.setattr(protocol, "CURRENT_POLICY_VERSION", next_default.version)
    assert protocol.verify_policy({"discussion_policy": protocol.policy_descriptor()})
    for arm, frozen in accepted["study_workflow_policies"].items():
        assert protocol.resolve_policy({"discussion_policy": frozen}, profile=arm).profile == arm
    assert protocol.next_stage("proposals", ["openai", "anthropic"], profile="bounded_debate",
        configuration={"discussion_policy": accepted["study_workflow_policies"]["bounded_debate"]}) == "critique"
    print("retained journal/configuration bound; current production profile valid; all retained arms executable; sends", len(sent))
    print("native identity", sys.executable)
    for name in ("round_robin.orchestration.protocol", "round_robin.orchestration.protocol_versions", "experiments.study_runner", "backend.tests.test_study_runner"):
        source = Path(sys.modules[name].__file__).resolve()
        print("canonical import", name, str(source), hashlib.sha256(source.read_bytes()).hexdigest())
    with Journal(approval.journal_directory, mode="explicit_live_study") as journal:
        restarted = FundedStudyRunner(journal, approval, manifest, configuration, provider_registry=providers)
        assert restarted.configuration == accepted and restarted.configuration_hash == accepted_hash
    assert not sent


import pytest
from tempfile import TemporaryDirectory
from hypothesis import given, settings, strategies as st


_PROFILE_SETS = (
    ("independent_review",),
    ("independent_review", "single_provider"),
    ("independent_review", "bounded_debate"),
    ("independent_review", "single_provider", "bounded_debate"),
)


@settings(max_examples=4, deadline=None, derandomize=True, database=None)
@given(next_profiles=st.sampled_from(_PROFILE_SETS))
def test_retained_study_restart_uses_saved_arms_across_default_profile_sets(tmp_path_factory, next_profiles):
    # Every generated example builds the existing synthetic fixture in its own
    # directory; no function-scoped pytest fixture is shared across examples.
    with TemporaryDirectory(prefix="retained-profile-sets-", dir=tmp_path_factory.getbasetemp()) as directory:
        _, (approval, manifest, configuration) = funded_study.__wrapped__(Path(directory))
        with pytest.MonkeyPatch.context() as deployed:
            _assert_retained_arm_execution(approval, manifest, configuration, deployed, next_profiles)


def _assert_retained_arm_execution(approval, manifest, configuration, deployed, next_profiles):
    arms = ("single_provider", "independent_review", "bounded_debate")
    entry = protocol.POLICY_REGISTRY[protocol.CURRENT_POLICY_VERSION]
    retained_calls, future_calls = [], []
    def retained_transition(policy, current, successful_providers=(), **kwargs):
        retained_calls.append((kwargs["profile"], current))
        return entry.engine.next_stage(policy, current, successful_providers, **kwargs)
    def future_transition(policy, current, successful_providers=(), **kwargs):
        future_calls.append((kwargs["profile"], current))
        return entry.engine.next_stage(policy, current, successful_providers, **kwargs)
    body = entry.policy
    retained_version = "synthetic-property-retained-all-arms"
    body["version"] = retained_version
    retained = replace(entry, version=retained_version,
        canonical_policy=json.dumps(body, sort_keys=True, separators=(",", ":")),
        engine=replace(entry.engine, next_stage=retained_transition))
    later_body = entry.policy
    later_version = "synthetic-property-later-default"
    later_body["version"] = later_version
    later_body["profiles"] = {arm: later_body["profiles"][arm] for arm in next_profiles}
    later = replace(entry, version=later_version,
        canonical_policy=json.dumps(later_body, sort_keys=True, separators=(",", ":")),
        engine=replace(entry.engine, next_stage=future_transition))
    deployed.setattr(protocol, "POLICY_REGISTRY", MappingProxyType({**protocol.POLICY_REGISTRY,
        retained_version: retained, later_version: later}))
    deployed.setattr(protocol, "CURRENT_POLICY_VERSION", retained_version)
    providers, sent = mock_registry(configuration)
    with Journal(approval.journal_directory, mode="explicit_live_study") as journal:
        accepted_runner = FundedStudyRunner(journal, approval, manifest, configuration,
            provider_registry=providers, sleeper=lambda _: None)
        cached_trial = next(trial for trial in accepted_runner.plan if trial.primary and trial.workflow == "single_provider")
        cached = accepted_runner.execute_trial(cached_trial)
        assert cached["status"] == "completed" and cached["request_count"] == 3
        accepted = deepcopy(accepted_runner.configuration)
        accepted_hash = accepted_runner.configuration_hash
        retained_file = accepted_runner.artifacts / "provider-configuration.json"
        retained_bytes = retained_file.read_bytes()
        retained_sha256 = hashlib.sha256(retained_bytes).hexdigest()
        assert accepted_runner.ledger._state()["batches"][approval.batch_id]["metadata"]["configuration_hash"] == accepted_hash
    assert len(sent) == 3
    retained_calls.clear()
    deployed.setattr(protocol, "CURRENT_POLICY_VERSION", later_version)
    assert protocol.verify_policy({"discussion_policy": protocol.policy_descriptor()})
    for arm, frozen in accepted["study_workflow_policies"].items():
        assert protocol.resolve_policy({"discussion_policy": frozen}, profile=arm).profile == arm
    with Journal(approval.journal_directory, mode="explicit_live_study") as journal:
        restarted = FundedStudyRunner(journal, approval, manifest, configuration,
            provider_registry=providers, sleeper=lambda _: None)
        assert restarted.configuration == accepted and restarted.configuration_hash == accepted_hash
        assert retained_file.read_bytes() == retained_bytes
        assert hashlib.sha256(retained_file.read_bytes()).hexdigest() == retained_sha256
        assert restarted.execute_trial(cached_trial) == cached and len(sent) == 3
        for arm, expected_requests in zip(arms, (3, 5, 9)):
            trial = next(trial for trial in restarted.plan if trial.primary and trial.workflow == arm and trial.trial_id != cached_trial.trial_id)
            output = restarted.execute_trial(trial)
            assert output["status"] == "completed" and output["request_count"] == expected_requests
            assert output["configuration_hash"] == accepted_hash and output["unknown_attempt_ids"] == []
        assert len(sent) == 20
        assert {arm for arm, stage in retained_calls if stage == "proposals"} == set(arms)
        assert not future_calls
        assert restarted.configuration == accepted
        assert hashlib.sha256(retained_file.read_bytes()).hexdigest() == retained_sha256
