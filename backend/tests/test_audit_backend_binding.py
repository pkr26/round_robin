import json
from pathlib import Path
import shutil
import subprocess
import sys

from hypothesis import given, strategies as st
import pytest

from backend.tests.audit_register import (
    AuditBehaviorFailure,
    index_test_cases,
    require_backend_binding,
    require_backend_outcome,
)


IDS = ("synthetic-parent", "synthetic-child", "synthetic-closed")
TEST_FILE = "backend/tests/test_examples.py"
SELECTORS = {identity: f"{TEST_FILE}::test_example_{index}" for index, identity in enumerate(IDS)}
STATES = dict(zip(IDS, ("expected-failure", "expected-failure", "passing"), strict=True))


def _case(identity, selector=None):
    return {"id": identity, "verification": STATES[identity], "test": selector or SELECTORS[identity]}


def _marks(identity):
    if STATES[identity] == "passing":
        return [], [pytest.mark.audit_case(identity).mark]
    return [pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason=identity).mark], []


@given(
    order=st.permutations(IDS),
    finding=st.sampled_from(IDS),
    selector_owner=st.sampled_from(IDS),
    outcome_owner=st.sampled_from(IDS),
)
def test_a_backend_result_can_only_certify_the_case_that_owns_its_selector_and_outcome(
    order, finding, selector_owner, outcome_owner,
):
    # One nested check shares the register with two canonical rows. The evidence is
    # fixed independently of the register so edits cannot move ownership with a row.
    rows = {identity: _case(identity) for identity in order}
    rows[finding]["test"], rows[selector_owner]["test"] = rows[selector_owner]["test"], rows[finding]["test"]
    rows[IDS[0]]["checks"] = [rows[IDS[1]]]
    cases_by_selector = index_test_cases({"findings": [rows[key] for key in order if key != IDS[1]]})
    case = cases_by_selector[SELECTORS[selector_owner]]
    xfail_marks, audit_marks = _marks(selector_owner)
    if case["id"] != selector_owner:
        with pytest.raises(AssertionError, match=case["id"]):
            require_backend_binding(case, xfail_marks, audit_marks)
        return

    require_backend_binding(case, xfail_marks, audit_marks)
    xfail = xfail_marks[0] if xfail_marks else None
    normal_pass = STATES[outcome_owner] == "passing"
    outcome = {
        "phase": "call",
        "outcome": "passed" if normal_pass else "skipped",
        "exception": None if normal_pass else AuditBehaviorFailure(outcome_owner, "synthetic behavior"),
        "was_xfail": not normal_pass,
    }
    if outcome_owner == case["id"]:
        require_backend_outcome(case, xfail, **outcome)
    else:
        with pytest.raises(AssertionError, match=case["id"]):
            require_backend_outcome(case, xfail, **outcome)


@given(order=st.permutations(IDS), repeated=st.sampled_from(("test", "id")))
def test_case_bindings_reject_duplicate_selectors_or_ids_regardless_of_order(order, repeated):
    rows = {identity: _case(identity) for identity in order}
    rows[IDS[1]][repeated] = rows[IDS[2]][repeated]
    rows[IDS[0]]["checks"] = [rows[IDS[1]]]
    expected = "Duplicate audit test selector" if repeated == "test" else "Duplicate or invalid audit case ID"
    with pytest.raises(AssertionError, match=expected):
        index_test_cases({"findings": [rows[key] for key in order if key != IDS[1]]})


@pytest.fixture
def audit_pytest_workspace(tmp_path):
    test_dir = tmp_path / "backend/tests"
    test_dir.mkdir(parents=True)
    for file in ("audit_register.py", "conftest.py"):
        shutil.copyfile(Path(__file__).with_name(file), test_dir / file)
    (tmp_path / "pytest.ini").write_text("[pytest]\ntestpaths = backend/tests\n", encoding="utf-8")
    register_path = tmp_path / "docs/audits/2026-11-29/register.json"
    register_path.parent.mkdir(parents=True)
    register_path.write_text(json.dumps({"findings": [_case(IDS[0])]}), encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(("body", "diagnostic"), [
    ('raise AuditBehaviorFailure("synthetic-parent", "known result")', "1 xfailed"),
    ('raise AuditBehaviorFailure("synthetic-child", "wrong result")', "Expected the recorded behavior failure"),
    ('pytest.xfail("synthetic-parent")', "Expected the recorded behavior failure"),
    ('pytest.skip("does not execute the behavior")', "Expected the recorded behavior failure"),
    ('raise RuntimeError("unexpected setup problem")', "unexpected setup problem"),
    ("pass", "XPASS(strict)"),
])
def test_real_pytest_exit_status_reflects_the_bound_behavior(audit_pytest_workspace, body, diagnostic):
    (audit_pytest_workspace / TEST_FILE).write_text(
        "import pytest\n"
        "from backend.tests.audit_register import AuditBehaviorFailure\n"
        '@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="synthetic-parent")\n'
        "def test_example_0():\n"
        f"    {body}\n",
        encoding="utf-8",
    )
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-q"], cwd=audit_pytest_workspace,
        capture_output=True, text=True, timeout=15,
    )
    output = completed.stdout + completed.stderr
    assert (completed.returncode == 0) == (diagnostic == "1 xfailed"), output
    assert diagnostic in output


@pytest.mark.parametrize("deselect", [False, True])
def test_a_missing_case_fails_a_full_collection_even_without_an_inventory_test(audit_pytest_workspace, deselect):
    (audit_pytest_workspace / TEST_FILE).write_text(
        "def test_example_0(): pass\ndef test_unrelated(): pass\n" if deselect else "def test_unrelated(): pass\n",
        encoding="utf-8",
    )
    if deselect:
        (audit_pytest_workspace / "conftest.py").write_text(
            "def pytest_collection_modifyitems(items):\n"
            "    items[:] = [item for item in items if item.name != 'test_example_0']\n",
            encoding="utf-8",
        )
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-q"], cwd=audit_pytest_workspace,
        capture_output=True, text=True, timeout=15,
    )
    assert completed.returncode != 0
    assert "Registered backend tests were not collected" in completed.stderr
    assert SELECTORS[IDS[0]] in completed.stderr


def test_corrected_behavior_requires_coordinated_register_and_marker_transition(audit_pytest_workspace):
    test = audit_pytest_workspace / TEST_FILE
    test.write_text(
        "import pytest\nfrom backend.tests.audit_register import AuditBehaviorFailure\n"
        '@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="synthetic-parent")\n'
        "def test_example_0(): assert sorted([5, 2]) == [2, 5]\n",
        encoding="utf-8",
    )

    def run():
        completed = subprocess.run(
            [sys.executable, "-m", "pytest", "-q"], cwd=audit_pytest_workspace,
            capture_output=True, text=True, timeout=20,
        )
        return completed.returncode, completed.stdout + completed.stderr

    code, output = run()
    assert code != 0 and "XPASS(strict)" in output, output
    register = audit_pytest_workspace / "docs/audits/2026-11-29/register.json"
    data = json.loads(register.read_text())
    data["findings"][0]["verification"] = "passing"
    register.write_text(json.dumps(data))
    code, output = run()
    assert code != 0 and "Expected a normal pass: synthetic-parent" in output, output
    test.write_text(
        'import pytest\n@pytest.mark.audit_case("synthetic-parent")\n'
        "def test_example_0(): assert sorted([5, 2]) == [2, 5]\n",
        encoding="utf-8",
    )
    code, output = run()
    assert code == 0 and "1 passed" in output, output
