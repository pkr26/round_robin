from decimal import Decimal
import json
from pathlib import Path
import re
from subprocess import CompletedProcess
import sys

import pytest
from sqlalchemy import select

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_orchestration import drain, factory, seed
from round_robin.database.models import ReportVersion
from round_robin.fixtures import sample_brief, sample_report
from scripts import verify


ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="sample-fixtures-ui-3")
def test_sample_fixtures_ui_3_same_brief_produces_the_displayed_decision(factory):
    brief = sample_brief()
    sample = sample_report(brief, scenario_id="base12")
    run_id = seed(factory, brief=brief)
    drain(factory)
    with factory() as session:
        stored = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id))
        assert stored is not None
        report = stored.content

    assert report["simulated"] and report["usage"]["actual_cost"] == "0"
    sample_rows = {row.option_id: row.total for row in sample.comparison}
    real_rows = {row["option_id"]: row["total"] for row in report["comparison"]}
    assert set(real_rows) == set(sample_rows)
    sample_choice = sample.recommendation.option_id if sample.recommendation else None
    real_choice = (report["recommendation"] or {}).get("option_id")
    if (real_rows, report["readiness"], real_choice) != (sample_rows, sample.readiness, sample_choice):
        raise AuditBehaviorFailure(
            "sample-fixtures-ui-3", "The saved sample advertises a different decision for the same simulated brief",
        )


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="sample-fixtures-ui-6")
def test_sample_fixtures_ui_6_updates_cost_choice_after_a_fixture_quote_changes():
    brief = sample_brief()
    original = sample_report(brief, scenario_id="base12")
    assert original.recommendation is not None and original.recommendation.option_id == "option_a"
    first = brief.options[0]
    first.cost_components = [
        component.model_copy(update={"amount": "1300"}) if component.kind == "upfront" else component
        for component in first.cost_components
    ]
    changed = sample_report(brief, scenario_id="base12")
    complete = {row.option_id: Decimal(row.total) for row in changed.comparison if row.role == "candidate" and row.total}
    assert complete == {"option_a": Decimal("1900"), "option_b": Decimal("1840")}
    if changed.recommendation is None or changed.recommendation.option_id != min(complete, key=complete.__getitem__):
        raise AuditBehaviorFailure("sample-fixtures-ui-6", "The sample keeps recommending the previous cost leader")


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="frontend-tests-9")
def test_frontend_tests_9_offline_verification_runs_the_frontend_suite(monkeypatch, tmp_path):
    output = tmp_path / "offline.json"
    commands = []

    def execute(command, **kwargs):
        commands.append(command)
        assert kwargs["env"]["ROUND_ROBIN_EXECUTION_MODE"] == "simulated"
        assert kwargs["env"]["ROUND_ROBIN_PAID_ACCESS"] == "0"
        return CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(sys, "argv", ["verify.py", "--output", str(output)])
    monkeypatch.setattr(verify.subprocess, "run", execute)
    assert verify.main() == 0
    record = json.loads(output.read_text(encoding="utf-8"))
    assert record["all_checks_passed"] and not record["service_profile"]
    assert any("pytest" in command for command in commands)
    frontend_tests = any(
        command[:4] == ["pnpm", "--filter", "@round-robin/web", "test"]
        or command[:2] == ["node", "scripts/verify_frontend.mjs"]
        for command in commands
    )
    if not frontend_tests:
        raise AuditBehaviorFailure("frontend-tests-9", "Offline verification completes without running frontend tests")


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="e2e-tests-7")
def test_e2e_tests_7_accepted_decision_remediations_supply_checkout_evidence():
    doc = ROOT / "docs" / "APPLICATION_REMEDIATION.md"
    accepted = {}
    for line in doc.read_text(encoding="utf-8").splitlines():
        row = re.match(r"^\| ([123]) \| .*? \| Accepted \| (.*)$", line)
        if row:
            accepted[row[1]] = re.findall(r"\]\(([^)]+)\)", row[2])
    assert set(accepted) == {"1", "2", "3"}
    assert all(accepted.values()), "Each accepted row should identify its evidence"
    unavailable = []
    for targets in accepted.values():
        for target in targets:
            linked = (doc.parent / target).resolve()
            if not linked.is_relative_to(ROOT) or ".local" in linked.relative_to(ROOT).parts or not linked.is_file():
                unavailable.append(target)
    if unavailable:
        raise AuditBehaviorFailure("e2e-tests-7", f"The accepted decision evidence is outside a clean checkout: {unavailable}")
