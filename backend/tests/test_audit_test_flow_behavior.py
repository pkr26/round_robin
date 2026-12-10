import json

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_algorithm_context_and_repair import (
    test_oversized_valid_json_output_is_repaired_before_it_crowds_out_final_review as legacy_repair_check,
)
from backend.tests.test_api import application, client, command, create, start
from backend.tests.test_api_adversarial import (
    test_retry_does_not_use_other_stages_eligibility_to_repeat_refusal as legacy_refusal_check,
)
from backend.tests.test_evidence_regressions import complete_brief
from backend.tests.test_orchestration import drain, factory, seed
from backend.tests.test_runtime_regressions import live_app, start_live
from backend.tests.test_simulated_comparable_choices import quoted_brief
from backend.tests.test_study_runner import mock_registry
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import BudgetOperation, Event, ReportVersion, Run, Step
from round_robin.database.services import lock_policies
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers import simulated
from round_robin.providers.base import ProviderFailure
from round_robin.providers.http import HTTPProvider
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker.tasks import execute_step


PROVIDERS = ("openai", "anthropic", "google")


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tests-slice-1-1")
def test_tests_slice_1_1(factory):
    brief = quoted_brief("option_z", True, ("100", "101", "200"), False)
    run_id = seed(factory, brief=brief)
    drain(factory)
    with factory() as session:
        steps = list(session.scalars(select(Step).where(Step.run_id == run_id)))
        report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id)).content
        proposals = [step.result_json["output"] for step in steps if step.stage == "proposal"]
        audit = next(step.result_json["output"] for step in steps if step.stage == "audit")
    assert len(proposals) == 3 and report["recommendation"]["option_id"] == "option_z"
    substantive_issues = [issue for issue in report["issues"] if issue["severity"] in {"material", "critical"}]
    distinct_content = {json.dumps(proposal, sort_keys=True) for proposal in proposals}
    if len(distinct_content) == 1 and audit["audit_passed"] is True and not substantive_issues:
        raise AuditBehaviorFailure("tests-slice-1-1", "The default decision fixture produced three identical proposals without exercising a disagreement")
    assert len(distinct_content) > 1 or substantive_issues


