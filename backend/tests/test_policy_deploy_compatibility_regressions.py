"""Native API/worker deploy compatibility for orchestration-control-8.

The waiting/pending cases adapt probe_policy_hash_deploy.py; the in-call case
adapts probe_f8_policy_deploy_api.py. All providers are deterministic simulation.
"""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
import json
from types import MappingProxyType
from pathlib import Path
from tempfile import TemporaryDirectory

from hypothesis import given, settings, strategies as st

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select

from backend.tests.test_api import command, create, start
from backend.tests.test_orchestration import drain
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BriefRevision, BudgetOperation, Command, Event, Outbox, ReportVersion, Run, Step
from round_robin.fixtures import sample_brief
from round_robin.orchestration import protocol
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker.tasks import execute_step


@contextmanager
def _api_environment(tmp_path):
    configuration = replace(Settings(), artifact_directory=tmp_path / "artifacts", durability_control_directory=tmp_path / "durability")
    application = create_app(f"sqlite:///{tmp_path / 'policy.sqlite'}", settings=configuration, initialize=True)
    try:
        with TestClient(application) as connection:
            yield connection, application.state.session_factory
    finally:
        application.state.engine.dispose()


@pytest.fixture
def api(tmp_path):
    with _api_environment(tmp_path) as environment:
        yield environment


def _start(connection, *, waiting=False):
    brief = sample_brief().model_copy(update={"horizon_months": None}) if waiting else sample_brief()
    response = start(connection, create(connection, brief=brief.model_dump(mode="json")))
    assert response.status_code == 202, response.text
    return response.json()["id"]


def _snapshot(connection, run_id):
    response = connection.get(f"/api/runs/{run_id}/snapshot")
    assert response.status_code == 200, response.text
    return response.json()["run"]


def _deploy_experiment(monkeypatch):
    selected = protocol.POLICY["profiles"]["bounded_debate"]
    monkeypatch.setitem(selected, "minimum_proposals", selected["minimum_proposals"] + 1)


def _registry():
    return {provider: SimulatedProvider(provider) for provider in ("openai", "anthropic", "google")}


def _assert_complete(factory, run_id, expected_calls=6):
    with factory() as session:
        run = session.get(Run, run_id)
        attempts = list(session.scalars(select(Attempt).where(Attempt.run_id == run_id)))
        steps = list(session.scalars(select(Step).where(Step.run_id == run_id)))
        report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id))
        observed = {"status": run.status, "stop_reason": run.stop_reason, "report_status": report.content["execution_status"] if report else None,
                    "attempts": [(row.provider, row.status, row.response_json.get("content_discarded")) for row in attempts],
                    "steps": [(row.stage, row.provider, row.status, row.error_code) for row in steps]}
        print("deploy result", observed)
        assert run.status == "completed", observed
        assert report is not None and report.content["execution_status"] == "completed"
        assert len(attempts) == expected_calls and all(row.status == "succeeded" for row in attempts)
        assert all(not row.response_json.get("content_discarded") for row in attempts)
        assert all(row.status == "succeeded" and row.calls == 1 for row in steps)


@pytest.mark.parametrize("phase", ["queued", "running", "awaiting_input"])
def test_experiment_deploy_preserves_production_meeting(api, monkeypatch, phase):
    connection, factory = api
    registry = _registry()
    run_id = _start(connection, waiting=phase == "awaiting_input")
    with factory() as session:
        frozen = deepcopy(session.get(Run, run_id).configuration["discussion_policy"])
    if phase == "running":
        with factory.begin() as session:
            advance_run(session, lock_work_run(session, run_id))
            intake = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))
        assert execute_step(intake, session_factory=factory, adapter_registry=registry)["status"] == "persisted"
        with factory() as session:
            assert session.get(Run, run_id).status == "running"
            assert len(list(session.scalars(select(Step.id).where(Step.run_id == run_id, Step.status == "pending")))) == 3
    elif phase == "awaiting_input":
        drain(factory, registry)
        waiting = _snapshot(connection, run_id)
        assert waiting["status"] == "awaiting_input"
    else:
        assert _snapshot(connection, run_id)["status"] == "queued"
    _deploy_experiment(monkeypatch)
    print("identity", {"frozen": frozen, "deployed": protocol.policy_descriptor()})
    if phase == "awaiting_input":
        answer = connection.post(f"/api/runs/{run_id}/clarifications", json=command(
            expected_run_version=waiting["version"], brief=sample_brief().model_dump(mode="json")))
        assert answer.status_code == 200, answer.text
    drain(factory, registry)
    _assert_complete(factory, run_id)
    assert sum(adapter.calls for adapter in registry.values()) == 6
    with factory() as session:
        assert session.get(Run, run_id).configuration["discussion_policy"] == frozen


