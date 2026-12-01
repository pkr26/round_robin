"""Carry forward the November 17 superseded-answer counterexample."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_evidence_regressions import complete_brief
from round_robin.orchestration.reporting import build_report
from round_robin.research.discussion import assessment_target, reduce_discussion
from round_robin.schemas.discussion import ScopedAssessment


def _publish_corrected_report(*, current_answer):
    at = datetime(2026, 11, 17, 19, tzinfo=timezone.utc)
    brief = complete_brief().model_dump(mode="json")
    brief["options"] = brief["options"][:2]
    brief["hard_requirements"] = [row for row in brief["hard_requirements"] if row["metric"] == "total_cost"]
    brief["deadline"] = None
    selected = brief["options"][0]["id"]
    evidence = {"id": "evidence_cost", "sha256": "a" * 64, "verification_status": "user_supplied"}
    for option in brief["options"]:
        for component in option["cost_components"]:
            component["source_ref"] = evidence["id"]
    run = SimpleNamespace(
        id="run_correction", owner_id="owner_test", created_at=at, event_sequence=0, input_snapshot=brief,
        configuration={"mode": "live", "resolved_brief": brief, "evidence_prepared": True},
    )
    run.configuration["evidence_assessments"] = [
        ScopedAssessment(
            id=f"assessment_{option['id']}", target_type="option_costs", option_id=option["id"],
            target_hash=assessment_target(run, "option_costs", option["id"]),
            reference_ids=[evidence["id"]], evidence_hashes={evidence["id"]: evidence["sha256"]},
            result="supported", attestation="I checked the synthetic quote and all supplied cost components.",
            actor_id=run.owner_id, run_id=run.id, recorded_at=at,
        ).model_dump(mode="json")
        for option in brief["options"]
    ]
    steps = []

    def record(identity, stage, provider, *, iteration=0, peer_ids=(), **output):
        step = SimpleNamespace(
            id=identity, run_id=run.id, stage=stage, provider=provider, stage_iteration=iteration,
            status="succeeded", error_code=None,
        )
        reduced, issues, _ = reduce_discussion(run, step, output, {evidence["id"], *peer_ids})
        step.result_json = {"output": reduced}
        run.configuration["discussion_issues"] = issues
        steps.append(step)

    def response(objection_id, disposition, text, *references):
        return {
            "objection_id": objection_id, "disposition": disposition, "response": text,
            "reference_ids": [evidence["id"], *references],
        }

    record("proposal_first", "proposal", "google", objections=[{
        "alias": "new_objection_1", "severity": "critical", "option_id": selected,
        "concern": "Verify that installation is included in the quoted total.",
        "reference_ids": [evidence["id"]],
    }])
    original_issue, = run.configuration["discussion_issues"]
    objection = original_issue["id"]
    record("proposal_second", "proposal", "anthropic")
    record("synthesis_first", "synthesis", "openai", summary="Installation is included.",
           recommendation_option_id=selected, objection_responses=[
               response(objection, "answered", "Installation is included in the quoted total."),
           ])
    record("audit_first", "audit", "anthropic", audit_passed=False,
           critical_defects=["The synthesis has not established that installation is included."])
    correction_issue = next(issue["id"] for issue in run.configuration["discussion_issues"] if issue["id"] != objection)
    replacement_responses = [response(correction_issue, "answered", "The previous installation statement is withdrawn.")]
    if current_answer:
        replacement_responses.append(response(objection, "answered", "The corrected itemization confirms installation."))
    run.configuration["stage_iteration"] = 1
    record("synthesis_current", "synthesis", "openai", iteration=1, recommendation_option_id=selected,
           summary="The corrected itemization confirms installation." if current_answer else "I withdraw the previous installation statement.",
           objection_responses=replacement_responses)
    record("audit_current", "audit", "anthropic", iteration=1, peer_ids=("synthesis_current",), audit_passed=True,
           objection_responses=[
               response(issue, "resolved", "Accepted on review of the current recommendation.", "synthesis_current")
               for issue in (objection, correction_issue)
           ])

    usage = {"simulated": False, "status": "reported", "actual_cost": "0", "conservative_exposure_usd": "0",
             "unknown_operation_ids": [], "request_count": len(steps)}
    return build_report(run, steps, status="completed", stop_reason="protocol_complete", report_id="report_correction",
                        version=1, usage=usage, evidence=[evidence], published_at=at)


@pytest.mark.parametrize("finding_id", ["claims-discussion-3"])
@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="claims-discussion-3")
def test_superseded_answer_cannot_certify_readiness(finding_id):
    control = _publish_corrected_report(current_answer=True)
    assert control["readiness"] == "ready_to_choose", "Current answers must be sufficient in the control"
    assert control["readiness_dimensions"]["material_objections_resolved"]

    report = _publish_corrected_report(current_answer=False)
    if report["recommendation"] is not None:
        assert report["recommendation"]["summary"] == "I withdraw the previous installation statement."
    objection = next(issue for issue in report["issues"] if issue["origin"] == "structured")
    assert objection["severity"] == "critical"
    if objection["status"] == "resolved" or report["readiness"] == "ready_to_choose":
        raise AuditBehaviorFailure(
            finding_id,
            f"The critical objection is {objection['status']} and the report is {report['readiness']}, "
            "although the current synthesis gives no answer."
        )
    assert objection["status"] in {"open", "answered_pending_review"}
