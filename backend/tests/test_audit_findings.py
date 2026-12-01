import json
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
AUDIT_REGISTER = ROOT / "docs/audits/2026-11-29/register.json"
SESSION_FINDINGS = ROOT / "docs/evidence/session-audit-2026-11-17/findings.json"
BASELINE_IDS = Path(__file__).with_name("audit_finding_ids.txt")
AWAITING_EVIDENCE = {"needs-port", "needs-reproduction", "requires-live-conformance"}
OWNER_SKIPPED = {"prompt-context-engineering-1"}
ALIASES = {
    "SESSION-E02": "claims-discussion-3",
    "SESSION-EVAL-01": "visual-api-views-3",
    "SESSION-EVAL-02": "visual-core-3",
}
CLOSED_BEFORE_REGISTER = {
    "SESSION-E01": "backend/tests/test_algorithm_evidence_fixes.py",
    "SESSION-E03": "backend/tests/test_mutation_report_issue_history.py",
}


@pytest.mark.audit_case("audit-history-trajectory-4")
def test_audit_history_trajectory_4():
    assert AUDIT_REGISTER.is_file(), "Current and carried-forward audit findings have no in-repo register"

    from backend.tests.audit_register import RETIRED, TESTED, cases, require_evidence_upgrade, require_retirement

    register = json.loads(AUDIT_REGISTER.read_text(encoding="utf-8"))
    rows = register["findings"]
    findings = {finding["id"]: finding for finding in rows}
    history = register["historical_findings"]
    baseline = set(BASELINE_IDS.read_text(encoding="utf-8").splitlines())
    assert len(baseline) == 369
    missing = baseline - findings.keys()
    assert not missing, f"The register lost November findings: {sorted(missing)}"
    assert "audit-history-trajectory-4" in findings
    assert all(finding["class"] for finding in rows)
    for case in cases(register):
        state = case["verification"]
        assert state in TESTED | AWAITING_EVIDENCE | RETIRED | {"evidence-upgrade"}
        if state == "evidence-upgrade":
            require_evidence_upgrade(case, findings)
        elif state in RETIRED:
            require_retirement(case, ROOT)
        elif state in TESTED:
            selector = case.get("test", "")
            path = (ROOT / selector.partition("::")[0]).resolve()
            assert path.is_relative_to(ROOT) and path.is_file(), f"Missing test for {case['id']}"
        else:
            assert "test" not in case, f"Unevidenced test claim for {case['id']}"
            if state == "needs-port":
                assert case["id"] in OWNER_SKIPPED, f"Confirmed finding lacks an executable port: {case['id']}"
            elif state == "needs-reproduction":
                assert case["severity"] == "low", f"Confirmed finding lacks reproduction evidence: {case['id']}"

    for archived in json.loads(SESSION_FINDINGS.read_text(encoding="utf-8")):
        identity = archived["id"]
        if identity in CLOSED_BEFORE_REGISTER:
            evidence = CLOSED_BEFORE_REGISTER[identity]
            assert history.get(identity) == {"status": "closed-before-register", "evidence": evidence}
            assert (ROOT / evidence).is_file()
            continue
        canonical = ALIASES.get(identity, identity)
        mapping = {"current_id": canonical}
        case = findings[canonical]
        if identity == "SESSION-EVAL-02":
            mapping["check_id"] = identity
            case, = (check for check in case["checks"] if check["id"] == identity)
        assert history.get(identity) == mapping, f"Lost historical mapping for {identity}"
        assert case["verification"] in TESTED | RETIRED, f"Missing test or disposition for {identity}"


@pytest.mark.parametrize("selector", [
    "README.md::imaginary", "backend/tests/../../README.md::imaginary", "backend/tests/archive.txt::imaginary",
    "frontend/components/view.test.tsx::imaginary", "frontend/tests/view.tsx::imaginary", "frontend/tests/view.test.tsx",
])
def test_register_rejects_selectors_the_backend_and_frontend_runners_cannot_execute(selector):
    from backend.tests.audit_register import test_runner

    with pytest.raises(AssertionError, match="test runner|test selector"):
        test_runner(selector)


@pytest.mark.parametrize("phase, options, scoped", [
    ("setup", {}, True), ("teardown", {}, True), ("call", {"run": False}, True),
    ("call", {"condition": False}, True), ("call", {}, False),
])
def test_register_rejects_expected_failures_without_the_recorded_test_body_outcome(phase, options, scoped):
    from backend.tests.audit_register import AuditBehaviorFailure, require_backend_outcome

    case = {"id": "synthetic-offline-finding", "verification": "expected-failure"}
    mark = pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason=case["id"], **options).mark
    observed = AuditBehaviorFailure(case["id"], "known behavior") if scoped else AssertionError()
    with pytest.raises(AssertionError, match=case["id"]):
        require_backend_outcome(case, mark, phase=phase, outcome="skipped", exception=observed, was_xfail=True)


def test_retired_findings_keep_their_ids_and_require_evidence_without_a_legacy_test(tmp_path):
    from backend.tests.audit_register import cases, require_retirement

    finding = {"id": "historical-id", "verification": "removed-with-subsystem", "evidence": "docs/audits/removal.md"}
    assert list(cases({"findings": [finding]}))[0]["id"] == "historical-id"
    with pytest.raises(AssertionError, match="Missing retirement evidence"):
        require_retirement(finding, tmp_path)
    evidence = tmp_path / finding["evidence"]
    evidence.parent.mkdir(parents=True)
    evidence.write_text("The subsystem was archived and its retired test was removed.\n", encoding="utf-8")
    require_retirement(finding, tmp_path)
    with pytest.raises(AssertionError, match="still claims a test"):
        require_retirement({**finding, "test": "backend/tests/obsolete.py::test_old"}, tmp_path)


@pytest.mark.parametrize("targets", [[], ["absent"], ["upgrade"], ["root", "root"], ["pending"]])
def test_evidence_upgrades_require_distinct_canonical_checks(targets):
    from backend.tests.audit_register import require_evidence_upgrade

    upgrade = {"id": "upgrade", "verification": "evidence-upgrade", "related_findings": targets}
    findings = {
        "upgrade": upgrade,
        "root": {"verification": "expected-failure"},
        "pending": {"verification": "needs-reproduction"},
    }
    with pytest.raises(AssertionError):
        require_evidence_upgrade(upgrade, findings)
    require_evidence_upgrade({**upgrade, "related_findings": ["root"]}, findings)


def test_retirement_evidence_resolves_inside_the_audit_directory(tmp_path):
    from backend.tests.audit_register import require_retirement

    audit = tmp_path / "docs/audits"
    audit.mkdir(parents=True)
    outside = tmp_path / "unbound-document.md"
    outside.write_text("An unrelated document")
    evidence = audit / "disposition.md"
    evidence.symlink_to(outside)
    finding = {"id": "outside-disposition", "verification": "not-reproducible", "evidence": "docs/audits/disposition.md"}
    with pytest.raises(AssertionError, match="leaves the audit directory"):
        require_retirement(finding, tmp_path)
    evidence.unlink()
    (audit / "accepted.md").write_text("Synthetic accepted audit disposition")
    evidence.symlink_to(audit / "accepted.md")
    require_retirement(finding, tmp_path)
