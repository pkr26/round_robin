from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
AUDIT_REGISTER = ROOT / "docs/audits/2026-11-29/register.json"
TESTED = {"expected-failure", "passing"}
RETIRED = {"not-reproducible", "superseded-by-redesign", "removed-with-subsystem"}


class AuditBehaviorFailure(AssertionError):
    """The test observed its registered failure scenario."""

    def __init__(self, case_id: str, message: str):
        super().__init__(f"{case_id}: {message}")
        self.case_id = case_id


def cases(register):
    for finding in register["findings"]:
        yield finding
        yield from finding.get("checks", ())


def test_runner(selector):
    assert isinstance(selector, str), f"Invalid test selector {selector!r}"
    path, delimiter, name = selector.partition("::")
    parts = Path(path).parts
    assert delimiter and name and Path(path).as_posix() == path, f"Invalid test selector {selector}"
    assert len(parts) >= 3 and ".." not in parts, f"Invalid test selector {selector}"
    if parts[:2] == ("backend", "tests") and path.endswith(".py"):
        return "backend"
    if parts[:2] == ("frontend", "tests") and path.endswith((".test.ts", ".test.tsx")):
        return "frontend"
    raise AssertionError(f"Unsupported test runner for {selector}")


def index_test_cases(register):
    identities = set()
    indexed = {}
    for case in cases(register):
        identity = case["id"]
        assert isinstance(identity, str) and identity and identity not in identities, f"Duplicate or invalid audit case ID: {identity}"
        identities.add(identity)
        if case["verification"] in TESTED:
            selector = case["test"]
            test_runner(selector)
            assert selector not in indexed, f"Duplicate audit test selector: {selector}"
            indexed[selector] = case
    return indexed


def require_retirement(finding, root):
    evidence = Path(finding.get("evidence", ""))
    assert evidence.parts[:2] == ("docs", "audits") and ".." not in evidence.parts
    assert (root / evidence).resolve().is_relative_to(root.resolve() / "docs/audits"), f"Retirement evidence leaves the audit directory: {finding['id']}"
    assert (root / evidence).is_file(), f"Missing retirement evidence for {finding['id']}"
    assert "test" not in finding, f"Retired finding still claims a test: {finding['id']}"


def require_evidence_upgrade(finding, findings):
    targets = finding.get("related_findings")
    assert isinstance(targets, list) and targets and all(isinstance(target, str) for target in targets)
    assert len(set(targets)) == len(targets), f"Duplicate evidence links: {finding['id']}"
    assert "test" not in finding, f"Evidence upgrade claims a separate test: {finding['id']}"
    for target in targets:
        assert target != finding["id"] and target in findings, f"Missing evidence target: {target}"
        assert findings[target]["verification"] in TESTED | RETIRED, f"Evidence target lacks a check or disposition: {target}"


def require_backend_binding(case, xfail_marks, audit_marks):
    identity = case["id"]
    if case["verification"] == "passing":
        assert not xfail_marks, f"Expected a normal pass: {identity}"
        assert len(audit_marks) == 1, f"Expected exactly one audit_case marker: {identity}"
        mark = audit_marks[0]
        assert mark.args == (identity,) and not mark.kwargs, f"Expected audit_case marker for {identity}"
        return

    assert not audit_marks, f"Expected only the registered xfail marker: {identity}"
    assert len(xfail_marks) == 1, f"Expected exactly one xfail marker: {identity}"
    require_backend_xfail(identity, xfail_marks[0])


def require_backend_xfail(identity, mark):
    assert mark is not None and not mark.args and "condition" not in mark.kwargs, f"Expected unconditional xfail: {identity}"
    assert mark.kwargs.get("strict") is True and mark.kwargs.get("run", True) is True, f"Expected executable strict xfail: {identity}"
    assert mark.kwargs.get("reason") == identity, f"Expected the xfail marker to name {identity}"
    assert mark.kwargs.get("raises") is AuditBehaviorFailure, f"Expected a scoped audit failure for {identity}"


def require_backend_outcome(case, mark, *, phase, outcome, exception, was_xfail):
    identity = case["id"]
    assert phase == "call", f"Registered test did not reach its test body: {identity}"
    if case["verification"] == "passing":
        assert outcome == "passed" and not was_xfail and mark is None, f"Expected a normal pass: {identity}"
        return

    require_backend_xfail(identity, mark)
    observed = isinstance(exception, AuditBehaviorFailure) and exception.case_id == identity
    assert outcome == "skipped" and was_xfail and observed, f"Expected the recorded behavior failure: {identity}"
