"""Bind the tracked audit register to pytest (docs/audits/2026-11-29/REGISTER.md).

The register (docs/audits/2026-11-29/register.json) holds one entry per audit
finding. An entry's status decides how pytest treats the test it links:

* expected-failure and requires-live-conformance: the binding marks the test
  xfail(strict=True, raises=DefectStillPresent). The test asserts the corrected
  behaviour through assert_corrected, so it fails while the defect exists. If it
  passes, the run fails (strict XPASS) until the entry is flipped to passing.
  Only a DefectStillPresent that assert_corrected raised in the test body counts
  as the expected failure; any other error, an imperative pytest.xfail(), or a
  DefectStillPresent raised in a fixture fails the run.
* passing and superseded-by-redesign: the test runs normally and must pass. A
  pass counts only if the test body called assert_corrected at least once and
  every such call held, so a check that asserts nothing, or swallows its own
  DefectStillPresent, fails the run.

The binding fails closed. A run stops with a usage error when a test names an
unknown finding, two tests claim one finding, a test claims an entry that links
a different test, a registered test file or function is gone or has lost its
@finding marker, a registered test carries its own xfail or skip marker, a test
is linked to an entry whose status links no test, a registered test under a
collected path was not collected (name patterns, collect_ignore or a module
level skip), or a registered test was dropped from the run without being
deselected. A registered test that skips at run time is reported as failed, and
a run that ends without a result for every selected registered test fails.
"""

from __future__ import annotations

import ast
from collections import Counter
import json
from pathlib import Path
import re
from typing import Any

import pytest


ROOT = Path(__file__).resolve().parents[2]
REGISTER_PATH = ROOT / "docs" / "audits" / "2026-11-29" / "register.json"
RULES_REFERENCE = "docs/audits/2026-11-29/REGISTER.md"
PLUGIN_NAME = "round-robin-audit-register"
WORKER_ERROR_KEY = "round_robin_audit_register_error"
MARKER_HELP = "finding(id): link a test to its entry in docs/audits/2026-11-29/register.json (see REGISTER.md)"

STATUS_ORDER = (
    "expected-failure", "requires-live-conformance", "needs-port", "needs-reproduction",
    "passing", "superseded-by-redesign", "not-reproducible", "removed-with-subsystem",
)
STATUSES = frozenset(STATUS_ORDER)
OPEN_STATUSES = frozenset({"expected-failure", "requires-live-conformance", "needs-port", "needs-reproduction"})
CLOSED_STATUSES = STATUSES - OPEN_STATUSES
XFAIL_STATUSES = frozenset({"expected-failure", "requires-live-conformance"})
PASSING_STATUSES = frozenset({"passing", "superseded-by-redesign"})
TEST_REQUIRED = frozenset({"expected-failure", "passing", "superseded-by-redesign"})
TEST_FORBIDDEN = frozenset({"needs-port", "needs-reproduction", "not-reproducible", "removed-with-subsystem"})
EVIDENCE_REQUIRED = frozenset({"not-reproducible", "removed-with-subsystem", "superseded-by-redesign"})
SEVERITIES = ("critical", "high", "medium", "low")
ENTRY_FIELDS = (
    "id", "source", "title", "severity", "class", "fix_order", "status", "test", "probes",
    "location", "audit_status", "theme", "evidence", "live_check", "closed_by", "notes",
)
PYTHON_TEST = re.compile(r"^backend/tests/[A-Za-z0-9_/.-]+\.py::[A-Za-z_]\w*(?:::[A-Za-z_]\w*)?$")
FRONTEND_TEST = re.compile(r"^frontend/tests/[A-Za-z0-9_/.-]+\.test\.tsx?::[^'\"`\\\n]+$")
IDENTITY = re.compile(r"^(?:[a-z][a-z0-9]*(?:-[a-z0-9]+)*-\d+|SESSION-[A-Z]+(?:-\d+|\d+))$")


class DefectStillPresent(AssertionError):
    """A registered defect still reproduces: its corrected behaviour is absent."""


class RegisterError(ValueError):
    """The register file breaks its own structural rules."""


class _Tally:
    """assert_corrected calls made by the body of the registered test that is running."""

    __slots__ = ("held", "failed")

    def __init__(self) -> None:
        self.held = 0
        self.failed = 0


# The tally of the registered test whose body is running, or None. A module
# global rather than thread-local, so a check's helper threads are counted too.
_ACTIVE_TALLY: _Tally | None = None


