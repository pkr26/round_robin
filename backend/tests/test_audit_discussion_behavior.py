from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import application, client, create, start
from backend.tests.test_decisive_report import offers
from backend.tests.test_audit_deliberation_behavior import disagreeing_panel
from backend.tests.test_evidence_regressions import claim
from backend.tests.test_orchestration import drain
from backend.tests.test_providers import output, packet
from round_robin.orchestration.reporting import build_report
from round_robin.providers.base import ProviderFailure, ProviderOutput, validate_output
from round_robin.providers.simulated import SimulatedProvider
from round_robin.research.claims import ClaimRejected
from round_robin.research.discussion import assessment_target, reduce_discussion
from round_robin.schemas.discussion import ScopedAssessment


PROVIDERS = ("openai", "anthropic", "google")
COST = {"id": "evidence_cost", "sha256": "a" * 64, "verification_status": "user_supplied"}
CONCERN = "The site requires on-site setup, but the quoted package explicitly excludes it."


def _synthetic_report(contributions):
    at = datetime(2026, 11, 29, 18, tzinfo=timezone.utc)
    brief = offers()
    for option in brief["options"]:
        for line in option["cost_components"]:
            line["source_ref"] = COST["id"]
    run = SimpleNamespace(
        id="run_discussion", owner_id="owner_test", created_at=at, event_sequence=0, input_snapshot=brief,
        configuration={"mode": "live", "resolved_brief": brief, "evidence_prepared": True},
    )
    run.configuration["evidence_assessments"] = [
        ScopedAssessment(
            id=f"assessment_{option['id']}", target_type="option_costs", option_id=option["id"],
            target_hash=assessment_target(run, "option_costs", option["id"]),
            reference_ids=[COST["id"]], evidence_hashes={COST["id"]: COST["sha256"]},
            result="supported", attestation="I confirmed the quoted cost for this synthetic fixture.",
            actor_id=run.owner_id, run_id=run.id, recorded_at=at,
        ).model_dump(mode="json")
        for option in brief["options"]
    ]
    steps = []
    for index, (stage, provider, content) in enumerate(contributions):
        step = SimpleNamespace(
            id=f"step_{index}", run_id=run.id, stage=stage, provider=provider, stage_iteration=0,
            status="succeeded", error_code=None,
        )
        value = content(run.configuration.get("discussion_issues", [])) if callable(content) else content
        reduced, issues, _ = reduce_discussion(run, step, value, {COST["id"]})
        step.result_json = {"output": reduced}
        run.configuration["discussion_issues"] = issues
        steps.append(step)

    return build_report(
        run, steps, status="completed", stop_reason="protocol_complete", report_id="report_discussion", version=1,
        usage={"simulated": False, "status": "reported", "actual_cost": "0", "conservative_exposure_usd": "0",
               "unknown_operation_ids": [], "request_count": len(steps)},
        evidence=[COST], published_at=at,
    )


def _objection(severity):
    return {"alias": "new_objection_1", "severity": severity, "option_id": "option_a", "concern": CONCERN,
            "reference_ids": [COST["id"]]}


def _response(objection, disposition, explanation, reference):
    return {"objection_id": objection, "disposition": disposition, "response": explanation, "reference_ids": [reference]}


def _choice(**fields):
    return {"summary": "Compare the synthetic supplier options.", "recommendation_option_id": "option_a", **fields}