def test_experiment_deploy_during_authorized_call_preserves_its_content(api, monkeypatch):
    connection, factory = api
    run_id = _start(connection)
    registry = _registry()
    class DeployDuringProposal(SimulatedProvider):
        def generate(self, request):
            result = super().generate(request)
            if request.stage == "proposal":
                with factory() as session:
                    saved = list(session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal", Step.status == "succeeded")))
                    attempt = session.scalar(select(Attempt).where(Attempt.run_id == run_id, Attempt.provider == self.provider, Attempt.status == "authorized"))
                    assert len(saved) == 2 and attempt is not None
                _deploy_experiment(monkeypatch)
            return result
    registry["google"] = DeployDuringProposal("google")
    drain(factory, registry)
    _assert_complete(factory, run_id)
    assert sum(adapter.calls for adapter in registry.values()) == 6


def test_experiment_profile_hash_is_local_to_that_profile(monkeypatch):
    before = {name: protocol.policy_descriptor(name) for name in ("independent_review", "single_provider", "bounded_debate")}
    _deploy_experiment(monkeypatch)
    after = {name: protocol.policy_descriptor(name) for name in before}
    assert after == before  # Registered versions retain their immutable bodies.
    entry = protocol.POLICY_REGISTRY[protocol.CURRENT_POLICY_VERSION]
    body = entry.policy
    body["profiles"]["bounded_debate"]["minimum_proposals"] += 1
    changed = replace(entry, canonical_policy=json.dumps(body, sort_keys=True, separators=(",", ":")))
    monkeypatch.setattr(protocol, "POLICY_REGISTRY", MappingProxyType({**protocol.POLICY_REGISTRY, entry.version: changed}))
    after = {name: protocol.policy_descriptor(name) for name in before}
    assert after["independent_review"] == before["independent_review"]
    assert after["single_provider"] == before["single_provider"]
    assert after["bounded_debate"] != before["bounded_debate"]


@pytest.mark.parametrize("descriptor", [
    {}, [], False, "unrecognized", {"version": "unsupported", "profile": "independent_review", "sha256": "0" * 64},
    {"version": "bounded-independent-review-v2", "profile": "independent_review", "sha256": "0" * 64},
])
def test_unsupported_policy_blocks_worker_before_authorization(api, descriptor):
    connection, factory = api
    run_id = _start(connection)
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
        step = session.scalar(select(Step).where(Step.run_id == run_id))
        step_id = step.id
        run = session.get(Run, run_id)
        run.configuration = {**run.configuration, "discussion_policy": descriptor}
    registry = _registry()
    result = execute_step(step_id, session_factory=factory, adapter_registry=registry)
    assert result == {"status": "policy_blocked", "code": "discussion_policy_incompatible"}
    assert sum(adapter.calls for adapter in registry.values()) == 0
    with factory() as session:
        assert session.scalar(select(Attempt).where(Attempt.run_id == run_id)) is None
        assert session.get(Step, step_id).calls == 0
        assert not [row for row in session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id)) if row.metadata_json.get("model_call") is True]


@pytest.mark.parametrize("profile", ["single_provider", "bounded_debate"])
def test_registered_experiment_identity_cannot_enable_production_worker(api, profile):
    connection, factory = api
    run_id = _start(connection)
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id))
        run = session.get(Run, run_id)
        run.configuration = {**run.configuration, "discussion_policy": protocol.policy_descriptor(profile)}
    registry = _registry()
    result = execute_step(step_id, session_factory=factory, adapter_registry=registry)
    assert result == {"status": "policy_blocked", "code": "discussion_policy_incompatible"}
    assert sum(adapter.calls for adapter in registry.values()) == 0
    with factory() as session:
        assert session.scalar(select(Attempt).where(Attempt.run_id == run_id)) is None


def test_incompatible_clarification_is_rejected_without_consuming_answer(api):
    connection, factory = api
    run_id = _start(connection, waiting=True)
    registry = _registry()
    drain(factory, registry)
    waiting = _snapshot(connection, run_id)
    assert waiting["status"] == "awaiting_input"
    with factory.begin() as session:
        run = session.get(Run, run_id)
        run.configuration = {**run.configuration, "discussion_policy": {"version": "unsupported", "profile": "independent_review", "sha256": "0" * 64}}
        before = (deepcopy(run.input_snapshot), run.input_expires_at, run.resumption_expires_at)
        counts = {model.__name__: session.scalar(select(func.count()).select_from(model)) for model in (BriefRevision, Command, Event, Outbox)}
    calls = sum(adapter.calls for adapter in registry.values())
    answer = connection.post(f"/api/runs/{run_id}/clarifications", json=command(
        expected_run_version=waiting["version"], brief=sample_brief().model_dump(mode="json")))
    assert answer.status_code == 409, answer.text
    assert answer.json()["error"]["code"] == "discussion_policy_incompatible"
    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.version) == ("awaiting_input", waiting["version"])
        assert (run.input_snapshot, run.input_expires_at, run.resumption_expires_at) == before
        assert {model.__name__: session.scalar(select(func.count()).select_from(model)) for model in (BriefRevision, Command, Event, Outbox)} == counts
    assert sum(adapter.calls for adapter in registry.values()) == calls


