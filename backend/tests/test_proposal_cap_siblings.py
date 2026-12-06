"""Optional proposal denials preserve paid siblings and the protected finish work."""
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient
from hypothesis import given, settings, strategies as st
import pytest
from sqlalchemy import select

from backend.tests.test_orchestration import drain
from backend.tests.test_runtime_regressions import live_app, start_live
from backend.tests.test_study_runner import mock_registry
from round_robin.database.models import Attempt, BudgetOperation, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.orchestration import configuration as frozen_configuration
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import operations_exposure
from round_robin.orchestration.controller import advance_run
from round_robin.worker.tasks import build_request, execute_step


PROVIDERS = ("openai", "anthropic", "google")
CAPS = (("deployment", "daily"), ("deployment", "monthly"),
        ("owner", "daily"), ("owner", "monthly"))


def _exercise(tmp_path, monkeypatch, *, cap=None, configuration_fault=None,
              order=PROVIDERS, headroom_tenths=5):
    app, configuration = live_app(tmp_path, monkeypatch, aggregate="20")
    factory = app.state.session_factory
    first, second, refused = order
    proposals, outcomes, at_denial = {}, {}, {}
    cap_usd, prior_cost = Decimal("10"), Decimal("0")
    if cap:
        scope, period = cap
        with factory.begin() as session:
            deployment, owner = lock_policies(session, "owner_local")
            policy = deployment if scope == "deployment" else owner
            policy.metadata_json = {**policy.metadata_json, f"{period}_usd": str(cap_usd)}
        reason = f"{scope}_{period}_budget_exhausted"
    else:
        reason = ("frozen_configuration_changed" if configuration_fault == "changed"
                  else "frozen_configuration_unavailable")
    terminal = configuration_fault in {"malformed", "changed", "missing_identity"}

    def execute(provider):
        outcomes[provider] = execute_step(proposals[provider], session_factory=factory,
                                          adapter_registry=registry)

    def receive(provider, packet):
        if packet["stage"] != "proposal":
            return
        if provider == first:
            execute(second)
            return
        assert provider == second, "A refused proposal must never reach MockTransport"
        with factory() as session:
            assert all(session.get(Step, proposals[p]).status == "authorized" for p in (first, second))
            attempts = list(session.scalars(select(Attempt).where(Attempt.run_id == run_id,
                                                                  Attempt.status == "authorized")))
            assert {attempt.provider for attempt in attempts} == {first, second}

        path = app.state.settings.provider_config_file
        saved_file = path.read_text()
        saved_configuration = None
        try:
            with monkeypatch.context() as fault_patch:
                if configuration_fault == "read_once":
                    original_read = frozen_configuration.read_operator_configuration
                    def unreadable_once(operator_path):
                        # Restore before progress or either already-paid receipt reads the file.
                        fault_patch.setattr(frozen_configuration, "read_operator_configuration", original_read)
                        raise OSError("synthetic one-shot operator file read failure")
                    fault_patch.setattr(frozen_configuration, "read_operator_configuration", unreadable_once)
                elif configuration_fault == "malformed":
                    path.write_text("{}")
                elif configuration_fault == "changed":
                    changed = json.loads(saved_file)
                    changed["models"][first] = "synthetic-changed-model"
                    path.write_text(json.dumps(changed))
                elif configuration_fault == "missing_identity":
                    with factory.begin() as session:
                        run = lock_work_run(session, run_id)
                        saved_configuration = dict(run.configuration)
                        run.configuration = {key: value for key, value in run.configuration.items()
                                             if key != "operator_configuration_hash"}
                execute(refused)
        finally:
            if configuration_fault in {"malformed", "changed"}:
                path.write_text(saved_file)
            if saved_configuration is not None:
                with factory.begin() as session:
                    run = lock_work_run(session, run_id)
                    run.configuration = {**run.configuration,
                                         "operator_configuration_hash": saved_configuration["operator_configuration_hash"]}
        with factory() as session:
            hold = session.get(BudgetOperation, f"finish_{run_id}")
            at_denial.update(run_status=session.get(Run, run_id).status,
                             sibling_statuses=[session.get(Step, proposals[p]).status for p in (first, second)],
                             hold=(hold.status, Decimal(hold.reserved_usd)))
            if cap:
                assert operations_exposure(list(session.scalars(select(BudgetOperation))), period=cap[1]) <= cap_usd

    registry, requests = mock_registry(configuration, on_request=receive)
    with TestClient(app) as client:
        _, run_id = start_live(client)
        with factory.begin() as session:
            advance_run(session, lock_work_run(session, run_id))
            intake_id = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake"))
        assert execute_step(intake_id, session_factory=factory, adapter_registry=registry)["status"] == "persisted"
        with factory.begin() as session:
            run = lock_work_run(session, run_id)
            steps = list(session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal")))
            proposals.update({step.provider: step.id for step in steps})
            assert set(proposals) == set(PROVIDERS)
            initial_hold = Decimal(session.get(BudgetOperation, f"finish_{run_id}").reserved_usd)
            assert initial_hold > 0
            if cap:
                bounds = {step.provider: registry[step.provider].conservative_bound(build_request(session, run, step))
                          for step in steps}
                exposure = operations_exposure(list(session.scalars(select(BudgetOperation))), period=cap[1])
                # Real settled usage leaves room for two conservative reservations,
                # with strictly less than the third reservation still available.
                prior_cost = (cap_usd - exposure - bounds[first] - bounds[second]
                              - bounds[refused] * Decimal(headroom_tenths) / 10)
                assert prior_cost > 0
                session.add(BudgetOperation(id="earlier_paid_usage", owner_id=run.owner_id, run_id=None,
                                            kind="model", status="settled", reserved_usd=str(prior_cost),
                                            settled_usd=str(prior_cost), authorized_at=utcnow(), metadata_json={}))

        # Nested MockTransport callbacks hold both HTTP responses until the
        # third claim finishes. Both immutable authorizations have committed.
        execute(first)
        assert [entry["provider"] for entry in requests if entry["packet"]["stage"] == "proposal"] == [first, second]
        with factory() as session:
            denied = session.get(Step, proposals[refused])
            assert denied.calls == 0
            assert session.scalar(select(Attempt.id).where(Attempt.step_id == denied.id)) is None
            assert (denied.status, denied.error_code) == ("failed" if terminal else "skipped", reason)

        assert outcomes[refused] == {"status": "policy_blocked" if terminal else "policy_skipped", "code": reason}
        if terminal:
            assert at_denial["run_status"] == "failed"
            assert [outcomes[p]["status"] for p in (first, second)] == ["late_result_fenced"] * 2
            with factory() as session:
                assert session.get(Run, run_id).stop_reason == reason
                for provider in (first, second):
                    assert session.get(Step, proposals[provider]).result_json is None
                    attempt = session.scalar(select(Attempt).where(Attempt.step_id == proposals[provider]))
                    assert Decimal(attempt.settled_usd) > 0
                    assert attempt.response_json["content_discarded"] is True
                hold = session.get(BudgetOperation, f"finish_{run_id}")
                assert (hold.status, Decimal(hold.reserved_usd)) == ("released", 0)
            return

        assert at_denial == {"run_status": "running", "sibling_statuses": ["authorized"] * 2,
                             "hold": ("held", initial_hold)}
        assert [outcomes[p]["status"] for p in (first, second)] == ["persisted"] * 2
        drain(factory, registry)
        response = client.get(f"/api/runs/{run_id}/report")
        assert response.status_code == 200, response.text
        report = response.json()
        assert report["execution_status"] == "completed_with_limitations"
        assert report["recommendation"] is not None
        assert report["assessment"]["synthesis_valid"] and report["assessment"]["audit_succeeded"]
        with factory() as session:
            for provider in (first, second):
                step = session.get(Step, proposals[provider])
                assert step.status == "succeeded" and step.result_json["output"]
            attempts = list(session.scalars(select(Attempt).where(Attempt.run_id == run_id)))
            assert len(attempts) == len(requests) == 5
            assert all(attempt.status == "succeeded" and Decimal(attempt.settled_usd) > 0
                       and not attempt.response_json.get("content_discarded") for attempt in attempts)
            operations = list(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id)))
            model_operations = [operation for operation in operations if operation.kind == "model"]
            assert len(model_operations) == 5 and all(operation.status == "settled" for operation in model_operations)
            settled = sum((Decimal(operation.settled_usd) for operation in model_operations), Decimal("0"))
            assert settled == sum((Decimal(attempt.settled_usd) for attempt in attempts), Decimal("0"))
            hold = session.get(BudgetOperation, f"finish_{run_id}")
            assert (hold.status, Decimal(hold.reserved_usd)) == ("released", 0)
            assert operations_exposure(operations) == settled
            if cap:
                all_operations = list(session.scalars(select(BudgetOperation)))
                assert operations_exposure(all_operations, period=cap[1]) == prior_cost + settled <= cap_usd
        usage = report["usage"]
        assert usage["status"] == "reported" and usage["unknown_operation_ids"] == []
        assert usage["request_count"] == 5
        assert Decimal(usage["actual_cost"]) == Decimal(usage["conservative_exposure_usd"]) == settled


