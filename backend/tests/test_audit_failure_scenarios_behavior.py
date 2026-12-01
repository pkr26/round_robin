"""Executable evidence for audit findings previously missed by the suite."""

from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

from pydantic import ValidationError
import pytest
from sqlalchemy import select, text

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import application, client, create
from backend.tests.test_artifacts_api import artifacts
from backend.tests.test_audit_calculation_behavior import _compared_brief, _publish
from backend.tests.test_orchestration import drain, factory, seed
from backend.tests.test_research_service import SearchFixture, research_run
from round_robin.database.models import BudgetOperation, EvidenceRecord, Run, Step, utcnow
from round_robin.fixtures import sample_brief
from round_robin.operations.durability import marker_pending
from round_robin.ops import set_policy_flag
from round_robin.orchestration.budget import operations_exposure
from round_robin.providers.base import ProviderFailure, validate_output
from round_robin.providers.simulated import SimulatedProvider
from round_robin.research import service
from round_robin.research.discussion import discussion_issues, reduce_discussion
from round_robin.research.fetcher import FetchResponse, FetchUnavailable
from round_robin.research.search import SearchHit
from round_robin.schemas.contributions import DiscussionObjection
from round_robin.schemas.runtime import RuntimeDecisionReport


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tests-slice-2-3")
def test_tests_slice_2_3(factory):
    run_id = seed(factory)
    failed_validation = []

    class OversizedScriptedProvider(SimulatedProvider):
        def generate(self, request):
            result = super().generate(request)
            if request.stage != "proposal":
                return result
            output = result.output.model_copy(update={"objections": [DiscussionObjection(
                alias=f"new_objection_{index}", severity="minor",
                concern=f"Verify calibration accessibility claim number {index} against the supplied terms.",
                reference_ids=[request.evidence[0]["id"]],
            ) for index in range(1, 13)]})
            with pytest.raises(ProviderFailure) as error:
                validate_output(output, request)
            assert error.value.code == "schema_invalid"
            assert "contribution_context_envelope" in {item["code"] for item in error.value.diagnostics}
            failed_validation.append(request.step_id)
            return replace(result, output=output)

    adapters = {
        "openai": OversizedScriptedProvider("openai"),
        "anthropic": SimulatedProvider("anthropic"),
        "google": SimulatedProvider("google"),
    }
    drain(factory, adapters)
    assert failed_validation
    with factory() as session:
        rejected = session.scalars(select(Step).where(Step.id.in_(failed_validation))).all()
        assert rejected and all(row.stage == "proposal" for row in rejected)
        if any(row.status == "succeeded" and len(row.result_json["output"]["objections"]) == 12 for row in rejected):
            raise AuditBehaviorFailure(
                "tests-slice-2-3", "The worker persisted a scripted contribution rejected by the real output validator",
            )
        assert all(row.status != "succeeded" for row in rejected)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tests-slice-2-4")