def _run_discussion(client, application, change):
    calls = []

    class Scripted(SimulatedProvider):
        def generate(self, request):
            original = super().generate(request)
            calls.append((self.provider, request))
            values = change(self.provider, request, calls)
            if not values:
                return original
            result = ProviderOutput.model_validate({**original.output.model_dump(mode="json"), **values})
            validate_output(result, request)
            return replace(original, output=result)

    started = start(client, create(client, offers()))
    assert started.status_code == 202, started.text
    run_id = started.json()["id"]
    drain(application.state.session_factory, {name: Scripted(name) for name in PROVIDERS})
    response = client.get(f"/api/runs/{run_id}/report")
    assert response.status_code == 200, response.text
    return response.json(), calls


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="claims-discussion-1")
def test_claims_discussion_1():
    def acknowledge(issues):
        return _choice(objection_responses=[_response(
            issues[0]["id"], "answered", "Agreed. This quote does not cover the required service.", COST["id"],
        )])

    def uphold(issues):
        return _choice(audit_passed=True, objection_responses=[_response(
            issues[0]["id"], "resolved", "Confirmed the issue remains valid and the required service is absent.", COST["id"],
        )])

    result = _synthetic_report([
        ("proposal", "google", _choice(objections=[_objection("critical")])),
        ("proposal", "anthropic", _choice()),
        ("synthesis", "openai", acknowledge),
        ("audit", "anthropic", uphold),
    ])
    issue, = result["issues"]
    assert issue["concern"] == CONCERN and issue["severity"] == "critical"
    if issue["status"] == "resolved" and result["readiness"] == "ready_to_choose":
        assert result["recommendation"]["option_id"] == "option_a"
        raise AuditBehaviorFailure("claims-discussion-1", "An upheld critical objection clears the recommendation for its own target")
    assert result["readiness"] != "ready_to_choose"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="claims-discussion-5")
def test_claims_discussion_5():
    def make_report(proposal):
        return _synthetic_report([
            ("proposal", "google", proposal), ("proposal", "anthropic", _choice()),
            ("synthesis", "openai", _choice()), ("audit", "anthropic", _choice(audit_passed=True)),
        ])

    structured = make_report(_choice(objections=[_objection("material")]))
    free_text = make_report(_choice(dissent=[CONCERN]))
    assert structured["issues"][0]["concern"] == free_text["issues"][0]["concern"] == CONCERN
    assert structured["readiness"] != "ready_to_choose"
    if free_text["issues"][0]["severity"] == "minor" and free_text["readiness"] == "ready_to_choose":
        raise AuditBehaviorFailure("claims-discussion-5", "Putting the same unresolved material concern in dissent clears the decision gate")
    assert free_text["readiness"] != "ready_to_choose"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="claims-discussion-7")
def test_claims_discussion_7():
    request = replace(packet(), stage="synthesis")
    observed = ProviderOutput.model_validate({**output(), "claims": [
        {**claim("new_claim_1"), "evidence_status": "mixed", "refuting_reference_ids": ["new_claim_2"]},
        {**claim("new_claim_2"), "evidence_status": "mixed", "refuting_reference_ids": ["new_claim_1"]},
    ]})
    one_way = observed.model_copy(deep=True)
    one_way.claims[1].refuting_reference_ids = []
    assert len(validate_output(one_way, request).claims) == 2
    try:
        validated = validate_output(observed, request)
    except ProviderFailure as error:
        if error.code == "invalid_reference" and isinstance(error.__cause__, ClaimRejected) and "circular support chain" in str(error.__cause__):
            raise AuditBehaviorFailure("claims-discussion-7", "Mutual refutation is rejected as circular support") from error
        raise
    assert len(validated.claims) == 2


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="claims-discussion-8")
def test_claims_discussion_8(client, application):
    def raise_concern(provider, request, _calls):
        if request.stage == "proposal" and provider == "google":
            return {"objections": [_objection("material") | {"reference_ids": []}]}
        return {}

    _, calls = _run_discussion(client, application, raise_concern)
    request = next(request for _, request in calls if request.stage == "synthesis")
    open_issue, = request.open_objections
    assert open_issue["concern"] == CONCERN
    matching = [objection for peer in request.peer_outputs for objection in peer["output"]["objections"]
                if objection["concern"] == CONCERN]
    assert len(matching) == 1
    label = matching[0]["alias"]
    reference = request.evidence[0]["id"]
    initial = SimulatedProvider("openai").generate(request).output.model_dump(mode="json")

    def answer(objection_id):
        return ProviderOutput.model_validate({**initial, "objection_responses": [
            _response(objection_id, "answered", "Checkout includes the missing setup item.", reference),
        ]})

    assert validate_output(answer(open_issue["id"]), request)
    try:
        validate_output(answer(label), request)
    except ProviderFailure as error:
        if "alias" not in open_issue and error.code == "invalid_reference" and not error.diagnostics:
            raise AuditBehaviorFailure("claims-discussion-8", "The sole visible alias is rejected without repair guidance") from error
        assert error.diagnostics
    else:
        assert open_issue.get("alias") == label


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="claims-discussion-9")
def test_claims_discussion_9(client, application):
    def withdraw_in_another_role(provider, request, _calls):
        if request.stage == "proposal" and provider == "openai":
            return {"objections": [_objection("critical") | {"reference_ids": []}]}
        if request.stage == "synthesis" and request.open_objections:
            issue, = request.open_objections
            return {"objection_responses": [_response(
                issue["id"], "withdrawn", "Withdrawing this objection.", request.evidence[0]["id"],
            )]}
        return {}

    report, calls = _run_discussion(client, application, withdraw_in_another_role)
    issue, = (row for row in report["issues"] if row["concern"] == CONCERN)
    audit = next(request for _, request in calls if request.stage == "audit")
    if issue["status"] == "withdrawn" and not any(row["id"] == issue["id"] for row in audit.open_objections):
        raise AuditBehaviorFailure("claims-discussion-9", "A same-provider synthesis withdrawal bypasses independent audit")
    assert issue["status"] != "withdrawn" or any(row["id"] == issue["id"] for row in audit.open_objections)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="e2e-dynamic-run-7")
