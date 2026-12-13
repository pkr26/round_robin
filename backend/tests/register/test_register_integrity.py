"""The executable audit register and its fail-closed pytest binding.

audit-history-trajectory-4: findings were lost between audit cycles because no
register existed and archived probes ran outside pytest. These tests keep the
register complete and prove that its binding to the suite fails closed.

Schema version 2 (x-audit-history-trajectory-4-protocol) adds the legacy checks
of superseded entries, the closure mapping for deleted code, item ownership and
three sections that are never counted as findings: milestones, re-enable gates
and live checks. The meta-tests at the end prove those rules, each in its own
small pytest project.
"""

from __future__ import annotations

from collections import Counter
import hashlib
import itertools
import json
from pathlib import Path
import re
import subprocess
import sys
import textwrap

from hypothesis import given, settings, strategies as st
import pytest

import audit_register
from audit_register import REGISTER_PATH, ROOT, assert_corrected, finding


PLAN = ROOT / "docs" / "audits" / "2026-11-29" / "IMPROVEMENT_PLAN.md"
RULES = ROOT / "docs" / "audits" / "2026-11-29" / "REGISTER.md"
SESSION_ARCHIVE = ROOT / "docs" / "evidence" / "session-audit-2026-11-17"
REMEDIATION = ROOT / "docs" / "APPLICATION_REMEDIATION.md"
VITEST_CONFIG = ROOT / "frontend" / "vitest.config.mts"
# sha256 of the 362 audit-kit finding ids, sorted and newline-joined. A lost,
# renamed or invented 2026-11-29 id changes it.
AUDIT_IDS_SHA256 = "989faea4ed06df8109d50b180e1b94d95af441ef5653a7afdb96a18931efa537"
# The same digest over the 185 kit ids that the audit merged into another finding.
MERGED_IDS_SHA256 = "81e7d95faf5c30d38d2adedc9d8e3f2dcdfd8e0ed4b89f83dc9dde10f80dad4f"
AUDIT_SEVERITIES = {"critical": 3, "high": 54, "medium": 184, "low": 121}
OPEN_SESSION_IDS = {"SESSION-UI01", "SESSION-UI02", "SESSION-TOOL01", "SESSION-RUNTIME-01",
                    "SESSION-RUNTIME-02", "SESSION-RUNTIME-03", "SESSION-EVAL-03"}
TOTAL = 369
EXECUTABLE_DEFAULT = {"critical", "high"}


def load():
    return audit_register.load_register()