@settings(max_examples=4, deadline=None, derandomize=True, database=None)
@given(production_quorum=st.integers(min_value=4, max_value=7),
       experiment_profile=st.sampled_from(["single_provider", "bounded_debate"]),
       experiment_quorum=st.integers(min_value=1, max_value=5))
def test_frozen_run_uses_its_executable_version_after_default_changes(tmp_path_factory,
        production_quorum, experiment_profile, experiment_quorum):
    """Each generated deploy changes both a default graph and an unused profile.

    The accepted meeting must complete under its old graph; a later meeting must
    visibly execute the new graph. This distinguishes dispatch from hash bypass.
    """
    with TemporaryDirectory(dir=tmp_path_factory.getbasetemp()) as directory:
        with _api_environment(Path(directory)) as api, pytest.MonkeyPatch.context() as monkeypatch:
            _assert_version_dispatch(api, monkeypatch, production_quorum, experiment_profile, experiment_quorum)


def _assert_version_dispatch(api, monkeypatch, production_quorum, experiment_profile, experiment_quorum):
    connection, factory = api
    registry = _registry()
    old_run = _start(connection)
    with factory() as session:
        frozen = deepcopy(session.get(Run, old_run).configuration["discussion_policy"])
    entry = protocol.POLICY_REGISTRY[frozen["version"]]
    body = entry.policy
    new_version = f"synthetic-registry-test-quorum-{production_quorum}-{experiment_profile}-{experiment_quorum}"
    body["version"] = new_version
    body["profiles"]["independent_review"]["minimum_proposals"] = production_quorum
    body["profiles"][experiment_profile]["minimum_proposals"] = experiment_quorum
    transitions = []
    def new_transition(policy, current, successful_providers=(), **kwargs):
        transitions.append(current)
        return entry.engine.next_stage(policy, current, successful_providers, **kwargs)
    alternate = replace(entry, version=new_version,
        canonical_policy=json.dumps(body, sort_keys=True, separators=(",", ":")),
        engine=replace(entry.engine, next_stage=new_transition))
    with monkeypatch.context() as deploy:
        deploy.setattr(protocol, "POLICY_REGISTRY", MappingProxyType({**protocol.POLICY_REGISTRY, new_version: alternate}))
        deploy.setattr(protocol, "CURRENT_POLICY_VERSION", new_version)
        new_run = _start(connection)
        drain(factory, registry)
        _assert_complete(factory, old_run)
        with factory() as session:
            old = session.get(Run, old_run)
            new = session.get(Run, new_run)
            assert old.configuration["discussion_policy"] == frozen
            assert new.configuration["discussion_policy"]["version"] == new_version
            assert new.stop_reason == "insufficient_independent_proposals"
            assert new.status == "completed_with_limitations"
            attempts = list(session.scalars(select(Attempt).where(Attempt.run_id == new_run)))
            assert len(attempts) == 4 and all(row.status == "succeeded" for row in attempts)
            assert all(not row.response_json.get("content_discarded") for row in attempts)
            assert {row.stage for row in session.scalars(select(Step).where(Step.run_id == new_run))} == {"intake", "proposal"}
        assert transitions == ["intake", "proposals"]
        assert sum(adapter.calls for adapter in registry.values()) == 10


@pytest.mark.parametrize("phase", ["queued", "running", "awaiting_input"])
def test_historical_policy_identity_survives_experiment_deploy(api, monkeypatch, phase):
    connection, factory = api
    registry = _registry()
    run_id = _start(connection, waiting=phase == "awaiting_input")
    historical = protocol.policy_descriptor(version=protocol.LEGACY_POLICY_VERSION)
    with factory.begin() as session:
        run = session.get(Run, run_id)
        run.configuration = {**run.configuration, "discussion_policy": historical}
    if phase == "awaiting_input":
        drain(factory, registry)
        waiting = _snapshot(connection, run_id)
        assert waiting["status"] == "awaiting_input"
    elif phase == "running":
        with factory.begin() as session:
            advance_run(session, lock_work_run(session, run_id))
            intake = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))
        assert execute_step(intake, session_factory=factory, adapter_registry=registry)["status"] == "persisted"
    _deploy_experiment(monkeypatch)
    if phase == "awaiting_input":
        answer = connection.post(f"/api/runs/{run_id}/clarifications", json=command(
            expected_run_version=waiting["version"], brief=sample_brief().model_dump(mode="json")))
        assert answer.status_code == 200, answer.text
    drain(factory, registry)
    _assert_complete(factory, run_id)
    with factory() as session:
        assert session.get(Run, run_id).configuration["discussion_policy"] == historical