def _advance(factory, run_id):
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tests-slice-1-4")
def test_tests_slice_1_4(tmp_path, monkeypatch):
    app, configuration = live_app(tmp_path, monkeypatch)
    factory = app.state.session_factory
    registry, requests = mock_registry(configuration)

    try:
        with TestClient(app) as client:
            _, genuine = start_live(client)
        _advance(factory, genuine)
        with factory() as session:
            step_id = session.scalar(select(Step.id).where(Step.run_id == genuine, Step.stage == "intake"))
        assert execute_step(step_id, session_factory=factory, adapter_registry=registry)["status"] == "persisted"
        assert len(requests) == 1 and requests[0]["packet"]["stage"] == "intake"
        drain(factory, registry)
        old_configuration = {**run_configuration(Settings(), "simulated"), "mode": "live", "funded": True}
        synthetic = seed(factory, config=old_configuration, suffix="legacy_live_fixture")
        with factory.begin() as session:
            for policy in lock_policies(session, "owner_test"):
                policy.spending_locked = False
                policy.limit_usd = "20"
                policy.metadata_json = {**policy.metadata_json, "daily_usd": "20", "monthly_usd": "50"}
        sends = len(requests)
        _advance(factory, synthetic)
        with factory() as session:
            run = session.get(Run, synthetic)
            assert len(requests) == sends
            operations = list(session.scalars(select(BudgetOperation).where(
                BudgetOperation.run_id == synthetic, BudgetOperation.kind == "model",
            )))
            if run.stop_reason == "frozen_configuration_unavailable" and not operations:
                raise AuditBehaviorFailure(
                    "tests-slice-1-4", "The nominally funded fixture could not reach the authorization it stands in for under the production guard",
                )
            assert run.status == "running"
    finally:
        app.state.engine.dispose()


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tests-slice-1-6")
def test_tests_slice_1_6(application, client):
    brief = complete_brief()
    meeting = create(client, brief=brief.model_dump(mode="json"))
    started = start(client, meeting)
    assert started.status_code == 202
    run_id = started.json()["id"]
    db = application.state.session_factory
    drain(db)
    route = f"/api/runs/{run_id}"
    with db() as session:
        resolved = session.get(Run, run_id).configuration["resolved_brief"]
    option_refs = {
        option["id"]: {cost["source_ref"] for cost in option["cost_components"]} for option in resolved["options"]
    }
    foreign, *_ = sorted(option_refs["option_b"] - option_refs["option_a"])
    page = client.get(f"{route}/assessments")
    assert page.status_code == 200
    target = next(item for item in page.json()["targets"] if item["target_type"] == "requirement" and item["option_id"] == "option_a")
    fields = {key: target[key] for key in ("target_type", "option_id", "requirement_id", "target_hash")}
    response = client.post(f"{route}/assessments", json=command(
        **fields, expected_run_version=page.json()["run_version"], result="pass", reference_ids=[foreign],
        attestation="I inspected the supplied records for the installation requirement.",
    ))
    if foreign in target["reference_ids"] and response.status_code == 201:
        saved = next(item for item in response.json()["current_items"] if item["target_hash"] == target["target_hash"])
        report = client.get(f"{route}/report")
        assert report.status_code == 200 and saved["reference_ids"] == [foreign]
        option = next(row for row in report.json()["comparison"] if row["option_id"] == "option_a")
        verdict = next(item for item in option["constraint_results"] if item["requirement_id"] == target["requirement_id"])
        assert verdict["basis_refs"] == [foreign] and verdict["method"] == "human"
        raise AuditBehaviorFailure(
            "tests-slice-1-6", "An owner attestation proved one option with a passage from a different supplier",
        )
    assert foreign not in target["reference_ids"] and response.status_code in {409, 422}


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tests-slice-1-9")
def test_tests_slice_1_9(application, client):
    class SynthesisRefuses(SimulatedProvider):
        def generate(self, request):
            if request.stage == "synthesis":
                raise ProviderFailure("refusal", may_have_sent=True)
            return super().generate(request)

    meeting = create(client)
    started = start(client, meeting)
    assert started.status_code == 202
    genuine = started.json()["id"]
    db = application.state.session_factory
    drain(db, {provider: SynthesisRefuses(provider) for provider in PROVIDERS})
    actual = client.get(f"/api/runs/{genuine}/snapshot")
    assert actual.status_code == 200
    assert actual.json()["run"]["stop_reason"] == "synthesis_unavailable"
    assert "audit" not in actual.json()["retryable_stages"]

    legacy_refusal_check(client, application)
    with db() as session:
        replay = session.scalar(select(Run).where(Run.id != genuine))
        assert replay is not None
        refused = session.scalar(select(Step).where(Step.run_id == replay.id, Step.stage == "synthesis"))
        asserted = client.get(f"/api/runs/{replay.id}/snapshot")
    assert asserted.status_code == 200
    if refused.error_code == "refusal" and asserted.json()["retryable_stages"] == ["audit"]:
        raise AuditBehaviorFailure(
            "tests-slice-1-9", "The passing retry regression fabricated a dependent audit that the normal worker cannot dispatch after a refusal",
        )
    assert asserted.json()["retryable_stages"] == actual.json()["retryable_stages"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tests-slice-1-10")
def test_tests_slice_1_10(factory, monkeypatch):
    delivered = []

    class RepairOnce(SimulatedProvider):
        def generate(self, request):
            delivered.append((request.stage, request.repair))
            if request.stage == "synthesis" and not request.repair:
                raise ProviderFailure("schema_invalid", retryable=True, diagnostics=({
                    "code": "contribution_context_envelope", "path": "$",
                },))
            return super().generate(request)

    run_id = seed(factory)
    drain(factory, {provider: RepairOnce(provider) for provider in PROVIDERS})
    assert [repair for stage, repair in delivered if stage == "synthesis"] == [False, True]
    with factory() as session:
        retry = session.scalar(select(Event).where(Event.run_id == run_id, Event.event_type == "step.retry_scheduled"))
        assert retry.payload["error_code"] == "schema_invalid" and session.get(Run, run_id).status == "completed"

    observed = []

    def trace(original):
        def record(self, request):
            observed.append(request.repair)
            return original(self, request)
        return record

    monkeypatch.setattr(simulated.SimulatedProvider, "generate", trace(simulated.SimulatedProvider.generate))
    monkeypatch.setattr(HTTPProvider, "generate", trace(HTTPProvider.generate))
    legacy_repair_check()
    if not observed:
        raise AuditBehaviorFailure(
            "tests-slice-1-10", "The passing test named for recovery made no provider attempt and observed no repair",
        )
    assert observed.count(True) == 1