def plan_fix_orders() -> dict[str, int]:
    """Parse the fix order table of IMPROVEMENT_PLAN section 7.4."""
    section = PLAN.read_text(encoding="utf-8").split("### 7.4 ", 1)[1].split("\n### ", 1)[0]
    orders: dict[str, int] = {}
    for line in section.splitlines():
        row = re.match(r"^\| (\d+) \| ([^|]+) \|", line)
        if row:
            for identity in re.findall(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*-\d+", row.group(2)):
                assert identity not in orders, f"{identity} appears twice in IMPROVEMENT_PLAN 7.4"
                orders[identity] = int(row.group(1))
    return orders


def needs_executable_check(entry: dict) -> bool:
    return entry["severity"] in EXECUTABLE_DEFAULT or entry["id"] in OPEN_SESSION_IDS


def session_history(data: dict) -> dict[str, dict]:
    return {item["id"]: item for item in data["history"]["session-audit-2026-11-17"]}


def unresolved_history(data: dict) -> list[str]:
    entries = {entry["id"]: entry for entry in data["entries"]}
    problems = []
    for identity, item in session_history(data).items():
        resolution, target = item.get("resolution"), item.get("entry")
        if not item.get("evidence"):
            problems.append(f"{identity}: no evidence")
        if resolution == "registered" and not (target == identity and entries.get(identity, {}).get("source") == "session-audit-2026-11-17"):
            problems.append(f"{identity}: registered but has no entry of its own")
        elif resolution == "duplicate" and not (target in entries and entries[target]["source"] == "audit-2026-11-29"):
            problems.append(f"{identity}: duplicate of a missing 2026-11-29 entry {target!r}")
        elif resolution == "not-reproducible" and target is not None:
            problems.append(f"{identity}: a not-reproducible item cannot point at an entry")
        elif resolution not in {"registered", "duplicate", "not-reproducible"}:
            problems.append(f"{identity}: unknown resolution {resolution!r}")
    return problems


def unresolved_merged(data: dict) -> list[str]:
    """Every audit id merged as a duplicate resolves to exactly one 2026-11-29 entry."""
    entries = {entry["id"]: entry for entry in data["entries"]}
    merged = data["history"]["audit-2026-11-29-merged"]
    problems = [f"{item['id']}: merged into a missing entry {item['entry']!r}" for item in merged
                if entries.get(item["entry"], {}).get("source") != "audit-2026-11-29"]
    identities = [item["id"] for item in merged]
    if len(identities) != len(set(identities)):
        problems.append("a merged id appears twice")
    problems += [f"{identity}: a merged id is also an entry id" for identity in set(identities) & set(entries)]
    if hashlib.sha256("\n".join(sorted(identities)).encode()).hexdigest() != MERGED_IDS_SHA256:
        problems.append("the merged ids are not exactly the 185 the audit merged")
    return problems


def remediation_rows() -> dict[int, tuple[str, str]]:
    """The 24 rows of docs/APPLICATION_REMEDIATION.md: number -> (title, status)."""
    text = REMEDIATION.read_text(encoding="utf-8")
    return {int(row.group(1)): (row.group(2).strip(), row.group(3).strip())
            for row in re.finditer(r"^\| (\d+) \| ([^|]+) \| ([^|]+) \|", text, re.MULTILINE)}


def uncarried_november_27(data: dict) -> list[str]:
    """Every November-27 item is carried by at least one register entry whose audit record names it."""
    entries = {entry["id"]: entry for entry in data["entries"]}
    rows = remediation_rows()
    items = data["history"]["audit-2026-11-27"]
    problems = []
    if [item["id"] for item in items] != [f"Nov-27 #{number}" for number in range(1, 25)] or sorted(rows) != list(range(1, 25)):
        problems.append("the map must list Nov-27 #1 to #24 in order, matching docs/APPLICATION_REMEDIATION.md")
    for number, item in enumerate(items, start=1):
        if (item.get("title"), item.get("remediation_status")) != rows.get(number):
            problems.append(f"{item['id']}: title or status differs from docs/APPLICATION_REMEDIATION.md")
        if not item.get("entries"):
            problems.append(f"{item['id']}: no register entry carries it")
        for link in item.get("entries", []):
            if entries.get(link["entry"], {}).get("source") != "audit-2026-11-29":
                problems.append(f"{item['id']}: links a missing entry {link['entry']!r}")
            if f"#{number}" not in link.get("relation", ""):
                problems.append(f"{item['id']}: the link to {link['entry']} does not quote the audit's reference to it")
    return problems


@finding("audit-history-trajectory-4")
def test_every_finding_is_registered_with_an_executable_check(request):
    """The corrected process: one register every cycle starts from, bound to the suite."""
    assert_corrected(REGISTER_PATH.is_file(), "No audit-finding register exists in the repository")
    data = load()
    entries = {entry["id"]: entry for entry in data["entries"]}
    audit_ids = sorted(identity for identity, entry in entries.items() if entry["source"] == "audit-2026-11-29")
    assert_corrected(hashlib.sha256("\n".join(audit_ids).encode()).hexdigest() == AUDIT_IDS_SHA256,
                     "The register does not hold exactly the 362 findings of the 2026-11-29 audit")
    assert_corrected({identity for identity, entry in entries.items() if entry["source"] == "session-audit-2026-11-17"} == OPEN_SESSION_IDS,
                     "The still-open November-17 session-audit findings are not tracked")
    assert_corrected(set(session_history(data)) == {item["id"] for item in json.loads((SESSION_ARCHIVE / "findings.json").read_text())}
                     and not unresolved_history(data), "Some November-17 finding id does not resolve")
    assert_corrected(not unresolved_merged(data), "Some audit id that was merged as a duplicate does not resolve to its register entry")
    assert_corrected(not uncarried_november_27(data), "Some November-27 audit item is not carried by any register entry")
    untested = sorted(identity for identity, entry in entries.items()
                      if needs_executable_check(entry) and entry["status"] in audit_register.OPEN_STATUSES and entry["test"] is None)
    assert_corrected(not untested, f"Critical, high and open November-17 findings lack an executable check: {untested}")
    assert_corrected(request.config.pluginmanager.get_plugin(audit_register.PLUGIN_NAME) is not None,
                     "The register is not bound to pytest, so its probes cannot fail the suite")
    testpaths = [ROOT / path for path in request.config.getini("testpaths")]
    assert_corrected(any(path == ROOT / "backend/tests" or path in Path(__file__).parents for path in testpaths),
                     "The registered checks sit outside the standard pytest testpaths")


def test_register_holds_every_finding_exactly_once():
    data = load()
    ids = [entry["id"] for entry in data["entries"]]
    assert len(ids) == len(set(ids)) == TOTAL
    audit = [entry for entry in data["entries"] if entry["source"] == "audit-2026-11-29"]
    assert hashlib.sha256("\n".join(sorted(entry["id"] for entry in audit)).encode()).hexdigest() == AUDIT_IDS_SHA256
    assert Counter(entry["severity"] for entry in audit) == AUDIT_SEVERITIES
    assert data["sources"]["audit-2026-11-29"]["findings"] == len(audit) == 362
    session = [entry for entry in data["entries"] if entry["source"] == "session-audit-2026-11-17"]
    assert {entry["id"] for entry in session} == OPEN_SESSION_IDS
    assert Counter(entry["severity"] for entry in session) == {"high": 1, "medium": 6}
    assert {entry["source"] for entry in data["entries"]} == set(data["sources"])
    assert Counter(entry["severity"] for entry in data["entries"]) == {"critical": 3, "high": 55, "medium": 190, "low": 121}


def test_fix_order_matches_improvement_plan_7_4_in_both_directions():
    data = load()
    registered = {entry["id"]: entry["fix_order"] for entry in data["entries"] if entry["fix_order"] is not None}
    planned = plan_fix_orders()
    assert len(planned) == 30 and sorted(set(planned.values())) == list(range(1, 26))
    assert registered == planned


def test_every_november_17_id_resolves():
    data = load()
    archived = {item["id"]: item for item in json.loads((SESSION_ARCHIVE / "findings.json").read_text())}
    history = session_history(data)
    assert set(history) == set(archived) and len(history) == 12
    assert unresolved_history(data) == []
    assert Counter(item["resolution"] for item in history.values()) == {"registered": 7, "duplicate": 3, "not-reproducible": 2}
    assert {identity for identity, item in history.items() if item["resolution"] == "registered"} == OPEN_SESSION_IDS
    assert data["sources"]["session-audit-2026-11-17"]["findings"] == len(archived)


def test_every_merged_audit_id_resolves_to_its_entry():
    data = load()
    assert unresolved_merged(data) == []
    merged = data["history"]["audit-2026-11-29-merged"]
    assert len(merged) == data["sources"]["audit-2026-11-29"]["merged_duplicates"] == 185
    # IMPROVEMENT_PLAN names two merged ids; both resolve.
    resolved = {item["id"]: item["entry"] for item in merged}
    assert resolved["deliberation-science-6"] == "experiments-evaluation-stats-1"
    assert resolved["e2e-dynamic-run-11"] == "exports-read-adapters-5"


def test_every_november_27_item_is_carried_by_an_entry():
    data = load()
    assert uncarried_november_27(data) == []
    # The map is history: 88 links from 81 entries, taken from the audit kit's prior_audit_ref records.
    links = [link["entry"] for item in data["history"]["audit-2026-11-27"] for link in item["entries"]]
    assert len(links) == 88 and len(set(links)) == 81


def test_status_rules_hold_for_every_entry():
    data = load()
    assert audit_register.structural_problems(data) == []
    problems = []
    for entry in data["entries"]:
        identity, status = entry["id"], entry["status"]
        if status == "needs-reproduction" and entry["audit_status"] != "unverified-low":
            problems.append(f"{identity}: only unverified lows may need reproduction")
        if entry["audit_status"] == "unverified-low" and status in {"needs-port", "expected-failure", "requires-live-conformance"} and not entry["notes"]:
            problems.append(f"{identity}: an unverified low leaves needs-reproduction only with a reproduction note")
        if needs_executable_check(entry) and status in {"needs-port", "needs-reproduction"}:
            problems.append(f"{identity}: critical, high and open November-17 findings must have an executable check")
        if entry["source"] == "audit-2026-11-29" and not all(path.startswith("probes/") for path in entry["probes"]):
            problems.append(f"{identity}: kit probe paths are relative to the kit and start with probes/")
        if entry["source"] == "session-audit-2026-11-17" and not all((ROOT / path).is_file() and path.startswith("docs/evidence/session-audit-2026-11-17/") for path in entry["probes"]):
            problems.append(f"{identity}: November-17 probes live in the repository archive")
    assert problems == []
    assert RULES.is_file()
    rules = RULES.read_text(encoding="utf-8")
    for status in audit_register.STATUSES:
        assert f"`{status}`" in rules, f"REGISTER.md must define {status}"
    fields = rules.split("## What an entry holds", 1)[1].split("\n## ", 1)[0]
    for field in audit_register.ENTRY_FIELDS:
        assert f"`{field}`" in fields, f"REGISTER.md's field table must define {field}"
    for name, (fields, statuses, _) in audit_register.SECTIONS.items():
        assert f"`{name}`" in rules, f"REGISTER.md must define the {name} section"
        for word in (*fields, *statuses):
            assert f"`{word}`" in rules, f"REGISTER.md must define {name}'s {word}"
    for decision in audit_register.DELETION_DECISIONS:
        assert decision in rules, f"REGISTER.md's closure mapping must name {decision}"


def linked_checks(data: dict):
    """Every (entry, reference) pair the register links: each entry's test and its legacy check."""
    for entry in data["entries"]:
        for reference in (entry["test"], entry["legacy_check"]):
            if reference is not None:
                yield entry, reference


def test_every_linked_test_exists_with_its_marker():
    problems = []
    for entry, reference in linked_checks(load()):
        check = audit_register.python_test_defined if audit_register.is_python_test(reference) else audit_register.frontend_test_defined
        reason = check(ROOT, reference, entry["id"])
        if reason:
            problems.append(reason)
    assert problems == []


# ---------------------------------------------------------------------------
# Frontend cases run under Vitest. Python cannot watch a Vitest run, so the
# registered files must match Vitest's own include patterns, and the static
# rules in audit_register.frontend_test_defined keep every case top level
# with nothing that skips, narrows or inverts it.

def _braced(text: str, opening: int) -> str:
    """The text of the {...} block that starts at index opening."""
    depth = 0
    for index in range(opening, len(text)):
        depth += {"{": 1, "}": -1}.get(text[index], 0)
        if depth == 0:
            return text[opening:index + 1]
    raise AssertionError("unbalanced braces in frontend/vitest.config.mts")


def vitest_patterns() -> tuple[list[str], list[str]]:
    """Vitest's test.include and test.exclude patterns, read from frontend/vitest.config.mts."""
    text = VITEST_CONFIG.read_text(encoding="utf-8")
    start = re.search(r"\btest:\s*\{", text)
    assert start, "frontend/vitest.config.mts has no test block"
    block = _braced(text, start.end() - 1)
    nested = re.search(r"\bcoverage:\s*\{", block)
    if nested:
        block = block.replace(_braced(block, nested.end() - 1), "{}")

    def strings(key: str) -> list[str] | None:
        found = re.findall(rf"\b{key}:\s*\[([^\]]*)\]", block)
        assert len(found) <= 1, f"Vitest's test block sets {key} more than once"
        return re.findall(r"'([^']*)'|\"([^\"]*)\"", found[0]) if found else None

    include = [a or b for a, b in strings("include") or []]
    exclude = [a or b for a, b in (strings("exclude") or [("**/node_modules/**", ""), ("**/.git/**", "")])]
    assert include, "Vitest's test.include could not be read from frontend/vitest.config.mts"
    return include, exclude


def glob_regex(pattern: str) -> re.Pattern:
    """A regular expression for a Vitest (picomatch-style) glob: **, *, ? and {a,b}."""
    out, index = "", 0
    while index < len(pattern):
        char = pattern[index]
        if pattern.startswith("**/", index):
            out, index = out + "(?:.*/)?", index + 3
            continue
        if pattern.startswith("**", index):
            out, index = out + ".*", index + 2
            continue
        if char == "*":
            out += "[^/]*"
        elif char == "?":
            out += "[^/]"
        elif char == "{":
            close = pattern.index("}", index)
            out += "(?:" + "|".join(re.escape(part) for part in pattern[index + 1:close].split(",")) + ")"
            index = close
        else:
            out += re.escape(char)
        index += 1
    return re.compile(out + r"\Z")


def test_registered_frontend_cases_run_under_vitest():
    include, exclude = vitest_patterns()
    files = sorted({reference.split("::", 1)[0] for _, reference in linked_checks(load())
                    if not audit_register.is_python_test(reference)})
    assert files, "the register links no frontend case, so this check would be vacuous"
    for file in files:
        relative = file.removeprefix("frontend/")
        assert any(glob_regex(pattern).match(relative) for pattern in include), f"{file} does not match Vitest's include {include}"
        assert not any(glob_regex(pattern).match(relative) for pattern in exclude), f"{file} matches Vitest's exclude {exclude}"


def test_vitest_glob_translation():
    assert glob_regex("tests/**/*.test.{ts,tsx}").match("tests/register/live-workspace.test.tsx")
    assert glob_regex("tests/**/*.test.{ts,tsx}").match("tests/a.test.ts")
    assert not glob_regex("tests/**/*.test.{ts,tsx}").match("tests/register/live-workspace.spec.tsx")
    assert not glob_regex("tests/**/*.test.{ts,tsx}").match("e2e/tests/a.test.ts")
    assert glob_regex("**/node_modules/**").match("tests/node_modules/x/a.test.ts")


FRONTEND_CASE = "registeredTest(import.meta.url, 'alpha-finding-1', 'alpha holds', async () => {\n  assertCorrected(true, 'alpha');\n});\n"
FRONTEND_BROKEN = {
    "wrapped in a describe block": ("describe('group', () => {\n  " + FRONTEND_CASE.replace("\n", "\n  ") + "});\n", "found 0"),
    "inside a skipped describe block": ("describe.skip('group', () => {\n" + FRONTEND_CASE + "});\n", "may not use describe"),
    "another case uses .only": (FRONTEND_CASE + "test.only('focus', () => {});\n", ".only"),
    "another case is skipped": (FRONTEND_CASE + "test.skip('later', () => {});\n", ".skip"),
    "defined twice": (FRONTEND_CASE + FRONTEND_CASE, "found 2"),
}


@pytest.mark.parametrize("case", sorted(FRONTEND_BROKEN))
def test_frontend_registration_rules_fail_closed(tmp_path, case):
    source, reason = FRONTEND_BROKEN[case]
    reference = "frontend/tests/register/sample.test.tsx::alpha holds"
    target = tmp_path / "frontend" / "tests" / "register" / "sample.test.tsx"
    target.parent.mkdir(parents=True)
    target.write_text(FRONTEND_CASE)
    assert audit_register.frontend_test_defined(tmp_path, reference, "alpha-finding-1") is None
    target.write_text(source)
    problem = audit_register.frontend_test_defined(tmp_path, reference, "alpha-finding-1")
    assert problem is not None and reason in problem, problem


# ---------------------------------------------------------------------------
# The binding fails closed. Each case runs a separate pytest process on a tiny
# project that installs the real binding with its own two-entry register.

def _entry(identity, status, test, **extra):
    base = {field: None for field in audit_register.ENTRY_FIELDS}
    base.update(id=identity, source="probe", title=f"{identity} title", severity="high", fix_order=None, status=status,
                test=test, probes=[], location="x.py:1", audit_status="confirmed", item_key="probe-item")
    base["class"] = "a1"
    base.update(extra)
    return base


def _entries(alpha="backend/tests/test_sample.py::test_alpha", beta="backend/tests/test_sample.py::test_beta"):
    return [_entry("alpha-finding-1", "expected-failure", alpha), _entry("beta-finding-2", "passing", beta, closed_by="probe-item")]


BASELINE_TESTS = '''
import pytest
from audit_register import assert_corrected, finding

@finding("alpha-finding-1")
def test_alpha():
    assert_corrected(False, "alpha still reproduces")

@finding("beta-finding-2")
def test_beta():
    assert_corrected(True, "beta is fixed")
'''
ALPHA = '@finding("alpha-finding-1")\ndef test_alpha():\n    assert_corrected(False, "alpha still reproduces")\n'
ALPHA_BODY = 'assert_corrected(False, "alpha still reproduces")'
BETA_BODY = 'assert_corrected(True, "beta is fixed")'
UNRELATED = {"backend/tests/test_other.py": "def test_unrelated():\n    assert True\n"}
CLASS_TESTS = BASELINE_TESTS.replace(ALPHA, 'class Checks:\n    @finding("alpha-finding-1")\n    def test_alpha(self):\n        assert_corrected(False, "alpha still reproduces")\n')
FAILS_ONCE = '''from pathlib import Path

def test_fails_on_the_first_run_only():
    marker = Path(__file__).with_name("ran-once")
    first = not marker.exists()
    marker.write_text("ran")
    assert not first
'''


def with_alpha(body: str) -> str:
    return BASELINE_TESTS.replace(ALPHA_BODY, body)


def with_beta(body: str) -> str:
    return BASELINE_TESTS.replace(BETA_BODY, body)


def _register(entries, sections=None) -> dict:
    """A schema-version-2 register for a small project: its entries and, by default, empty sections."""
    return {"schema_version": audit_register.SCHEMA_VERSION, "milestones": [], "gates": [], "live_checks": [],
            **(sections or {}), "entries": entries}


def _run_project(tmp_path, *, tests=BASELINE_TESTS, entries=None, files=None, args=(), cache=False, before=None, sections=None, outside=None):
    """Run pytest on a small project with the real binding. outside maps a project path to a file that lives
    outside the project, in a directory the project reaches through a symlink, so its path is not under the root."""
    project = tmp_path / "project"
    (project / "backend" / "tests").mkdir(parents=True)
    for relative, text in (outside or {}).items():
        target = tmp_path / "outside" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        link = project / Path(relative).parent
        if not link.is_symlink():
            link.symlink_to(target.parent, target_is_directory=True)
    options = "" if cache else "addopts = -p no:cacheprovider\n"
    (project / "pytest.ini").write_text(f"[pytest]\n{options}testpaths = backend/tests\n")
    (project / "conftest.py").write_text(textwrap.dedent(f'''
        import sys
        from pathlib import Path
        sys.path.insert(0, {str(ROOT / "backend" / "tests")!r})
        import audit_register

        def pytest_configure(config):
            root = Path(__file__).parent
            audit_register.install(config, register_path=root / "register.json", root=root)
    '''))
    if tests is not None:
        (project / "backend" / "tests" / "test_sample.py").write_text(tests)
    for relative, text in (files or {}).items():
        (project / relative).parent.mkdir(parents=True, exist_ok=True)
        (project / relative).write_text(text)
    (project / "register.json").write_text(json.dumps(_register(_entries() if entries is None else entries, sections)))

    def run(arguments):
        return subprocess.run([sys.executable, "-m", "pytest", "-q", *arguments], cwd=project, capture_output=True, text=True, timeout=120,
                              env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"})

    if before is not None:
        run(before)
    result = run(args)
    return result.returncode, result.stdout + result.stderr


def test_binding_baseline_project_passes(tmp_path):
    code, output = _run_project(tmp_path)
    assert code == 0, output
    assert "1 passed, 1 xfailed" in output and "audit register: 2 entries (1 expected-failure, 1 passing)" in output
    assert "audit register sections (not findings): milestones 0, gates 0, live_checks 0; legacy checks 0" in output, output


BROKEN = {
    # The register's links must match the code.
    "registered test removed": (dict(tests=BASELINE_TESTS.replace(ALPHA, "")), "test_sample.py::test_alpha does not exist"),
    "registered test lost its marker": (dict(tests=BASELINE_TESTS.replace('@finding("alpha-finding-1")\n', "")), "is linked to alpha-finding-1 but has no @finding marker"),
    "registered test file missing": (dict(tests=BASELINE_TESTS.replace(ALPHA, ""), entries=_entries(alpha="backend/tests/test_gone.py::test_alpha")), "backend/tests/test_gone.py does not exist"),
    "bogus finding id": (dict(tests=BASELINE_TESTS + '\n@finding("bogus-finding-9")\ndef test_bogus():\n    pass\n'), "unknown finding id 'bogus-finding-9'"),
    "second test claims an id": (dict(tests=BASELINE_TESTS + '\n@finding("alpha-finding-1")\ndef test_alpha_again():\n    assert_corrected(False, "x")\n'), "test_alpha_again claims alpha-finding-1"),
    "test claims a needs-port entry": (dict(entries=[
        _entry("alpha-finding-1", "needs-port", None, severity="medium"),
        _entry("beta-finding-2", "passing", "backend/tests/test_sample.py::test_beta", closed_by="probe-item")]), "claims alpha-finding-1 (needs-port)"),
    "malformed status": (dict(entries=[
        _entry("alpha-finding-1", "fixed", "backend/tests/test_sample.py::test_alpha"),
        _entry("beta-finding-2", "passing", "backend/tests/test_sample.py::test_beta", closed_by="probe-item")]), "unknown status 'fixed'"),
    "a class that names no kind": (dict(entries=[
        _entry("alpha-finding-1", "expected-failure", "backend/tests/test_sample.py::test_alpha", **{"class": "B"}),
        _entry("beta-finding-2", "passing", "backend/tests/test_sample.py::test_beta", closed_by="probe-item")]),
        "alpha-finding-1: class 'B' names no IMPROVEMENT_PLAN 7.2 class or kit disposition"),
    # A registered test must be collected and must run.
    "registered function outside pytest's name pattern": (dict(tests=BASELINE_TESTS.replace("def test_alpha", "def check_alpha"),
                                                               entries=_entries(alpha="backend/tests/test_sample.py::check_alpha")),
                                                          "registered test backend/tests/test_sample.py::check_alpha was not collected"),
    "registered file outside pytest's file pattern": (dict(tests=None, files={"backend/tests/checks_sample.py": BASELINE_TESTS, **UNRELATED},
                                                           entries=_entries("backend/tests/checks_sample.py::test_alpha", "backend/tests/checks_sample.py::test_beta")),
                                                      "registered test backend/tests/checks_sample.py::test_alpha was not collected"),
    "registered class outside pytest's class pattern": (dict(tests=CLASS_TESTS, entries=_entries(alpha="backend/tests/test_sample.py::Checks::test_alpha")),
                                                        "registered test backend/tests/test_sample.py::Checks::test_alpha was not collected"),
    "conftest collect_ignore": (dict(files={"backend/tests/conftest.py": 'collect_ignore = ["test_sample.py"]\n', **UNRELATED}),
                                "registered test backend/tests/test_sample.py::test_alpha was not collected"),
    "--ignore drops a registered file": (dict(files=UNRELATED, args=["--ignore=backend/tests/test_sample.py"]),
                                         "registered test backend/tests/test_sample.py::test_alpha was not collected"),
    "module-level skip": (dict(tests='import pytest\npytest.skip("not today", allow_module_level=True)\n' + BASELINE_TESTS, files=UNRELATED),
                          "its module was skipped during collection"),
    "module-level importorskip": (dict(tests='import pytest\npytest.importorskip("round_robin_module_that_does_not_exist")\n' + BASELINE_TESTS, files=UNRELATED),
                                  "its module was skipped during collection"),
    "registered test dropped by a later collection hook": (dict(files={"backend/tests/conftest.py": (
        'def pytest_collection_modifyitems(items):\n    items[:] = [item for item in items if "alpha" not in item.nodeid]\n')}),
        "registered test backend/tests/test_sample.py::test_alpha was dropped from the run without being deselected"),
    "run stops early with exit status 0": (dict(tests=BASELINE_TESTS.replace(
        '@finding("alpha-finding-1")', 'def test_aaa_stops_the_run():\n    pytest.exit("stopping early", returncode=0)\n\n\n@finding("alpha-finding-1")', 1)),
        "registered test backend/tests/test_sample.py::test_alpha was selected but never ran to a result"),
    "registered test skips": (dict(tests=with_beta('pytest.skip("not today")')), "registered tests must run"),
    # Only the register status decides how a registered test runs.
    "own xfail marker": (dict(tests=BASELINE_TESTS.replace('@finding("beta-finding-2")', '@pytest.mark.xfail(reason="hidden")\n@finding("beta-finding-2")')), "may not carry their own xfail marker"),
    "module-level skip marker": (dict(tests=BASELINE_TESTS + '\npytestmark = pytest.mark.skip(reason="later")\n'), "may not carry their own skip marker"),
    "imperative xfail under a passing entry": (dict(tests=with_beta('pytest.xfail("hidden regression")')), "it called pytest.xfail('hidden regression')"),
    "imperative xfail under an expected-failure entry": (dict(tests=with_alpha('pytest.xfail("counts as expected")')), "it called pytest.xfail('counts as expected')"),
    # Only the named defect counts as the expected failure.
    "strict xfail passes": (dict(tests=with_alpha('assert_corrected(True, "alpha fixed")')), "XPASS(strict)"),
    "expected failure fails for another reason": (dict(tests=with_alpha('raise TypeError("setup broke")')), "TypeError: setup broke"),
    "setup assertion is not the defect": (dict(tests=with_alpha('assert 1 == 2, "arrangement broke"')), "arrangement broke"),
    "expected failure raised in a fixture": (dict(tests=BASELINE_TESTS.replace(
        '@finding("alpha-finding-1")\ndef test_alpha():',
        '@pytest.fixture\ndef arranged():\n    assert_corrected(False, "raised in setup")\n\n\n@finding("alpha-finding-1")\ndef test_alpha(arranged):')),
        "DefectStillPresent was raised during setup"),
    "DefectStillPresent raised without assert_corrected": (dict(tests=with_alpha('from audit_register import DefectStillPresent\n    raise DefectStillPresent("bypassed")')),
                                                           "without a failing assert_corrected call"),
    # A passing test must assert the corrected behaviour, and keep asserting it.
    "passing entry regresses": (dict(tests=with_beta('assert_corrected(False, "beta regressed")')), "DefectStillPresent: beta regressed"),
    "passing check asserts nothing": (dict(tests=with_beta("return")), "it passed without calling assert_corrected"),
    "passing check swallows its corrected assertion": (dict(tests=with_beta(
        'try:\n        assert_corrected(False, "beta regressed")\n    except AssertionError:\n        pass\n    assert_corrected(True, "beta looks fixed")')),
        "the test caught DefectStillPresent and passed"),
}


@pytest.mark.parametrize("case", sorted(BROKEN))
def test_binding_fails_closed(tmp_path, case):
    arguments, reason = BROKEN[case]
    code, output = _run_project(tmp_path, **arguments)
    assert code != 0, output
    assert reason in output, output


# Narrowing a run on purpose still works: none of these is a lost check.
ALLOWED = {
    "-k narrows the run": (dict(args=["-k", "beta"]), "1 passed, 1 deselected"),
    "a node id selects one test": (dict(args=["backend/tests/test_sample.py::test_beta"]), "1 passed"),
    "--deselect": (dict(args=["--deselect", "backend/tests/test_sample.py::test_alpha"]), "1 passed, 1 deselected"),
    "--collect-only": (dict(args=["--collect-only"]), "test_sample.py::test_alpha"),
    "a whole-file argument": (dict(args=["backend/tests/test_sample.py"]), "1 passed, 1 xfailed"),
    "--lf skips files without failures": (dict(files={"backend/tests/test_flaky.py": FAILS_ONCE}, cache=True, before=[], args=["--lf"]), "1 passed"),
}


@pytest.mark.parametrize("case", sorted(ALLOWED))
def test_binding_allows_deliberate_narrowing(tmp_path, case):
    arguments, expected = ALLOWED[case]
    code, output = _run_project(tmp_path, **arguments)
    assert code == 0, output
    assert expected in output, output


def test_binding_runxfail_runs_expected_failures_as_plain_tests(tmp_path):
    code, output = _run_project(tmp_path, args=["--runxfail"])
    assert code == 1, output
    assert "DefectStillPresent: alpha still reproduces" in output and "1 failed, 1 passed" in output, output


# ---------------------------------------------------------------------------
# Schema version 2 (x-audit-history-trajectory-4-protocol). The first two tests
# check the real register in process; every meta-test after them runs its own
# small pytest project with the real binding, like the cases above.

def test_the_register_holds_its_milestones_and_live_checks_and_names_every_owner():
    data = load()
    assert data["schema_version"] == audit_register.SCHEMA_VERSION == 2
    milestones = {row["id"]: row for row in data["milestones"]}
    assert {"M1", "M2", "MR-0a", "MR-0b", "MR-1", "MR-2", "MR-3", "MR-4"} <= set(milestones)
    assert milestones["M1"]["recorded_by"] == "x-audit-history-trajectory-1-live"
    assert milestones["M2"]["recorded_by"] == "x-orchestration-control-8"
    live = {row["id"]: row for row in data["live_checks"]}
    assert live["LC-1"]["finding"] == "tooling-ci-contracts-1" and live["LC-1"]["settled_by"] == "rd-33-live-screening"
    assert all(audit_register.ITEM_KEY.match(entry["item_key"]) for entry in data["entries"])
    owners = Counter(entry["item_key"] for entry in data["entries"])
    assert owners["x-tooling-ci-contracts-1"] == 2 and owners["x-audit-history-trajectory-4"] == 1
    # The round-3 reviewer's open points of item 1 stay in the notes until the owning item strengthens the check and flips it.
    entries = {entry["id"]: entry for entry in data["entries"]}
    gaps = {"prior-audit-recheck-a-2": "2,000-character quote record", "persistence-schema-2": "retention of outbox and attempt payloads",
            "complexity-metrics-1": "narrows the check to that symptom", "exports-read-adapters-3": "narrows the check to that symptom"}
    for identity, gap in gaps.items():
        if entries[identity]["status"] in audit_register.OPEN_STATUSES:
            assert gap in (entries[identity]["notes"] or ""), identity


def _rows(milestones=0, gates=0, live_checks=0, finding="beta-finding-2"):
    """Valid section rows: open milestones, open gates and unsettled live checks of one finding."""
    return {
        "milestones": [{"id": f"M{index + 1}", "title": f"Milestone {index + 1}", "condition": "It has happened", "status": "open",
                        "recorded_by": None, "evidence": None} for index in range(milestones)],
        "gates": [{"id": f"G-research-{index + 1}", "subsystem": "research", "title": f"Research gate {index + 1}", "findings": [finding],
                   "condition": "Its findings are closed", "status": "open", "cleared_by": None, "evidence": None} for index in range(gates)],
        "live_checks": [{"id": f"LC-{index + 1}", "finding": finding, "what": "The live half", "live_check": "A live probe",
                         "settled_by": "probe-live-item", "status": "requires-live-conformance", "evidence": None} for index in range(live_checks)],
    }


@settings(max_examples=20, deadline=None, derandomize=True)
@given(st.integers(0, 60), st.integers(0, 60), st.integers(0, 60))
def test_section_rows_are_never_counted_as_findings(milestones, gates, live_checks):
    data = json.loads(REGISTER_PATH.read_text(encoding="utf-8"))
    rows = _rows(milestones, gates, live_checks, finding="tooling-ci-contracts-1")
    for name in ("milestones", "gates", "live_checks"):
        data[name] = data[name] + [dict(row, id=f"{row['id']}9{index}") for index, row in enumerate(rows[name])]
    target = next(entry for entry in data["entries"] if entry["id"] == "tooling-ci-contracts-1")
    target["notes"] += "".join(f" {row['id']}" for row in data["live_checks"])
    assert audit_register.structural_problems(data) == []
    assert len(data["entries"]) == TOTAL
    first, second = audit_register.summary_lines(data)
    assert first.startswith(f"audit register: {TOTAL} entries (")
    assert f"milestones {len(data['milestones'])} " in second and f"live_checks {len(data['live_checks'])} " in second


SUPERSEDED_TESTS = '''
import pytest
from audit_register import assert_corrected, finding

@finding("alpha-finding-1")
def test_council_path():
    assert_corrected(True, "the council path corrects alpha")

@finding("alpha-finding-1")
def test_legacy_path():
    assert_corrected(False, "the legacy path still has alpha")
'''
COUNCIL_PATH = "backend/tests/test_sample.py::test_council_path"
LEGACY_PATH = "backend/tests/test_sample.py::test_legacy_path"
COUNCIL_BODY = 'assert_corrected(True, "the council path corrects alpha")'
LEGACY_BODY = 'assert_corrected(False, "the legacy path still has alpha")'
LEGACY = '@finding("alpha-finding-1")\ndef test_legacy_path():'


def _superseded(status="superseded-by-redesign", test=COUNCIL_PATH, legacy_check=LEGACY_PATH, **extra):
    closed = status in audit_register.CLOSED_STATUSES
    fields = {"class": "b", "legacy_check": legacy_check, "evidence": "The council path's acceptance test covers alpha." if closed else None,
              "closed_by": "probe-item" if closed else None, **extra}
    return [_entry("alpha-finding-1", status, test, **fields)]


def superseded_case(tests=SUPERSEDED_TESTS, **entry):
    return dict(tests=tests, entries=_superseded(**entry))


# (arguments, text the output must contain, exit status: 4 is a usage error at collection, 1 a failed run)
SUPERSEDED_BROKEN = {
    "the legacy check passes unexpectedly": (superseded_case(SUPERSEDED_TESTS.replace(LEGACY_BODY, 'assert_corrected(True, "the legacy path was patched")')),
                                              "XPASS(strict)", 1),
    "the new-path test is missing": (superseded_case(SUPERSEDED_TESTS.replace('@finding("alpha-finding-1")\ndef test_council_path():\n    ' + COUNCIL_BODY, "")),
                                     "registered test backend/tests/test_sample.py::test_council_path does not exist", 4),
    "the new-path test is not collected": (superseded_case(SUPERSEDED_TESTS.replace("def test_council_path", "def check_council_path"),
                                                           test="backend/tests/test_sample.py::check_council_path"),
                                           "registered test backend/tests/test_sample.py::check_council_path was not collected", 4),
    "the new-path test regresses": (superseded_case(SUPERSEDED_TESTS.replace(COUNCIL_BODY, 'assert_corrected(False, "the council path regressed")')),
                                    "DefectStillPresent: the council path regressed", 1),
    "the new-path test asserts nothing": (superseded_case(SUPERSEDED_TESTS.replace(COUNCIL_BODY, "return")), "it passed without calling assert_corrected", 1),
    "the legacy check names a missing test": (superseded_case(legacy_check="backend/tests/test_sample.py::test_gone"),
                                              "registered legacy check backend/tests/test_sample.py::test_gone does not exist", 4),
    "the legacy check is not collected": (superseded_case(SUPERSEDED_TESTS.replace("def test_legacy_path", "def check_legacy_path"),
                                                          legacy_check="backend/tests/test_sample.py::check_legacy_path"),
                                          "registered legacy check backend/tests/test_sample.py::check_legacy_path was not collected", 4),
    "the legacy check lost its marker": (superseded_case(SUPERSEDED_TESTS.replace(LEGACY, "def test_legacy_path():")),
                                         "is linked to alpha-finding-1 as its legacy check but has no @finding marker", 4),
    "the legacy check fails for another reason": (superseded_case(SUPERSEDED_TESTS.replace(LEGACY_BODY, 'raise TypeError("legacy setup broke")')),
                                                  "TypeError: legacy setup broke", 1),
    "the legacy check fails a plain assertion": (superseded_case(SUPERSEDED_TESTS.replace(LEGACY_BODY, 'assert 1 == 2, "legacy arrangement broke"')),
                                                 "legacy arrangement broke", 1),
    "the legacy check raises DefectStillPresent without assert_corrected": (superseded_case(SUPERSEDED_TESTS.replace(
        LEGACY_BODY, 'from audit_register import DefectStillPresent\n    raise DefectStillPresent("bypassed")')), "without a failing assert_corrected call", 1),
    "the legacy check raises DefectStillPresent in a fixture": (superseded_case(SUPERSEDED_TESTS.replace(
        LEGACY, '@pytest.fixture\ndef arranged():\n    assert_corrected(False, "raised in setup")\n\n\n@finding("alpha-finding-1")\ndef test_legacy_path(arranged):')),
        "DefectStillPresent was raised during setup", 1),
    "the legacy check calls pytest.xfail": (superseded_case(SUPERSEDED_TESTS.replace(LEGACY_BODY, 'pytest.xfail("hidden")')), "it called pytest.xfail('hidden')", 1),
    "the legacy check skips": (superseded_case(SUPERSEDED_TESTS.replace(LEGACY_BODY, 'pytest.skip("later")')), "registered tests must run", 1),
    "the legacy check carries its own xfail marker": (superseded_case(SUPERSEDED_TESTS.replace(LEGACY, '@pytest.mark.xfail(reason="hidden")\n' + LEGACY)),
                                                      "may not carry their own xfail marker", 4),
    "the legacy check is the entry's own test": (superseded_case(legacy_check=COUNCIL_PATH), "legacy_check must name the legacy-bound check", 4),
    "a passing entry keeps a legacy check": (superseded_case(status="passing", **{"class": "a1"}), "status passing cannot keep a legacy_check", 4),
    "a needs-port entry keeps a legacy check": (dict(tests=BASELINE_TESTS.replace(ALPHA, ""), entries=[
        _entry("alpha-finding-1", "needs-port", None, severity="medium", legacy_check=LEGACY_PATH, **{"class": "b"}),
        _entry("beta-finding-2", "passing", "backend/tests/test_sample.py::test_beta", closed_by="probe-item")]),
        "status needs-port cannot keep a legacy_check", 4),
    "two entries share one legacy check": (dict(tests=SUPERSEDED_TESTS, entries=_superseded() + [
        _entry("beta-finding-2", "superseded-by-redesign", "backend/tests/test_other.py::test_beta", legacy_check=LEGACY_PATH,
               evidence="x", closed_by="probe-item", **{"class": "b"})]), "is already linked to alpha-finding-1", 4),
    "a third test claims the superseded finding": (superseded_case(SUPERSEDED_TESTS + '\n@finding("alpha-finding-1")\ndef test_another():\n    assert_corrected(True, "x")\n'),
                                                   "test_another claims alpha-finding-1 (superseded-by-redesign)", 4),
}


def test_a_superseded_entry_passes_while_its_legacy_check_still_reproduces(tmp_path):
    code, output = _run_project(tmp_path, **superseded_case())
    assert code == 0, output
    assert "1 passed, 1 xfailed" in output and "legacy checks 1" in output, output
    code, output = _run_project(tmp_path / "reasons", **superseded_case(), args=["-rxX", "-vv"])
    assert code == 0 and "the legacy check of alpha-finding-1 (superseded-by-redesign)" in output, output


def test_a_legacy_check_runs_as_a_strict_expected_failure_whatever_the_status(tmp_path):
    # A superseded entry re-opened after a regression: its new-path test fails again, and its legacy check still reproduces.
    tests = SUPERSEDED_TESTS.replace(COUNCIL_BODY, 'assert_corrected(False, "the council path regressed")')
    code, output = _run_project(tmp_path, tests=tests, entries=_superseded("expected-failure", notes="Re-opened: the council path regressed."))
    assert code == 0, output
    assert "2 xfailed" in output, output
    code, output = _run_project(tmp_path / "runxfail", tests=tests, entries=_superseded("expected-failure"), args=["--runxfail"])
    assert code == 1 and "the legacy path still has alpha" in output and "the council path regressed" in output, output


@pytest.mark.parametrize("case", sorted(SUPERSEDED_BROKEN))
def test_the_superseded_binding_fails_closed(tmp_path, case):
    arguments, reason, status = SUPERSEDED_BROKEN[case]
    code, output = _run_project(tmp_path, **arguments)
    assert code == status, output
    assert reason in output, output


def test_a_legacy_check_may_be_deselected_on_purpose(tmp_path):
    code, output = _run_project(tmp_path, **superseded_case(), args=["--deselect", LEGACY_PATH])
    assert code == 0 and "1 passed, 1 deselected" in output, output


# A @finding test whose path is not under the root (here through a symlinked directory) gets no register
# reference. It is never linked, so it can neither pass as an entry's legacy check nor share a finding,
# whichever of the entry's links are unset (null).
OUTSIDE_ROOT = {"backend/tests/linked/test_sneaky.py": (
    'from audit_register import assert_corrected, finding\n\n\n@finding("alpha-finding-1")\n'
    'def test_sneaky():\n    assert_corrected(False, "a check the register does not link")\n')}
NO_LEGACY_CHECK = SUPERSEDED_TESTS.split('\n@finding("alpha-finding-1")\ndef test_legacy_path', 1)[0]
OUTSIDE_ROOT_CLAIMS = {
    "an expected-failure entry": dict(),
    "a needs-port entry": dict(tests=BASELINE_TESTS.replace(ALPHA, ""), entries=[
        _entry("alpha-finding-1", "needs-port", None, severity="medium"), _entries()[1]]),
    "a requires-live-conformance entry with no offline check": dict(tests=BASELINE_TESTS.replace(ALPHA, ""), entries=[
        _entry("alpha-finding-1", "requires-live-conformance", None, live_check="A live probe settles alpha"), _entries()[1]]),
    "a superseded entry with no legacy check": superseded_case(NO_LEGACY_CHECK, legacy_check=None),
}


@pytest.mark.parametrize("case", sorted(OUTSIDE_ROOT_CLAIMS))
def test_a_test_outside_the_root_is_never_linked(tmp_path, case):
    code, output = _run_project(tmp_path, outside=OUTSIDE_ROOT, **OUTSIDE_ROOT_CLAIMS[case])
    assert code == 4, output
    assert "backend/tests/linked/test_sneaky.py::test_sneaky claims alpha-finding-1" in output, output
    assert "its path is not under the register's root" in output and "legacy check of alpha-finding-1" not in output, output


def test_a_missing_reference_never_matches_a_missing_link():
    """The defect class behind the cases above, over every link shape (docs/adr/0001): item 1 linked a test outside
    the root to a requires-live-conformance entry with no offline check, and round 1 of this protocol to any entry
    without a legacy check, because a missing reference compared equal to a missing link."""
    a, b, c, d = (f"backend/tests/test_{name}.py::test_{name}" for name in "abcd")
    shapes = 0
    for test, legacy, reference in itertools.product((None, a, b), (None, a, b, c), (None, a, b, c, d)):
        if legacy is not None and legacy == test:
            continue  # the structural rules refuse a legacy check equal to the entry's own test
        expected = None if reference is None else "test" if reference == test else "legacy" if reference == legacy else None
        assert audit_register.link_role({"test": test, "legacy_check": legacy}, reference) == expected, (test, legacy, reference)
        shapes += 1
    assert shapes == 50


def test_a_test_outside_the_root_runs_normally_when_it_claims_no_finding(tmp_path):
    plain = {"backend/tests/linked/test_plain.py": "def test_plain():\n    assert True\n"}
    code, output = _run_project(tmp_path, outside=plain)
    assert code == 0 and "2 passed, 1 xfailed" in output, output


# Closure mapping for deleted code: which findings may close as removed-with-subsystem, with what evidence.
WITHOUT_ALPHA = BASELINE_TESTS.replace(ALPHA, "")
REMOVAL_EVIDENCE = "Deleted with code by probe-item under D2 (archive tag first): the module and its check are gone."


def removal_case(*, severity="medium", audit_status="confirmed", evidence=REMOVAL_EVIDENCE, **extra):
    entry = _entry("alpha-finding-1", "removed-with-subsystem", None, severity=severity, audit_status=audit_status, evidence=evidence,
                   closed_by="probe-item", **{"class": "c-visual", **extra})
    return dict(tests=WITHOUT_ALPHA, entries=[entry, _entry("beta-finding-2", "passing", "backend/tests/test_sample.py::test_beta", closed_by="probe-item")])


UNVERIFIED = dict(severity="low", audit_status="unverified-low", **{"class": "unverified-low: reproduce first"})
CLOSURE_BROKEN = {
    "a class (b) entry closes as removed-with-subsystem": (removal_case(**{"class": "b"}), "a class (b) finding never closes as removed-with-subsystem"),
    "a gap-round class (b) entry closes as removed-with-subsystem": (removal_case(**{"class": "b (class assigned by Claude; confirm)"}),
                                                                     "a class (b) finding never closes as removed-with-subsystem"),
    "a class (a1) entry closes as removed-with-subsystem": (removal_case(**{"class": "a1"}), "removed-with-subsystem is only for class (c) findings"),
    "a medium marked fix-or-delete closes as removed-with-subsystem": (removal_case(**{"class": "fix when the module is touched, or delete with it"}),
                                                                       "removed-with-subsystem is only for class (c) findings"),
    "the evidence names no deleting item": (removal_case(evidence="Deleted with code under D2."), "evidence must name the deleting item, probe-item"),
    "the evidence names no decision": (removal_case(evidence="Deleted with code by probe-item."), "evidence must name the recorded decision"),
    "the evidence names an undeleted subsystem's decision": (removal_case(evidence="Deleted with code by probe-item under D3."), "evidence must name the recorded decision"),
    # D3 and D4 keep research and hosted mode off and delete nothing; only D2 deletes a class (c) subsystem.
    "a class (c) research finding closes as removed-with-subsystem": (removal_case(**{"class": "c-research"}),
                                                                      "a class (c) research finding never closes as removed-with-subsystem: D3"),
    "a class (c) hosted finding closes as removed-with-subsystem": (removal_case(**{"class": "c (hosted)"}),
                                                                    "a class (c) hosted finding never closes as removed-with-subsystem: D4"),
    "a class (c) visual finding deleted under another decision": (removal_case(evidence="Deleted with code by probe-item under D5."),
                                                                  "a class (c) visual finding is deleted only under D2"),
    "an unverified low closes without a reproduction note": (removal_case(**UNVERIFIED), "an unverified low closes as removed-with-subsystem only with its reproduction"),
    "an unverified low that did not reproduce closes as removed-with-subsystem": (removal_case(
        evidence="Not reproduced at probe-item's base; deleted with code by probe-item under D5.", **UNVERIFIED),
        "an unverified low closes as removed-with-subsystem only with its reproduction"),
    "a removed entry keeps its test": (dict(removal_case(), entries=[dict(removal_case()["entries"][0], test="backend/tests/test_sample.py::test_alpha"),
                                                                       removal_case()["entries"][1]]), "status removed-with-subsystem links no test"),
}
CLOSURE_ALLOWED = {
    "a class (c) finding deleted under D2": removal_case(),
    "a confirmed low deleted under the legacy-engine retirement": removal_case(
        severity="low", evidence="Deleted with code by probe-item under the legacy-engine retirement.", **{"class": "fix when the module is touched, or delete with it"}),
    "an unverified low reproduced at the deleting item's base, under D5": removal_case(
        evidence="Reproduced at probe-item's base with the kit probe, then deleted with code by probe-item under D5.", **UNVERIFIED),
    "an unverified low whose target was already absent, under the legacy-UI retirement": removal_case(
        evidence="The kit probe's target was already absent at probe-item's base; deleted with code under the legacy-UI retirement.", **UNVERIFIED),
    "a class (c) visual finding with a parenthesised qualifier, deleted under D2": removal_case(**{"class": "c (visual)"}),
}


@pytest.mark.parametrize("case", sorted(CLOSURE_BROKEN))
def test_the_closure_mapping_refuses_a_wrong_removal(tmp_path, case):
    arguments, reason = CLOSURE_BROKEN[case]
    code, output = _run_project(tmp_path, **arguments)
    assert code == 4, output
    assert reason in output, output


@pytest.mark.parametrize("case", sorted(CLOSURE_ALLOWED))
def test_the_closure_mapping_allows_a_recorded_deletion(tmp_path, case):
    code, output = _run_project(tmp_path, **CLOSURE_ALLOWED[case])
    assert code == 0, output
    assert "1 passed" in output and "1 removed-with-subsystem" in output, output


# Ownership: every entry names its master-plan item, and a closure by another item says so.
def ownership_case(closed_by="other-item", notes=None, item_key="probe-item"):
    return dict(entries=[_entry("alpha-finding-1", "expected-failure", "backend/tests/test_sample.py::test_alpha"),
                         _entry("beta-finding-2", "passing", "backend/tests/test_sample.py::test_beta", closed_by=closed_by, notes=notes, item_key=item_key)])


OWNERSHIP_BROKEN = {
    "a closure by another item without a reassignment note": (ownership_case(), "closed by other-item, not by its owner probe-item"),
    "a reassignment note that names another item": (ownership_case(notes="Reassigned from probe-item to third-item: the plan moved it."),
                                                     "closed by other-item, not by its owner probe-item"),
    "an entry with no owner": (ownership_case(closed_by="probe-item", item_key=None), "item_key must be the key of the master-plan item"),
    "a malformed owner key": (ownership_case(closed_by="probe-item", item_key="Probe Item"), "item_key must be the key of the master-plan item"),
    "a closure by a pull request instead of an item": (ownership_case(closed_by="https://example.test/round-robin/pull/7"),
                                                        "closed_by must be the key of the master-plan item that closed the entry"),
}


@pytest.mark.parametrize("case", sorted(OWNERSHIP_BROKEN))
def test_ownership_refuses_an_unrecorded_reassignment(tmp_path, case):
    arguments, reason = OWNERSHIP_BROKEN[case]
    code, output = _run_project(tmp_path, **arguments)
    assert code == 4, output
    assert reason in output, output


def test_ownership_allows_a_recorded_reassignment(tmp_path):
    code, output = _run_project(tmp_path, **ownership_case(notes="Reassigned from probe-item to other-item: the plan moved this finding."))
    assert code == 0 and "1 passed, 1 xfailed" in output, output


# Sections: milestones, gates and live checks validate, and are never counted as findings.
def sections_with(name, **changes):
    rows = _rows(milestones=1, gates=1, live_checks=1)
    rows[name] = [dict(rows[name][0], **changes)]
    return rows


BETA_NAMES_LC1 = _entries()[:1] + [_entry("beta-finding-2", "passing", "backend/tests/test_sample.py::test_beta", closed_by="probe-item",
                                          notes="Its live half is the live check LC-1.")]
SECTION_BROKEN = {
    "schema version 1": (dict(entries=BETA_NAMES_LC1, sections={"schema_version": 1}), "schema_version must be 2"),
    "a section is missing": (dict(entries=BETA_NAMES_LC1, sections={"gates": None}), "gates must be a list"),
    "a row with an extra field": (dict(entries=BETA_NAMES_LC1, sections=sections_with("milestones", owner="x")), "milestones M1: fields must be exactly"),
    "a duplicate row id": (dict(entries=BETA_NAMES_LC1, sections={"milestones": _rows(milestones=1)["milestones"] * 2}), "milestones M1: duplicate id"),
    "a milestone with an unknown status": (dict(entries=BETA_NAMES_LC1, sections=sections_with("milestones", status="done")), "unknown status 'done'"),
    "a reached milestone without evidence": (dict(entries=BETA_NAMES_LC1, sections=sections_with("milestones", status="reached", recorded_by="probe-item")),
                                             "a reached milestone needs recorded_by and evidence"),
    "a blocked milestone without recorded_by": (dict(entries=BETA_NAMES_LC1, sections=sections_with("milestones", status="blocked", evidence="No keys.")),
                                                "a blocked milestone needs recorded_by and evidence"),
    "a gate citing an unknown finding": (dict(entries=BETA_NAMES_LC1, sections=sections_with("gates", findings=["bogus-finding-9"])),
                                         "cites unknown findings ['bogus-finding-9']"),
    "a gate citing no finding": (dict(entries=BETA_NAMES_LC1, sections=sections_with("gates", findings=[])), "findings must list the entries"),
    "a gate of another subsystem": (dict(entries=BETA_NAMES_LC1, sections=sections_with("gates", subsystem="visual")), "subsystem must be one of research, hosted"),
    "a gate id of another subsystem": (dict(entries=BETA_NAMES_LC1, sections=sections_with("gates", subsystem="hosted")), "a hosted gate's id starts with G-hosted-"),
    "a cleared gate without cleared_by": (dict(entries=BETA_NAMES_LC1, sections=sections_with("gates", status="cleared", evidence="Fixed.")),
                                          "a cleared gate needs cleared_by"),
    "a gate cleared while its finding is open": (dict(entries=BETA_NAMES_LC1, sections=sections_with(
        "gates", findings=["alpha-finding-1"], status="cleared", cleared_by="probe-item", evidence="Fixed.")), "cleared while its findings ['alpha-finding-1'] are still open"),
    "an open gate with cleared_by": (dict(entries=BETA_NAMES_LC1, sections=sections_with("gates", cleared_by="probe-item")), "an open gate cannot have cleared_by"),
    "a live check citing an unknown finding": (dict(entries=BETA_NAMES_LC1, sections=sections_with("live_checks", finding="bogus-finding-9")),
                                               "cites unknown finding 'bogus-finding-9'"),
    "a live check its finding's notes do not name": (dict(sections=_rows(live_checks=1)), "the notes of beta-finding-2 must name this live check (LC-1)"),
    "a live check settled by no item": (dict(entries=BETA_NAMES_LC1, sections=sections_with("live_checks", settled_by=None)),
                                        "settled_by must name the blocked-live item"),
    "a passing live check without its live result": (dict(entries=BETA_NAMES_LC1, sections=sections_with("live_checks", status="passing")),
                                                     "a passing live check needs the recorded live result"),
    "a live check with an unknown status": (dict(entries=BETA_NAMES_LC1, sections=sections_with("live_checks", status="open")), "unknown status 'open'"),
    # A closed entry keeps no live_check: its closing item moves a live half that is still unsettled to a row.
    "a closed entry keeps its live_check": (dict(entries=_entries()[:1] + [_entry("beta-finding-2", "passing", "backend/tests/test_sample.py::test_beta",
                                                                                   closed_by="probe-item", live_check="A live probe of beta")]),
                                            "beta-finding-2: closed status passing keeps no live_check"),
}


@pytest.mark.parametrize("case", sorted(SECTION_BROKEN))
def test_the_sections_fail_closed(tmp_path, case):
    arguments, reason = SECTION_BROKEN[case]
    code, output = _run_project(tmp_path, **arguments)
    assert code == 4, output
    assert reason in output, output


def test_the_sections_validate_and_are_never_counted_as_findings(tmp_path):
    rows = _rows(milestones=30, gates=30, live_checks=30)
    rows["milestones"][0].update(status="reached", recorded_by="probe-item", evidence="Recorded.")
    rows["gates"][0].update(findings=["beta-finding-2"], status="cleared", cleared_by="probe-item", evidence="Its findings are closed.")
    rows["live_checks"][0].update(status="passing", evidence="The live probe passed.")
    entries = _entries()[:1] + [_entry("beta-finding-2", "passing", "backend/tests/test_sample.py::test_beta", closed_by="probe-item",
                                       notes="Its live halves are " + ", ".join(row["id"] for row in rows["live_checks"]) + ".")]
    code, output = _run_project(tmp_path, entries=entries, sections=rows)
    assert code == 0, output
    assert "1 passed, 1 xfailed" in output and "audit register: 2 entries (1 expected-failure, 1 passing)" in output, output
    assert ("audit register sections (not findings): milestones 30 (29 open, 1 reached), gates 30 (29 open, 1 cleared), "
            "live_checks 30 (29 requires-live-conformance, 1 passing); legacy checks 0") in output, output