@pytest.mark.parametrize("cap", CAPS, ids=[f"{scope}-{period}" for scope, period in CAPS])
def test_aggregate_cap_denial_preserves_paid_proposals(tmp_path, monkeypatch, cap):
    _exercise(tmp_path, monkeypatch, cap=cap)


@settings(max_examples=8, deadline=None, derandomize=True, database=None)
@given(order=st.permutations(PROVIDERS), headroom_tenths=st.integers(min_value=1, max_value=9))
def test_paid_proposals_survive_cap_edges_for_any_provider_order(order, headroom_tenths):
    # Each generated schedule gets independent SQL state, config, and patches.
    with TemporaryDirectory() as directory, pytest.MonkeyPatch.context() as monkeypatch:
        _exercise(Path(directory), monkeypatch, cap=("deployment", "daily"),
                  order=order, headroom_tenths=headroom_tenths)


def test_one_unreadable_configuration_read_preserves_paid_proposals(tmp_path, monkeypatch):
    _exercise(tmp_path, monkeypatch, configuration_fault="read_once")


@pytest.mark.parametrize("configuration_fault", ["malformed", "changed", "missing_identity"])
def test_lost_configuration_authority_still_fences_paid_proposals(tmp_path, monkeypatch, configuration_fault):
    _exercise(tmp_path, monkeypatch, configuration_fault=configuration_fault)