def test_tests_slice_2_4():
    brief = sample_brief().model_dump(mode="json")
    run = SimpleNamespace(id="run_audit_answer", configuration={}, input_snapshot=brief)
    concern = "The supplier quote excludes the mandatory calibration bench installation."
    scope = {"evidence_installation_excluded", "evidence_purchase_goal"}

    def apply(stage, provider, fields):
        step = SimpleNamespace(run_id=run.id, id=f"step_{stage}", stage=stage, provider=provider)
        _, current, _ = reduce_discussion(run, step, fields, scope)
        run.configuration["discussion_issues"] = current

    apply("proposal", "anthropic", {"objections": [{
        "alias": "new_objection_1", "severity": "critical", "concern": concern,
        "reference_ids": ["evidence_installation_excluded"], "option_id": "option_a",
    }]})
    opened, = discussion_issues(run)
    assert opened["status"] == "open" and opened["concern"] == concern
    apply("synthesis", "openai", {"objection_responses": [{
        "objection_id": opened["id"], "disposition": "answered", "response": "Noted",
        "reference_ids": ["evidence_purchase_goal"],
    }]})
    apply("audit", "google", {"objection_responses": [{
        "objection_id": opened["id"], "disposition": "resolved", "response": "Fine",
        "reference_ids": ["evidence_purchase_goal"],
    }]})
    issue, = discussion_issues(run)
    assert issue["source_provider"] == "anthropic"
    if issue["status"] == "resolved" and not any(
        "evidence_installation_excluded" in event["reference_ids"]
        for event in issue["events"] if event["disposition"] != "opened"
    ):
        raise AuditBehaviorFailure(
            "tests-slice-2-4", "A content-free answer and unrelated audit reference cleared a critical objection",
        )
    assert issue["status"] in {"open", "answered_pending_review"}


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tests-slice-4-6")
def test_tests_slice_4_6():
    brief = _compared_brief()
    brief["options"] = brief["options"][:2]
    verdicts = {"option_a": "fail", "option_b": "pass"}
    alternate_review = _publish(brief, synthesis=verdicts, audit=verdicts, owner_verdicts=verdicts, chosen="option_b")
    assert alternate_review["readiness"] == "ready_to_choose"
    rejected = _publish(brief, synthesis=verdicts, audit=verdicts, owner_verdicts=verdicts, chosen="option_a")
    comparison = {row["option_id"]: row for row in rejected["comparison"]}
    assert comparison["option_a"]["constraint_results"][0]["result"] == "fail"
    assert comparison["option_b"]["constraint_results"][0]["result"] == "pass"
    recommendation = rejected["recommendation"]
    alternate = comparison["option_b"]["label"]
    if recommendation is None and rejected["readiness"] == "insufficient_evidence" and alternate not in rejected["next_action"]:
        raise AuditBehaviorFailure(
            "tests-slice-4-6", "The report offered no usable alternative after its first choice failed a hard requirement",
        )
    assert (recommendation and recommendation["option_id"] == "option_b") or alternate in rejected["next_action"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tests-slice-5-3")
def test_tests_slice_5_3(research_run):
    class LocalPage:
        def get(self, target, **kwargs):
            return FetchResponse(200, {"content-type": "text/plain"},
                                 b"Workshop label replacements quoted locally in this synthetic fixture.")

    with research_run.begin() as session:
        assert service.schedule_research(session, session.get(Run, "run_local"))
    search = SearchFixture(["https://example.invalid/synthetic-price"])
    assert service.execute_research(
        "run_local", session_factory=research_run, search=search, transport=LocalPage(),
        resolver=lambda host: ["93.184.216.34"],
    )
    assert search.queries and all("PRIVATE_SENTINEL" not in query for query in search.queries)
    with research_run() as session:
        operations = session.scalars(select(BudgetOperation).where(BudgetOperation.kind == "public_search")).all()
        assert len(operations) == len(search.queries)
        now = utcnow()
        later = now + timedelta(days=365)
        planned_charge = Decimal("0.01") * len(search.queries)
        assert operations_exposure(operations, period="daily", now=now) == planned_charge
        exposure = operations_exposure(operations, period="daily", now=later)
        if exposure == planned_charge and all(operation.status == "unknown" for operation in operations):
            raise AuditBehaviorFailure(
                "tests-slice-5-3", "Successful synthetic searches left the same daily exposure one year later",
            )
        assert exposure == 0 and all(operation.status == "settled" for operation in operations)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tests-slice-5-8")
def test_tests_slice_5_8(research_run, monkeypatch):
    clock = SimpleNamespace(now=2000.0)
    monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(service, "research_seconds_available", lambda run: 70)
    with research_run.begin() as session:
        assert service.schedule_research(session, session.get(Run, "run_local"))
    search_timeouts = []
    fetch_timeouts = []

    class FakeSearch:
        def search(self, query, *, timeout):
            search_timeouts.append(timeout)
            return [SearchHit("Calibration budget", f"https://example.invalid/quote-{len(search_timeouts)}")]

    def fetch(candidate_id, allowance, *, timeout, **kwargs):
        fetch_timeouts.append(timeout)
        clock.now = 2069.85
        raise FetchUnavailable("the simulated local source was unavailable")

    monkeypatch.setattr(service, "validate_target", lambda url, resolver, **kwargs: SimpleNamespace(url=url))
    monkeypatch.setattr(service, "collect_source", fetch)
    assert service.execute_research("run_local", session_factory=research_run, search=FakeSearch())
    assert search_timeouts[0] > 2 and fetch_timeouts[0] > 2
    tiny = [value for value in search_timeouts[1:] + fetch_timeouts[1:] if 0 < value < 0.3]
    if tiny:
        raise AuditBehaviorFailure(
            "tests-slice-5-8", "A subsequent research attempt sent with less than 0.3 seconds remaining",
        )
    assert len(search_timeouts) == len(fetch_timeouts) == 1


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tests-slice-5-10")
def test_tests_slice_5_10(artifacts):
    app, client, meeting_id, run_id, saved_report = artifacts
    before = client.get(f"/api/runs/{run_id}/snapshot")
    assert before.status_code == 200 and before.json()["report"] == saved_report
    with app.state.session_factory.begin() as session:
        run = session.get(Run, run_id)
        unrelated = "evidence_unrelated_invalid_text"
        assert unrelated not in saved_report["evidence_ids"]
        session.add(EvidenceRecord(id=unrelated, run_id=run_id, meeting_id=meeting_id, owner_id=run.owner_id,
                                   sha256="a" * 64, content={}))
        session.flush()
        session.execute(text("UPDATE evidence SET content=:content WHERE id=:identity"),
                        {"content": '{"discarded":', "identity": unrelated})
    report = client.get(f"/api/runs/{run_id}/report")
    assert report.status_code == 200 and report.json() == saved_report
    snapshot = client.get(f"/api/runs/{run_id}/snapshot")
    if snapshot.status_code == 503 and snapshot.json()["error"]["code"] == "saved_result_unavailable":
        raise AuditBehaviorFailure(
            "tests-slice-5-10", "Unreferenced damaged evidence prevented reopening a still-readable saved report",
        )
    assert snapshot.status_code == 200 and snapshot.json()["report"] == saved_report
    assert all(entry["id"] != unrelated for entry in (snapshot.json()["evidence"] or []))


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="prior-audit-recheck-b-7")
def test_prior_audit_recheck_b_7(client, application):
    settings = application.state.settings
    assert client.get("/ready").json()["status"] == "ready"
    creation = create(client)
    report = set_policy_flag(application.state.session_factory, name="draining", value=True)
    assert report["draining"] and report["provider_requests"] == 0
    assert not marker_pending(settings.artifact_directory, control_directory=settings.durability_control_directory)
    assert client.get(f"/api/meetings/{creation['id']}").status_code == 200
    check = client.get("/ready")
    if check.status_code == 200 and check.json()["status"] == "ready":
        raise AuditBehaviorFailure(
            "prior-audit-recheck-b-7", "The deployment advertised full readiness while it was draining",
        )
    assert "drain" in check.text.lower()
    assert check.status_code == 503 or check.json()["status"] != "ready"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="persistence-schema-7")
