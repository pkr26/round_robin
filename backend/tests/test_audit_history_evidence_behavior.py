"""Offline meeting evidence and checks on the active remediation workflow."""

from decimal import Decimal
import json
from pathlib import Path
import re

import pytest
from sqlalchemy import select

from backend.tests.audit_register import AuditBehaviorFailure, ROOT
from backend.tests.test_orchestration import drain, factory, seed
from round_robin.database.models import ReportVersion, Run, Step
from round_robin.fixtures import sample_brief
from round_robin.schemas.runtime import RuntimeDecisionReport


AUDIT_DOCS = ROOT / "docs/audits/2026-11-29"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="audit-history-trajectory-1")
def test_audit_history_trajectory_1(factory):
    archive = ROOT / "docs/evidence"
    first_record = json.loads((archive / "offline-checks.json").read_text(encoding="utf-8"))
    last_record = json.loads((archive / "2026-11-27-verification.json").read_text(encoding="utf-8"))
    assert first_record["live_provider_calls"] == last_record["verification"]["provider_calls"] == 0
    assert "133 passed" in first_record["checks"][0]["output"]
    assert "4696 passed" in last_record["verification"]["commands_reached_in_service_verifier"][0]["test_summary"][0]

    brief = sample_brief()
    run_ids = [
        seed(factory, brief=brief, suffix="simulation_sample"),
        seed(factory, brief=brief.model_copy(update={"horizon_months": 24}), suffix="simulation_24_months"),
    ]
    drain(factory)
    indistinguishable = []
    for run_id in run_ids:
        with factory() as session:
            run = session.get(Run, run_id)
            steps = list(session.scalars(select(Step).where(Step.run_id == run_id)))
            saved = session.scalar(
                select(ReportVersion).where(ReportVersion.run_id == run_id).order_by(ReportVersion.version.desc())
            )
        assert run.status == "completed" and saved is not None
        report = RuntimeDecisionReport.model_validate(saved.content)
        assert report.usage.simulated and Decimal(report.usage.actual_cost) == 0
        proposals = [step for step in steps if step.stage == "proposal"]
        assert {step.provider for step in proposals} == {"openai", "anthropic", "google"}
        assert all(step.status == "succeeded" and step.result_json["simulated"] for step in proposals)
        audits = [step for step in steps if step.stage == "audit" and step.status == "succeeded"]
        assert audits and all(step.result_json["simulated"] for step in audits)
        outputs = {json.dumps(step.result_json["output"], sort_keys=True) for step in proposals}
        if (len(outputs) == 1 and len(audits) == 1
                and audits[0].result_json["output"]["audit_passed"] is True
                and not any(step.stage_iteration > 0 for step in steps)):
            indistinguishable.append(run_id)
    if indistinguishable == run_ids:
        raise AuditBehaviorFailure(
            "audit-history-trajectory-1",
            "Both default meetings produce identical simulated proposals and a single passing audit without a correction",
        )
    assert not indistinguishable


@pytest.mark.audit_case("audit-history-trajectory-6")
def test_audit_history_trajectory_6():
    report = (AUDIT_DOCS / "REPORT.md").read_text(encoding="utf-8")
    findings = report.split("### 5.1 Critical (2)", maxsplit=1)[1].split("\n### ", maxsplit=1)[0]
    # The latest audit counts a missing capability under the owner vision.
    assert re.search(r"(?m)^\d+\. \*\*.*\bvision-gap-1\b", findings)
    assert "there is no debate in production" in findings
    assert "Different perspectives" in report

    plan = (AUDIT_DOCS / "IMPROVEMENT_PLAN.md").read_text(encoding="utf-8")
    gated_work = plan.split("### Phase 5: Grow", maxsplit=1)[1].split("\n---", maxsplit=1)[0]
    assert re.search(r"(?m)^- \*\*Visual\*\*.*once its demand gate is met", gated_work)


@pytest.mark.audit_case("audit-history-trajectory-11")
def test_audit_history_trajectory_11():
    archive = ROOT / "docs/APPLICATION_REMEDIATION.md"
    remediation = archive.read_text(encoding="utf-8")
    navigation = remediation.split("\n| # |", maxsplit=1)[0]
    queue = re.search(r"\[findings register\]\(([^)]+)\).*current work queue", navigation, flags=re.DOTALL)
    assert queue and (archive.parent / Path(queue[1])).resolve() == AUDIT_DOCS / "REGISTER.md"
    assert "consented owner sessions" in remediation and "independently graded provider trials" in remediation
    assert (AUDIT_DOCS / "REGISTER.md").is_file()

    plan = (AUDIT_DOCS / "IMPROVEMENT_PLAN.md").read_text(encoding="utf-8")
    roadmap = plan.split("## 6. Staged roadmap", maxsplit=1)[1].split("\n## ", maxsplit=1)[0]
    assert roadmap.index("Ten real meetings on the owner's own decisions") < roadmap.index("### Phase 1:")
    benchmark = roadmap.index("a usability benchmark with 8–10 participants")
    consented_pilot = roadmap.index("**A hosted pilot**")
    assert roadmap.index("### Phase 4:") < benchmark < roadmap.index("### Phase 5:") < consented_pilot
