"""Synthetic MockHTTP study execution retains its accepted policy versions."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import json
from types import MappingProxyType

import pytest

from backend.tests.test_study_runner import funded_study, mock_registry
from experiments.journal import Journal
from experiments.study_runner import FundedStudyRunner, StudyBlocked, set_spending_lock
from experiments import study_runner
from round_robin.database.models import utcnow
from round_robin.orchestration import protocol


ARMS = ("single_provider", "independent_review", "bounded_debate")
EXPECTED_REQUESTS = dict(zip(ARMS, (3, 5, 9)))


def _trial(runner, arm, *, excluding=()):
    return next(trial for trial in runner.plan if trial.workflow == arm and trial.primary and trial.trial_id not in excluding)


def _execute_arms(runner):
    outputs = [runner.execute_trial(_trial(runner, arm)) for arm in ARMS]
    assert all(output["status"] == "completed" for output in outputs)
    assert [output["request_count"] for output in outputs] == [3, 5, 9]
    assert all(output["unknown_attempt_ids"] == [] for output in outputs)
    return outputs


def test_live_study_object_continues_after_unrelated_mutable_policy_edit(funded_study, monkeypatch):
    _, (approval, manifest, configuration) = funded_study
    providers, sent = mock_registry(configuration)
    with Journal(approval.journal_directory, mode="explicit_live_study") as journal:
        runner = FundedStudyRunner(journal, approval, manifest, configuration,
            provider_registry=providers, sleeper=lambda _: None)
        frozen = deepcopy(runner.configuration)
        selected = protocol.POLICY["profiles"]["bounded_debate"]
        monkeypatch.setitem(selected, "minimum_proposals", selected["minimum_proposals"] + 1)
        _execute_arms(runner)
        assert len(sent) == 17
        assert runner.configuration == frozen
        assert all(request["packet"]["stage"] != "revision" for request in sent)


def test_restart_keeps_frozen_configuration_and_executes_each_retained_arm(funded_study, monkeypatch):
    _, (approval, manifest, configuration) = funded_study
    entry = protocol.POLICY_REGISTRY[protocol.CURRENT_POLICY_VERSION]
    retained_calls, new_default_calls = [], []
    def retained_transition(policy, current, successful_providers=(), **kwargs):
        retained_calls.append((kwargs["profile"], current))
        return entry.engine.next_stage(policy, current, successful_providers, **kwargs)
    def new_transition(policy, current, successful_providers=(), **kwargs):
        new_default_calls.append((kwargs["profile"], current))
        return entry.engine.next_stage(policy, current, successful_providers, **kwargs)
    retained_body = entry.policy
    retained_version = "synthetic-retained-study-policy"
    retained_body["version"] = retained_version
    retained = replace(entry, version=retained_version,
        canonical_policy=json.dumps(retained_body, sort_keys=True, separators=(",", ":")),
        engine=replace(entry.engine, next_stage=retained_transition))
    next_body = entry.policy
    next_version = "synthetic-next-study-default"
    next_body["version"] = next_version
    for arm in ARMS:
        next_body["profiles"][arm]["minimum_proposals"] = 4
    next_default = replace(entry, version=next_version,
        canonical_policy=json.dumps(next_body, sort_keys=True, separators=(",", ":")),
        engine=replace(entry.engine, next_stage=new_transition))
    monkeypatch.setattr(protocol, "POLICY_REGISTRY", MappingProxyType({**protocol.POLICY_REGISTRY,
        retained_version: retained, next_version: next_default}))
    monkeypatch.setattr(protocol, "CURRENT_POLICY_VERSION", retained_version)
    first_providers, first_sent = mock_registry(configuration)
    with Journal(approval.journal_directory, mode="explicit_live_study") as journal:
        first = FundedStudyRunner(journal, approval, manifest, configuration,
            provider_registry=first_providers, sleeper=lambda _: None)
        cached_trial = _trial(first, "single_provider")
        cached = first.execute_trial(cached_trial)
        frozen = deepcopy(first.configuration)
        frozen_hash = first.configuration_hash
        retained_file = first.artifacts / "provider-configuration.json"
        retained_bytes = retained_file.read_bytes()
    assert cached["status"] == "completed" and len(first_sent) == 3
    retained_calls.clear()
    monkeypatch.setattr(protocol, "CURRENT_POLICY_VERSION", next_version)
    restarted_providers, restarted_sent = mock_registry(configuration)
    with Journal(approval.journal_directory, mode="explicit_live_study") as journal:
        restarted = FundedStudyRunner(journal, approval, manifest, configuration,
            provider_registry=restarted_providers, sleeper=lambda _: None)
        assert restarted.configuration == frozen and restarted.configuration_hash == frozen_hash
        assert retained_file.read_bytes() == retained_bytes
        assert restarted.execute_trial(cached_trial) == cached and not restarted_sent
        for arm in ARMS:
            output = restarted.execute_trial(_trial(restarted, arm, excluding=(cached_trial.trial_id,)))
            assert output["status"] == "completed"
            assert output["request_count"] == EXPECTED_REQUESTS[arm]
            assert output["configuration_hash"] == frozen_hash and output["unknown_attempt_ids"] == []
        assert len(restarted_sent) == 17
        assert {arm for arm, stage in retained_calls if stage == "proposals"} == set(ARMS)
        assert not new_default_calls
        assert all(value["version"] == retained_version for value in restarted.configuration["study_workflow_policies"].values())


@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_restart_refuses_missing_or_changed_retained_configuration_before_sends(funded_study, damage):
    _, (approval, manifest, configuration) = funded_study
    providers, sent = mock_registry(configuration)
    with Journal(approval.journal_directory, mode="explicit_live_study") as journal:
        runner = FundedStudyRunner(journal, approval, manifest, configuration, provider_registry=providers)
        retained = runner.artifacts / "provider-configuration.json"
    if damage == "missing":
        retained.unlink()
    else:
        value = json.loads(retained.read_text())
        value["limits"]["per_run_usd"] = "0.01"
        retained.write_text(json.dumps(value))
    with Journal(approval.journal_directory, mode="explicit_live_study") as journal:
        with pytest.raises(StudyBlocked):
            FundedStudyRunner(journal, approval, manifest, configuration, provider_registry=providers)
    assert not sent


@pytest.mark.parametrize("damage", ["missing_arm", "unsupported_arm"])
def test_unsupported_frozen_arm_refuses_before_trial_authorization(funded_study, damage):
    _, (approval, manifest, configuration) = funded_study
    providers, sent = mock_registry(configuration)
    with Journal(approval.journal_directory, mode="explicit_live_study") as journal:
        runner = FundedStudyRunner(journal, approval, manifest, configuration, provider_registry=providers)
        trial = _trial(runner, "bounded_debate")
        if damage == "missing_arm":
            runner.configuration["study_workflow_policies"].pop("bounded_debate")
        else:
            runner.configuration["study_workflow_policies"]["bounded_debate"] = {
                "version": "unsupported", "profile": "bounded_debate", "sha256": "0" * 64}
        with pytest.raises(StudyBlocked):
            runner.execute_trial(trial)
        assert not runner.ledger._state()["runs"]
    assert not sent


@pytest.mark.parametrize("gate", ["request_contract", "approval_expiry", "spending_lock"])
def test_policy_compatibility_retains_existing_study_authority_gates(funded_study, monkeypatch, gate):
    _, (approval, manifest, configuration) = funded_study
    providers, sent = mock_registry(configuration)
    with Journal(approval.journal_directory, mode="explicit_live_study") as journal:
        runner = FundedStudyRunner(journal, approval, manifest, configuration, provider_registry=providers)
        trial = _trial(runner, "single_provider")
        if gate == "request_contract":
            monkeypatch.setattr(study_runner, "request_contract_hash", lambda: "0" * 64)
        elif gate == "approval_expiry":
            runner.approval = approval.model_copy(update={"expires_at": utcnow() - timedelta(seconds=1)})
        else:
            set_spending_lock(approval, True)
        with pytest.raises(StudyBlocked):
            runner.execute_trial(trial)
        assert not runner.ledger._state()["runs"]
    assert not sent