def assert_corrected(condition: Any, message: str) -> None:
    """Assert the corrected behaviour of a registered finding.

    Use this for the assertion that names the defect, in the test body (not in
    a fixture). Arrange-and-act checks use plain ``assert``, so a broken setup
    fails the test instead of counting as the expected failure.
    """
    tally = _ACTIVE_TALLY
    if not condition:
        if tally is not None:
            tally.failed += 1
        raise DefectStillPresent(message)
    if tally is not None:
        tally.held += 1


def finding(identity: str):
    """Mark a test as the executable check of one register entry."""
    return pytest.mark.finding(identity)


def load_register(path: Path = REGISTER_PATH) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise RegisterError(f"Audit register {path} is unreadable ({type(error).__name__})") from None
    problems = structural_problems(data)
    if problems:
        raise RegisterError("Audit register breaks its rules:\n  " + "\n  ".join(problems))
    return data


def structural_problems(data: Any) -> list[str]:
    """Check the rules every entry must meet whatever the run collects."""
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        return ["the register must be an object with an entries list"]
    problems, seen = [], set()
    for index, entry in enumerate(data["entries"]):
        if not isinstance(entry, dict):
            problems.append(f"entry {index} is not an object")
            continue
        identity = entry.get("id")
        label = identity if isinstance(identity, str) else f"entry {index}"
        if tuple(entry) != ENTRY_FIELDS:
            problems.append(f"{label}: fields must be exactly {', '.join(ENTRY_FIELDS)} in that order")
            continue
        if not isinstance(identity, str) or not IDENTITY.match(identity):
            problems.append(f"{label}: malformed id")
        elif identity in seen:
            problems.append(f"{label}: duplicate id")
        seen.add(identity)
        status, test = entry["status"], entry["test"]
        if status not in STATUSES:
            problems.append(f"{label}: unknown status {status!r}")
            continue
        if entry["severity"] not in SEVERITIES:
            problems.append(f"{label}: unknown severity {entry['severity']!r}")
        for field in ("source", "title", "class", "location", "audit_status"):
            if not isinstance(entry[field], str) or not entry[field].strip():
                problems.append(f"{label}: {field} must be a non-empty string")
        if entry["fix_order"] is not None and (type(entry["fix_order"]) is not int or entry["fix_order"] < 1):
            problems.append(f"{label}: fix_order must be null or a positive integer")
        if not isinstance(entry["probes"], list) or not all(isinstance(path, str) and path and not path.startswith("/") and ".." not in Path(path).parts for path in entry["probes"]):
            problems.append(f"{label}: probes must be a list of relative paths")
        for field in ("theme", "evidence", "live_check", "closed_by", "notes"):
            if entry[field] is not None and (not isinstance(entry[field], str) or not entry[field].strip()):
                problems.append(f"{label}: {field} must be null or a non-empty string")
        if test is not None and not (isinstance(test, str) and (PYTHON_TEST.match(test) or FRONTEND_TEST.match(test))):
            problems.append(f"{label}: malformed test reference {test!r}")
        if status in TEST_REQUIRED and test is None:
            problems.append(f"{label}: status {status} requires a linked test")
        if status in TEST_FORBIDDEN and test is not None:
            problems.append(f"{label}: status {status} links no test; remove the test reference")
        if status in EVIDENCE_REQUIRED and entry["evidence"] is None:
            problems.append(f"{label}: status {status} requires an evidence link")
        if status in CLOSED_STATUSES and entry["closed_by"] is None:
            problems.append(f"{label}: closed status {status} requires closed_by")
        if status in OPEN_STATUSES and entry["closed_by"] is not None:
            problems.append(f"{label}: open status {status} cannot have closed_by")
        if status == "requires-live-conformance" and entry["live_check"] is None:
            problems.append(f"{label}: requires-live-conformance must name its live_check")
    return problems


def is_python_test(reference: str | None) -> bool:
    return bool(reference) and bool(PYTHON_TEST.match(reference))


def _module_body(path: Path, cache: dict) -> list[ast.stmt] | None:
    key = str(path)
    if key not in cache:
        try:
            cache[key] = ast.parse(path.read_text(encoding="utf-8")).body
        except (OSError, SyntaxError, ValueError):
            cache[key] = None
    return cache[key]