def test_e2e_dynamic_run_7(client, application):
    defect = "The initial synthesis omitted the 20-month break-even."

    def accept_correction(_provider, request, calls):
        if request.stage == "audit" and sum(call.stage == "audit" for _, call in calls) == 1:
            return {"audit_passed": False, "critical_defects": [defect], "dissent": []}
        if request.stage in {"synthesis", "audit"} and request.open_objections:
            return {"dissent": [], "objection_responses": [
                _response(issue["id"], "resolved" if request.stage == "audit" else "answered",
                          "The corrected calculation includes the 20-month break-even.", request.calculations[0]["id"])
                for issue in request.open_objections
            ]}
        return {"dissent": []}

    report, _ = _run_discussion(client, application, accept_correction)
    issue, = (row for row in report["issues"] if row["concern"] == defect)
    assert report["assessment"]["audit_succeeded"] and issue["status"] == "resolved"
    if defect in report["dissent"]:
        raise AuditBehaviorFailure("e2e-dynamic-run-7", "The resolved defect is still listed as current dissent")


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="e2e-dynamic-run-9")
def test_e2e_dynamic_run_9():
    from backend.tests.test_audit_calculation_behavior import SETUP_REQUIREMENT, _compared_brief, _publish

    brief = _compared_brief()
    report = _publish(brief, synthesis={}, audit={})
    assert not report["simulated"] and report["assessment"]["audit_succeeded"]
    verdicts = [result for row in report["comparison"] for result in row["constraint_results"]
                if result["requirement_id"] == SETUP_REQUIREMENT]
    assert verdicts and all(item["result"] == "unknown" for item in verdicts)
    if any("simulation cannot establish" in item["reason"] or "offline fixture" in item["assessor"] for item in verdicts):
        raise AuditBehaviorFailure("e2e-dynamic-run-9", "A live report attributes its missing provider verdicts to simulation")


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="deliberation-science-4")
def test_deliberation_science_4(disagreeing_panel):
    _, calls, _ = disagreeing_panel
    vendor, first_synthesis = next((vendor, request) for vendor, _, request in calls if request["stage"] == "synthesis")
    inputs = [peer for peer in first_synthesis["peer_outputs"] if peer["stage"] == "proposal"]
    assert len(inputs) >= 2
    if vendor == "openai" and inputs[0]["provider"] == vendor:
        raise AuditBehaviorFailure("deliberation-science-4", "The synthesis receives its own publisher-labelled opening first")
    assert all(peer.get("provider") not in PROVIDERS for peer in inputs)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="deliberation-science-2")
