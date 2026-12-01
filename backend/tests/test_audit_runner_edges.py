"""Audit evidence across fixture phases, inherited marks and retirement links."""
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from backend.tests.audit_register import require_retirement
from scripts.coverage_gate import input_files


ROOT = Path(__file__).resolve().parents[2]


def execute(tmp_path, source, *, state="expected-failure", identity="edge-explicit", suffix=""):
    directory = tmp_path / "backend/tests"
    directory.mkdir(parents=True)
    for name in ("audit_register.py", "conftest.py"):
        shutil.copyfile(ROOT / "backend/tests" / name, directory / name)
    (tmp_path / "pytest.ini").write_text("[pytest]\ntestpaths=backend/tests\npythonpath=.\n")
    register = tmp_path / "docs/audits/2026-11-29/register.json"
    register.parent.mkdir(parents=True)
    register.write_text(json.dumps({"findings": [{"id": identity, "verification": state,
        "test": "backend/tests/test_edges.py::TestFlow::test_observed" + suffix}]}))
    (directory / "test_edges.py").write_text(source)
    completed = subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=tmp_path,
        capture_output=True, text=True, timeout=30)
    return completed.returncode, completed.stdout + completed.stderr


BASE = "import pytest\nfrom backend.tests.audit_register import AuditBehaviorFailure\n"
MARK = '@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="edge-explicit")\n'


@pytest.mark.parametrize("fixture_phase", ["setup", "teardown"])
def test_scoped_exception_in_fixture_does_not_replace_behavior_observation(tmp_path, fixture_phase):
    fixture = ("    raise AuditBehaviorFailure('edge-explicit', 'fixture failed first')\n    yield\n"
        if fixture_phase == "setup" else "    yield\n    raise AuditBehaviorFailure('edge-explicit', 'fixture failed last')\n")
    source = BASE + "@pytest.fixture(autouse=True)\ndef injected():\n" + fixture
    source += MARK + "class TestFlow:\n    def test_observed(self):\n        raise AuditBehaviorFailure('edge-explicit', 'observed body')\n"
    code, output = execute(tmp_path, source)
    assert code != 0, output
    assert "Registered test did not reach its test body" in output, output


def test_passing_class_skipped_during_fixture_setup_is_not_certified(tmp_path):
    source = BASE + "@pytest.fixture(autouse=True)\ndef unavailable():\n    pytest.skip('fixture unavailable')\n"
    source += '@pytest.mark.audit_case("edge-explicit")\nclass TestFlow:\n    def test_observed(self):\n        assert True\n'
    code, output = execute(tmp_path, source, state="passing")
    assert code != 0, output
    assert "Registered test did not reach its test body" in output, output


def test_parent_marker_cannot_hide_registered_parameter_disappearance(tmp_path):
    source = BASE + MARK + "class TestFlow:\n    @pytest.mark.parametrize('value', ['present'])\n    def test_observed(self, value):\n        raise AuditBehaviorFailure('edge-explicit', value)\n"
    code, output = execute(tmp_path, source, suffix="[removed]")
    assert code != 0, output
    assert "Registered backend tests were not collected" in output and "[removed]" in output, output


def test_inherited_skip_with_scoped_xfail_is_rejected(tmp_path):
    source = BASE + "pytestmark = pytest.mark.skip(reason='module disabled')\n" + MARK
    source += "class TestFlow:\n    def test_observed(self):\n        raise AuditBehaviorFailure('edge-explicit', 'not reached')\n"
    code, output = execute(tmp_path, source)
    assert code != 0, output
    assert "Registered test did not reach its test body" in output, output


def test_resolution_link_retarget_and_cache_named_documents_change_inventory(tmp_path):
    audit = tmp_path / "docs/audits/deep/.pytest_cache"
    audit.mkdir(parents=True)
    one, two = audit / "accepted-one.pyo", audit / "accepted-two.pyo"
    one.write_bytes(b"independent resolution one")
    two.write_bytes(b"independent resolution two")
    link = audit / "current"
    link.symlink_to(one.name)
    row = {"id": "edge-retired", "verification": "superseded-by-redesign",
        "evidence": "docs/audits/deep/.pytest_cache/current"}
    require_retirement(row, tmp_path)
    first = input_files(tmp_path)
    assert row["evidence"] in first
    assert "docs/audits/deep/.pytest_cache/accepted-one.pyo" in first
    link.unlink()
    link.symlink_to(two.name)
    require_retirement(row, tmp_path)
    assert first != input_files(tmp_path)
    link.unlink()
    link.symlink_to("missing.pyo")
    with pytest.raises(AssertionError, match="Missing retirement evidence"):
        require_retirement(row, tmp_path)
    assert row["evidence"] not in input_files(tmp_path)