def python_test_defined(root: Path, reference: str, identity: str, cache: dict | None = None) -> str | None:
    """Return why a registered pytest function is missing, or None when it exists."""
    relative, _, selector = reference.partition("::")
    path = root / relative
    if not path.is_file():
        return f"{identity}: registered test file {relative} does not exist"
    body = _module_body(path, {} if cache is None else cache)
    if body is None:
        return f"{identity}: registered test file {relative} cannot be parsed"
    scope: list[ast.stmt] = body
    *classes, function = selector.split("::")
    for name in classes:
        container = next((node for node in scope if isinstance(node, ast.ClassDef) and node.name == name), None)
        if container is None:
            return f"{identity}: registered test class {relative}::{name} does not exist"
        scope = container.body
    node = next((node for node in scope if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function), None)
    if node is None:
        return f"{identity}: registered test {reference} does not exist"
    for decorator in node.decorator_list:
        if (isinstance(decorator, ast.Call) and _callee(decorator.func) == "finding" and len(decorator.args) == 1
                and not decorator.keywords and isinstance(decorator.args[0], ast.Constant) and decorator.args[0].value == identity):
            return None
    return f"{identity}: registered test {reference} lacks @finding({identity!r})"


# Vitest modifiers that skip, narrow or invert cases. A registered frontend file
# may not use them anywhere, because any of them can stop a registered case from
# running (or, for .only, every other case in the file).
FRONTEND_FORBIDDEN = re.compile(r"\.(?:skip|skipIf|runIf|only|todo|fails|concurrent|sequential)\b|\bdescribe\s*[.(]")


def frontend_test_defined(root: Path, reference: str, identity: str) -> str | None:
    """Return why a registered Vitest case is missing, or None when it exists."""
    relative, _, title = reference.partition("::")
    path = root / relative
    if not path.is_file():
        return f"{identity}: registered frontend test file {relative} does not exist"
    text = path.read_text(encoding="utf-8")
    call = re.compile(r"^registeredTest\(\s*import\.meta\.url,\s*(['\"])" + re.escape(identity) + r"\1,\s*(['\"])" + re.escape(title) + r"\2", re.MULTILINE)
    matches = len(call.findall(text))
    if matches != 1:
        return (f"{identity}: {relative} must define registeredTest(import.meta.url, {identity!r}, {title!r}, ...) exactly once, "
                f"at the start of a line (top level, outside any describe block); found {matches}")
    forbidden = sorted({match.group(0).rstrip(".( \t") for match in FRONTEND_FORBIDDEN.finditer(text)})
    if forbidden:
        return f"{identity}: {relative} holds registered cases, so it may not use {', '.join(forbidden)}; the register status decides how a case runs"
    return None