def test_deliberation_science_2(client, application):
    defect = "The proposed installer will miss the delivery date."

    def unsupported_defect(_provider, request, calls):
        if request.stage == "audit" and sum(item.stage == "audit" for _, item in calls) == 1:
            return {"audit_passed": False, "critical_defects": [defect], "reference_ids": [], "dissent": []}
        return {"dissent": []}

    report, calls = _run_discussion(client, application, unsupported_defect)
    initial_result = next(request for _, request in calls if request.stage == "audit")
    assert initial_result.brief["deadline"] is None
    issue, = (row for row in report["issues"] if row["concern"] == defect)
    assert not issue["reference_ids"]
    syntheses = [request for _, request in calls if request.stage == "synthesis"]
    if len(syntheses) == 2 and any(row["id"] == issue["id"] for row in syntheses[1].open_objections):
        raise AuditBehaviorFailure("deliberation-science-2", "The unsupported auditor statement orders an extra synthesis")
    assert len(syntheses) == 1


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="deliberation-science-5")
def test_deliberation_science_5(client, application):
    def carry_condition(provider, request, _calls):
        if request.stage == "proposal" and provider == "google":
            return {"dissent": [], "objections": [_objection("material") | {"reference_ids": []}]}
        if request.stage == "synthesis" and request.open_objections:
            return {"dissent": [], "objection_responses": [
                _response(issue["id"], "answered", "The quote does not resolve the installation gap.",
                          request.evidence[0]["id"])
                for issue in request.open_objections
            ]}
        if request.stage == "audit":
            return {"dissent": [], "audit_passed": True, "summary": "I agree the missing fee remains an explicit condition."}
        return {"dissent": []}

    report, calls = _run_discussion(client, application, carry_condition)
    aud = [item for _, item in calls if item.stage == "audit"]
    issue, = (item for item in report["issues"] if item["concern"] == CONCERN)
    assert issue["severity"] == "material" and report["assessment"]["audit_succeeded"]
    if len(aud) == 2 and issue["status"] == "answered_pending_review":
        assert aud[0].brief == aud[1].brief and aud[0].evidence == aud[1].evidence
        raise AuditBehaviorFailure("deliberation-science-5", "An acknowledged unknown consumes a second audit without new evidence")
    assert len(aud) == 1
    assert CONCERN in report["dissent"] or any(CONCERN in str(item) for item in report["next_evidence"])


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="e2e-dynamic-run-8")
def test_e2e_dynamic_run_8(client, application):
    def no_date(provider, request, _calls):
        if request.stage == "proposal" and provider == "google":
            return {"dissent": [], "objections": [_objection("material") | {"reference_ids": []}]}
        return {"dissent": []}

    report, _ = _run_discussion(client, application, no_date)
    assert report["assessment"]["audit_succeeded"]
    issue, = (item for item in report["issues"] if item["concern"] == CONCERN)
    assert issue["source_stage"] == "proposal" and issue["severity"] == "material" and issue["status"] == "open"
    if "The audit retains an unresolved critical defect." in report["readiness_reasons"]:
        raise AuditBehaviorFailure("e2e-dynamic-run-8", "The report attributes a proposer's material issue to the approving audit")
    assert any(CONCERN in line for line in report["dissent"])


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="vision-gap-9")
def test_vision_gap_9():
    request = packet()
    known_choice = validate_output(ProviderOutput.model_validate(output()), request)
    assert known_choice.recommendation_option_id
    alternative = {"label": "Lease from a local supplier", "rationale": "Avoid a long commitment for this pilot.",
                   "reference_ids": list(known_choice.reference_ids)}
    proposal = {**output(), "recommendation_option_id": None, "alternatives": [alternative]}
    from pydantic import ValidationError

    try:
        structured = ProviderOutput.model_validate(proposal)
    except ValidationError as error:
        if [(item["loc"], item["type"]) for item in error.errors()] == [(("alternatives",), "extra_forbidden")]:
            raise AuditBehaviorFailure("vision-gap-9", "The adviser cannot present an alternative without changing the frozen brief") from error
        raise
    validated = validate_output(structured, request)
    assert validated.model_dump()["alternatives"] == [alternative]
    assert validated.recommendation_option_id is None


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="vision-gap-11")
def test_vision_gap_11(capsys):
    from round_robin.ops import main

    try:
        assert main(["init-live", "--help"]) in {None, 0}
    except SystemExit as error:
        logs = capsys.readouterr()
        if error.code == 2 and "invalid choice: 'init-live'" in logs.err:
            raise AuditBehaviorFailure("vision-gap-11", "The operator CLI offers no live setup wizard") from error
        assert error.code == 0 and "init-live" in logs.out