def test_persistence_schema_7():
    brief = _compared_brief()
    brief["options"] = brief["options"][:2]
    verdicts = {"option_a": "pass", "option_b": "pass"}
    published = _publish(brief, synthesis=verdicts, audit=verdicts, owner_verdicts=verdicts)
    actual = RuntimeDecisionReport.model_validate(published).decision_insights
    assert actual.cost_frontier_option_ids == ["option_a"] and actual.dominated_option_ids == ["option_b"]
    misleading = deepcopy(published)
    misleading["decision_insights"].update(cost_frontier_option_ids=["option_b"], dominated_option_ids=["option_a"])
    with pytest.raises(ValidationError, match="Reported cost comparison must match"):
        RuntimeDecisionReport.model_validate(misleading)
    misleading["algorithm_policy_version"] = "synthetic_upgrade_policy_v9"
    try:
        unchecked = RuntimeDecisionReport.model_validate(misleading)
    except ValidationError as error:
        assert "cost comparison" in str(error).lower() or "policy" in str(error).lower()
        return
    if unchecked.decision_insights.cost_frontier_option_ids == ["option_b"]:
        raise AuditBehaviorFailure(
            "persistence-schema-7", "An unfamiliar policy label prevented verification of an inconsistent saved cost comparison",
        )
    assert unchecked.decision_insights.cost_frontier_option_ids == ["option_a"]