def _callee(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _within(path: Path, roots: list[Path]) -> bool:
    return any(path == root or root in path.parents for root in roots)


class RegisterBinding:
    """Pytest plugin that applies register statuses to linked tests."""

    def __init__(self, register_path: Path = REGISTER_PATH, root: Path = ROOT):
        self.root = Path(root).resolve()
        self.register_path = Path(register_path)
        self.register = load_register(self.register_path)
        self.entries = {entry["id"]: entry for entry in self.register["entries"]}
        self.python_tests = {entry["test"]: entry for entry in self.entries.values() if is_python_test(entry["test"])}
        self.config: pytest.Config | None = None
        self.linked_items: dict[str, dict] = {}
        self.unsound_collection: dict[Path, str] = {}
        self.deselected: set[str] = set()
        self.selected: set[str] = set()
        self.finished: set[str] = set()
        self.tallies: dict[str, _Tally] = {}
        self.unfinished: list[str] = []
        self.worker_errors: list[str] = []

    # --- collection -------------------------------------------------------

    def reference_of(self, item) -> str | None:
        """The register-style reference (root-relative path::selector) of a collected item."""
        path = getattr(item, "path", None)
        _, _, selector = item.nodeid.partition("::")
        if path is None or not selector:
            return None
        try:
            relative = Path(path).resolve().relative_to(self.root).as_posix()
        except ValueError:
            return None
        return f"{relative}::{selector.split('[', 1)[0]}"

    def pytest_collectreport(self, report):
        # Remember modules that failed or skipped at collection, to explain
        # why a registered test inside them was not collected.
        if report.outcome in ("failed", "skipped") and self.config is not None:
            path = (Path(self.config.rootpath) / report.fspath).resolve()
            self.unsound_collection.setdefault(path, report.outcome)

    @pytest.hookimpl(tryfirst=True)
    def pytest_collection_modifyitems(self, session, config, items):
        # tryfirst: this sees every collected item before -k, -m, --deselect,
        # --lf or --sw narrow the run.
        problems = []
        collected = set()
        for item in items:
            reference = self.reference_of(item)
            collected.add(reference)
            markers = list(item.iter_markers("finding"))
            linked = self.python_tests.get(reference)
            if not markers:
                if linked is not None:
                    problems.append(f"{reference} is linked to {linked['id']} but has no @finding marker")
                continue
            identities = [marker.args[0] if len(marker.args) == 1 and not marker.kwargs else None for marker in markers]
            if len(identities) != 1 or not isinstance(identities[0], str):
                problems.append(f"{reference}: use exactly one @finding(<id>)")
                continue
            identity = identities[0]
            entry = self.entries.get(identity)
            if entry is None:
                problems.append(f"{reference}: unknown finding id {identity!r}")
                continue
            if entry["test"] != reference:
                problems.append(f"{reference} claims {identity} ({entry['status']}), but the register links {entry['test']!r} to it")
                continue
            own = [name for name in ("xfail", "skip", "skipif") if item.get_closest_marker(name)]
            if own:
                problems.append(f"{reference}: registered tests may not carry their own {'/'.join(own)} marker; the register status decides")
                continue
            if entry["status"] in XFAIL_STATUSES:
                item.add_marker(pytest.mark.xfail(strict=True, raises=DefectStillPresent,
                                                  reason=f"{identity} is registered as {entry['status']}; once this check passes, set the entry to passing ({RULES_REFERENCE})"))
            elif entry["status"] not in PASSING_STATUSES:
                problems.append(f"{reference}: {identity} has status {entry['status']}, which links no test")
                continue
            self.linked_items[item.nodeid] = entry
        problems += self.missing_tests(config, collected)
        if problems:
            self.refuse(config, problems)

    def refuse(self, config, problems: list[str]) -> None:
        """Stop the run with a usage error that names every problem."""
        message = f"Audit register binding failed ({RULES_REFERENCE}):\n  " + "\n  ".join(problems)
        workeroutput = getattr(config, "workeroutput", None)
        if workeroutput is not None:
            # An xdist worker: its usage error never reaches the controller's
            # terminal, so hand the message over for pytest_testnodedown.
            workeroutput[WORKER_ERROR_KEY] = message
        raise pytest.UsageError(message)

    def argument_roots(self, config) -> tuple[list[Path], list[Path]]:
        """Paths named by the run's arguments: (every argument's path, whole-path arguments only)."""
        every, whole = [], []
        for argument in config.args:
            text = str(argument)
            candidate = Path(text.split("::", 1)[0])
            if not candidate.is_absolute():
                candidate = Path(config.invocation_params.dir) / candidate
            candidate = candidate.resolve()
            every.append(candidate)
            if "::" not in text:
                whole.append(candidate)
        return every, whole

    def missing_tests(self, config, collected: set) -> list[str]:
        """Every registered test under the run's paths must exist; under whole-path arguments it must also be collected.

        The existence check is static, so it holds even when -k, --lf or a
        ::-selector narrows the run. Collection is checked for directory and
        whole-file arguments only, and not under --lf, which skips whole files.
        """
        every, whole = self.argument_roots(config)
        check_collection = not config.getoption("lf", False)
        problems, parsed = [], {}
        for reference, entry in sorted(self.python_tests.items()):
            path = (self.root / reference.partition("::")[0]).resolve()
            if not _within(path, every):
                continue
            reason = python_test_defined(self.root, reference, entry["id"], parsed)
            if reason:
                problems.append(reason)
                continue
            if not check_collection or reference in collected or not _within(path, whole):
                continue
            outcome = self.unsound_collection.get(path)
            if outcome == "failed":
                continue  # its own collection error already fails the run, with the traceback
            why = ("its module was skipped during collection (a module-level pytest.skip or importorskip)" if outcome == "skipped"
                   else "check the file, class and function names against pytest's patterns, any conftest collect_ignore, and --ignore")
            problems.append(f"{entry['id']}: registered test {reference} was not collected: {why}; registered checks must run")
        return problems

    def pytest_deselected(self, items):
        self.deselected.update(item.nodeid for item in items)

    @pytest.hookimpl(trylast=True)
    def pytest_collection_finish(self, session):
        # A registered item that left the run without being deselected (by -k,
        # -m, --deselect, --lf or --sw, which all report deselection) was
        # silently dropped, for example by a later collection hook.
        final = {item.nodeid for item in session.items}
        dropped = sorted(nodeid for nodeid in self.linked_items if nodeid not in final and nodeid not in self.deselected)
        if dropped:
            self.refuse(session.config, [f"registered test {nodeid} was dropped from the run without being deselected" for nodeid in dropped])
        self.selected = {nodeid for nodeid in self.linked_items if nodeid in final}

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node, error):
        # xdist controller only: print a worker's register usage error once.
        message = (getattr(node, "workeroutput", None) or {}).get(WORKER_ERROR_KEY)
        if message and message not in self.worker_errors:
            self.worker_errors.append(message)
            reporter = self.config.pluginmanager.get_plugin("terminalreporter") if self.config else None
            if reporter is not None:
                reporter.write_line(f"ERROR: {message}", red=True)

    # --- running ----------------------------------------------------------

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_call(self, item):
        global _ACTIVE_TALLY
        if item.nodeid not in self.linked_items:
            return (yield)
        tally = self.tallies[item.nodeid] = _Tally()
        previous, _ACTIVE_TALLY = _ACTIVE_TALLY, tally
        try:
            return (yield)
        finally:
            _ACTIVE_TALLY = previous

    @pytest.hookimpl(hookwrapper=True, tryfirst=True)
    def pytest_runtest_makereport(self, item, call):
        # tryfirst on a wrapper makes it the outermost one, so this sees the
        # report after the xfail plugin has rewritten it.
        outcome = yield
        entry = self.linked_items.get(item.nodeid)
        if entry is None:
            return
        report = outcome.get_result()
        problem = self.report_problem(entry, item, call, report)
        if problem:
            report.outcome = "failed"
            report.__dict__.pop("wasxfail", None)
            report.longrepr = f"Registered test for {entry['id']} ({entry['status']}): {problem} ({RULES_REFERENCE})"
        if call.when == "call" or report.outcome != "passed":
            self.finished.add(item.nodeid)

    def report_problem(self, entry, item, call, report) -> str | None:
        """Why this phase's result breaks the register's rules, or None."""
        status, when = entry["status"], call.when
        excinfo = call.excinfo
        tally = self.tallies.get(item.nodeid) if when == "call" else None
        if hasattr(report, "wasxfail"):
            if excinfo is not None and excinfo.errisinstance(pytest.xfail.Exception):
                return f"it called pytest.xfail({excinfo.value.msg!r}); only the register status may make a check an expected failure"
            if status not in XFAIL_STATUSES:
                return "it was reported as an expected failure, but its status runs it as a plain test"
            if excinfo is None or not excinfo.errisinstance(DefectStillPresent):
                return "it was reported as an expected failure without raising DefectStillPresent"
            if when != "call":
                return (f"DefectStillPresent was raised during {when} ({excinfo.value}); "
                        "assert the corrected behaviour in the test body, not in a fixture")
            if tally is None or tally.failed == 0:
                return "it raised DefectStillPresent without a failing assert_corrected call; use assert_corrected for the corrected behaviour"
            return None
        if report.skipped:
            longrepr = report.longrepr
            reason = longrepr[2] if isinstance(longrepr, tuple) and len(longrepr) == 3 else longrepr
            return f"it was skipped ({reason}); registered tests must run"
        if when == "call" and report.passed and status in PASSING_STATUSES:
            if tally is None or tally.held == 0:
                return "it passed without calling assert_corrected; a passing check must assert the corrected behaviour"
            if tally.failed:
                return (f"{tally.failed} assert_corrected call(s) reported the defect, but the test caught DefectStillPresent and passed; "
                        "a passing check must not swallow its own corrected-behaviour assertion")
        return None

    # --- finishing --------------------------------------------------------

    def pytest_sessionfinish(self, session, exitstatus):
        # Every selected registered test must have produced a result. Skipped
        # for runs that do not execute tests, for runs that already failed or
        # stopped, and on xdist workers (each runs only its share).
        config = session.config
        if exitstatus != 0 or hasattr(config, "workerinput"):
            return
        if any(config.getoption(name, False) for name in ("collectonly", "setuponly", "setupplan")):
            return
        self.unfinished = sorted(self.selected - self.finished)
        if self.unfinished:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED

    def pytest_terminal_summary(self, terminalreporter):
        counts = Counter(entry["status"] for entry in self.entries.values())
        parts = ", ".join(f"{counts[status]} {status}" for status in STATUS_ORDER if counts[status])
        terminalreporter.write_line(f"audit register: {len(self.entries)} entries ({parts}); rules in {RULES_REFERENCE}")
        for nodeid in self.unfinished:
            terminalreporter.write_line(f"audit register: FAILED registered test {nodeid} was selected but never ran to a result", red=True)


def install(config, register_path: Path = REGISTER_PATH, root: Path = ROOT) -> RegisterBinding:
    """Register the binding once per pytest process."""
    config.addinivalue_line("markers", MARKER_HELP)
    existing = config.pluginmanager.get_plugin(PLUGIN_NAME)
    if existing is not None:
        return existing
    try:
        binding = RegisterBinding(register_path, root)
    except RegisterError as error:
        raise pytest.UsageError(str(error)) from None
    binding.config = config
    config.pluginmanager.register(binding, PLUGIN_NAME)
    return binding
