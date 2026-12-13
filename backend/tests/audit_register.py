"""Bind the tracked audit register to pytest (docs/audits/2026-11-29/REGISTER.md).

The register (docs/audits/2026-11-29/register.json, schema version 2) holds one
entry per audit finding, plus three sections that are never counted as
findings: milestones, re-enable gates and live checks. An entry's status
decides how pytest treats the test it links:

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

An entry may also name a legacy_check: the check, bound to legacy code, of a
finding that the redesign supersedes instead of patching. The binding runs a
legacy check as xfail(strict=True, raises=DefectStillPresent) whatever the
entry's status, under the expected-failure rules above, until the item that
deletes that legacy code deletes the check and clears the field.

The binding fails closed. A run stops with a usage error when the register
breaks its structural rules, a test names an unknown finding, a test claims an
entry that links it neither as its test nor as its legacy check (so no third
test can share a finding; a test whose path is not under the root is never
linked), a registered test file or function is gone or has lost its @finding
marker, a registered test carries its own xfail or skip marker, a test is
linked to an entry whose status links no test, a registered test under a
collected path was not collected (name patterns, collect_ignore or a module
level skip), or a registered test was dropped from the run without being
deselected. A registered test that skips at run time is reported as failed,
and a run that ends without a result for every selected registered test fails.
"""

from __future__ import annotations

import ast
from collections import Counter
from dataclasses import dataclass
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
SCHEMA_VERSION = 2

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
# A legacy check belongs to a superseded-by-redesign entry, or to one re-opened
# from it, whose legacy code still exists and still has the defect.
LEGACY_CHECK_STATUSES = frozenset({"superseded-by-redesign", "expected-failure", "requires-live-conformance"})
SEVERITIES = ("critical", "high", "medium", "low")
ENTRY_FIELDS = (
    "id", "source", "title", "severity", "class", "fix_order", "status", "test", "legacy_check", "probes",
    "location", "audit_status", "theme", "evidence", "live_check", "item_key", "closed_by", "notes",
)
PYTHON_TEST = re.compile(r"^backend/tests/[A-Za-z0-9_/.-]+\.py::[A-Za-z_]\w*(?:::[A-Za-z_]\w*)?$")
FRONTEND_TEST = re.compile(r"^frontend/tests/[A-Za-z0-9_/.-]+\.test\.tsx?::[^'\"`\\\n]+$")
IDENTITY = re.compile(r"^(?:[a-z][a-z0-9]*(?:-[a-z0-9]+)*-\d+|SESSION-[A-Z]+(?:-\d+|\d+))$")
# A master-plan item key (.local/fix-cycle/plan/master.json), for example x-budget-admission-1.
ITEM_KEY = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

# The register's class field is the audit's text, verbatim. Its kind is the
# IMPROVEMENT_PLAN 7.2 class (a, a1, a2, b, c) or the kit's disposition for a group.
GROUP_DISPOSITIONS = {
    "fix when the module is touched, or delete with it": "fix-or-delete",
    "unverified-low: reproduce first": "unverified-low",
    "see severity": "see-severity",
}
CLASS_KIND = re.compile(r"^(a1|a2|a|b|c)(?=$|[\s(:-])")

# Closure mapping for deleted code: the recorded decisions under which the
# programme deletes code, as removed-with-subsystem evidence must name them.
DELETION_DECISIONS = {
    "D2": re.compile(r"\bD2\b"),
    "D5": re.compile(r"\bD5\b"),
    "legacy-engine retirement": re.compile(r"\blegacy-engine retirement\b", re.IGNORECASE),
    "legacy-UI retirement": re.compile(r"\blegacy-UI retirement\b", re.IGNORECASE),
}
REMOVABLE_LOW_KINDS = frozenset({"fix-or-delete", "unverified-low"})
# A class (c) finding's subsystem, from its qualifier (c-visual, c (research), ...). D3 and D4 keep
# research and hosted mode off and delete nothing, so their (c) findings are fixed where the fix is
# contained or become re-enable gates (IMPROVEMENT_PLAN 7.1); only D2 deletes a (c) subsystem.
C_SUBSYSTEM = re.compile(r"^c(?:-|\s*\()(visual|research|hosted)\b")
KEPT_SUBSYSTEMS = {"research": "D3", "hosted": "D4"}
SUBSYSTEM_DECISION = {"visual": "D2"}
# An unverified low's reproduction at the deleting item's base: a sentence that starts "Reproduced at",
# so "Not reproduced at ..." does not count, or the note that its target was already absent there.
REPRODUCTION_NOTE = re.compile(r"(?:^|[.;]\s+)Reproduced at\b|(?<![Nn]ot )\b[Aa]lready absent\b")

# Sections that are never counted as findings: name -> (fields in order, statuses, id pattern).
SECTIONS = {
    "milestones": (("id", "title", "condition", "status", "recorded_by", "evidence"),
                   ("open", "reached", "blocked"), re.compile(r"^(?:M\d+|MR-(?:0a|0b|\d+))$")),
    "gates": (("id", "subsystem", "title", "findings", "condition", "status", "cleared_by", "evidence"),
              ("open", "cleared"), re.compile(r"^G-(?:research|hosted)-\d+$")),
    "live_checks": (("id", "finding", "what", "live_check", "settled_by", "status", "evidence"),
                    ("requires-live-conformance", "passing", "failed"), re.compile(r"^LC-\d+$")),
}
GATE_SUBSYSTEMS = ("research", "hosted")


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
    """Mark a test as the executable check of one register entry (its test or its legacy check)."""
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


def class_kind(value: str) -> str | None:
    """The kind of a register class: a, a1, a2, b or c, or a group disposition such as unverified-low."""
    for prefix, kind in GROUP_DISPOSITIONS.items():
        if value.startswith(prefix):
            return kind
    match = CLASS_KIND.match(value)
    return match.group(1) if match else None


def is_check_reference(reference: Any) -> bool:
    return isinstance(reference, str) and bool(PYTHON_TEST.match(reference) or FRONTEND_TEST.match(reference))


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _key(value: Any) -> bool:
    return isinstance(value, str) and bool(ITEM_KEY.match(value))


def reassignment_noted(entry: dict) -> bool:
    """Whether notes record that another item than the owner closed the entry."""
    pattern = rf"\breassigned from {re.escape(entry['item_key'])} to {re.escape(entry['closed_by'])}(?![\w-])"
    return isinstance(entry["notes"], str) and re.search(pattern, entry["notes"], re.IGNORECASE) is not None


def structural_problems(data: Any) -> list[str]:
    """Check the rules every entry and section row must meet whatever the run collects."""
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        return ["the register must be an object with an entries list"]
    problems = []
    if data.get("schema_version") != SCHEMA_VERSION:
        problems.append(f"schema_version must be {SCHEMA_VERSION}, the version whose rules {RULES_REFERENCE} states")
    problems += _entry_problems(data["entries"])
    entries = {entry["id"]: entry for entry in data["entries"]
               if isinstance(entry, dict) and tuple(entry) == ENTRY_FIELDS and isinstance(entry["id"], str)}
    return problems + _section_problems(data, entries)


def _entry_problems(entries: list) -> list[str]:
    problems, seen, links = [], set(), {}
    for index, entry in enumerate(entries):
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
        status, test, legacy = entry["status"], entry["test"], entry["legacy_check"]
        if status not in STATUSES:
            problems.append(f"{label}: unknown status {status!r}")
            continue
        if entry["severity"] not in SEVERITIES:
            problems.append(f"{label}: unknown severity {entry['severity']!r}")
        for field in ("source", "title", "class", "location", "audit_status"):
            if not _text(entry[field]):
                problems.append(f"{label}: {field} must be a non-empty string")
        kind = class_kind(entry["class"]) if _text(entry["class"]) else None
        if _text(entry["class"]) and kind is None:
            problems.append(f"{label}: class {entry['class']!r} names no IMPROVEMENT_PLAN 7.2 class or kit disposition")
        if entry["fix_order"] is not None and (type(entry["fix_order"]) is not int or entry["fix_order"] < 1):
            problems.append(f"{label}: fix_order must be null or a positive integer")
        if not isinstance(entry["probes"], list) or not all(isinstance(path, str) and path and not path.startswith("/") and ".." not in Path(path).parts for path in entry["probes"]):
            problems.append(f"{label}: probes must be a list of relative paths")
        for field in ("theme", "evidence", "live_check", "closed_by", "notes"):
            if entry[field] is not None and not _text(entry[field]):
                problems.append(f"{label}: {field} must be null or a non-empty string")
        if test is not None and not is_check_reference(test):
            problems.append(f"{label}: malformed test reference {test!r}")
        if status in TEST_REQUIRED and test is None:
            problems.append(f"{label}: status {status} requires a linked test")
        if status in TEST_FORBIDDEN and test is not None:
            problems.append(f"{label}: status {status} links no test; remove the test reference")
        if legacy is not None:
            if not is_check_reference(legacy):
                problems.append(f"{label}: malformed legacy_check reference {legacy!r}")
            elif legacy == test:
                problems.append(f"{label}: legacy_check must name the legacy-bound check, not the entry's own test")
            if status not in LEGACY_CHECK_STATUSES:
                problems.append(f"{label}: status {status} cannot keep a legacy_check; a legacy check belongs to a superseded-by-redesign "
                                "entry (or one re-opened from it), and the item that deletes its legacy code deletes it")
        for role, reference in (("test", test), ("legacy check", legacy if legacy != test else None)):
            if isinstance(reference, str):
                if reference in links:
                    problems.append(f"{label}: its {role} {reference} is already linked to {links[reference]}; one check belongs to one entry")
                links.setdefault(reference, identity)
        if status in EVIDENCE_REQUIRED and entry["evidence"] is None:
            problems.append(f"{label}: status {status} requires an evidence link")
        if status in CLOSED_STATUSES and entry["closed_by"] is None:
            problems.append(f"{label}: closed status {status} requires closed_by")
        if status in OPEN_STATUSES and entry["closed_by"] is not None:
            problems.append(f"{label}: open status {status} cannot have closed_by")
        if _text(entry["closed_by"]) and not _key(entry["closed_by"]):
            problems.append(f"{label}: closed_by must be the key of the master-plan item that closed the entry; "
                            "its commit or pull request goes in evidence")
        if status == "requires-live-conformance" and entry["live_check"] is None:
            problems.append(f"{label}: requires-live-conformance must name its live_check")
        if status in CLOSED_STATUSES and entry["live_check"] is not None:
            problems.append(f"{label}: closed status {status} keeps no live_check; the closing item moves a live half that is still "
                            "unsettled to a live_checks row, which notes name, and records a live result that settled it in evidence")
        if not _key(entry["item_key"]):
            problems.append(f"{label}: item_key must be the key of the master-plan item that owns the entry")
        elif _text(entry["closed_by"]) and entry["closed_by"] != entry["item_key"] and not reassignment_noted(entry):
            problems.append(f"{label}: closed by {entry['closed_by']}, not by its owner {entry['item_key']}; a closure by another item "
                            f"records 'Reassigned from {entry['item_key']} to {entry['closed_by']}' and the reason in notes")
        if status == "removed-with-subsystem":
            problems += _removal_problems(label, entry, kind)
    return problems


def _removal_problems(label: str, entry: dict, kind: str | None) -> list[str]:
    """The closure mapping for deleted code (REGISTER.md)."""
    if kind == "b":
        return [f"{label}: a class (b) finding never closes as removed-with-subsystem; it closes as superseded-by-redesign "
                "on its new-path test, even when its item also deletes the legacy code"]
    if kind != "c" and not (kind in REMOVABLE_LOW_KINDS and entry["severity"] == "low"):
        return [f"{label}: removed-with-subsystem is only for class (c) findings and for lows marked "
                "'fix when the module is touched, or delete with it' or 'unverified-low: reproduce first'"]
    qualifier = C_SUBSYSTEM.match(entry["class"]) if kind == "c" else None
    subsystem = qualifier.group(1) if qualifier else None
    if subsystem in KEPT_SUBSYSTEMS:
        return [f"{label}: a class (c) {subsystem} finding never closes as removed-with-subsystem: {KEPT_SUBSYSTEMS[subsystem]} keeps that "
                "subsystem off and deletes nothing, so the finding is fixed where the fix is contained or carried by a re-enable gate"]
    evidence, problems = entry["evidence"] or "", []
    if _text(entry["closed_by"]) and entry["closed_by"] not in evidence:
        problems.append(f"{label}: removed-with-subsystem evidence must name the deleting item, {entry['closed_by']}")
    named = [decision for decision, pattern in DELETION_DECISIONS.items() if pattern.search(evidence)]
    if not named:
        problems.append(f"{label}: removed-with-subsystem evidence must name the recorded decision that deleted the code: "
                        f"{', '.join(DELETION_DECISIONS)}")
    elif subsystem in SUBSYSTEM_DECISION and SUBSYSTEM_DECISION[subsystem] not in named:
        problems.append(f"{label}: a class (c) {subsystem} finding is deleted only under {SUBSYSTEM_DECISION[subsystem]}, which its "
                        "removed-with-subsystem evidence must name")
    if entry["audit_status"] == "unverified-low" and not REPRODUCTION_NOTE.search(evidence):
        problems.append(f"{label}: an unverified low closes as removed-with-subsystem only with its reproduction at the deleting item's "
                        "base (a sentence that starts 'Reproduced at ...') or the note that its target was 'already absent'; "
                        "a low that does not reproduce closes as not-reproducible")
    return problems


def _section_problems(data: dict, entries: dict[str, dict]) -> list[str]:
    problems = []
    for name, (fields, statuses, pattern) in SECTIONS.items():
        rows = data.get(name)
        if not isinstance(rows, list):
            problems.append(f"{name} must be a list (an empty one while it has no rows)")
            continue
        seen = set()
        for index, row in enumerate(rows):
            identity = row.get("id") if isinstance(row, dict) else None
            label = f"{name} {identity if isinstance(identity, str) else f'row {index}'}"
            if not isinstance(row, dict) or tuple(row) != fields:
                problems.append(f"{label}: fields must be exactly {', '.join(fields)} in that order")
                continue
            if not isinstance(identity, str) or not pattern.match(identity):
                problems.append(f"{label}: malformed id")
            elif identity in seen:
                problems.append(f"{label}: duplicate id")
            seen.add(identity)
            if row["status"] not in statuses:
                problems.append(f"{label}: unknown status {row['status']!r}; use {', '.join(statuses)}")
                continue
            if row["evidence"] is not None and not _text(row["evidence"]):
                problems.append(f"{label}: evidence must be null or a non-empty string")
            problems += {"milestones": _milestone_problems, "gates": _gate_problems, "live_checks": _live_check_problems}[name](label, row, entries)
    return problems


def _milestone_problems(label: str, row: dict, entries: dict[str, dict]) -> list[str]:
    problems = [f"{label}: {field} must be a non-empty string" for field in ("title", "condition") if not _text(row[field])]
    if row["recorded_by"] is not None and not _key(row["recorded_by"]):
        problems.append(f"{label}: recorded_by must be null or a master-plan item key")
    if row["status"] != "open" and (row["recorded_by"] is None or row["evidence"] is None):
        problems.append(f"{label}: a {row['status']} milestone needs recorded_by and evidence")
    return problems


def _gate_problems(label: str, row: dict, entries: dict[str, dict]) -> list[str]:
    problems = [f"{label}: {field} must be a non-empty string" for field in ("title", "condition") if not _text(row[field])]
    if row["subsystem"] not in GATE_SUBSYSTEMS:
        problems.append(f"{label}: subsystem must be one of {', '.join(GATE_SUBSYSTEMS)}")
    elif isinstance(row["id"], str) and not row["id"].startswith(f"G-{row['subsystem']}-"):
        problems.append(f"{label}: a {row['subsystem']} gate's id starts with G-{row['subsystem']}-")
    findings = row["findings"]
    if not isinstance(findings, list) or not findings or not all(isinstance(item, str) for item in findings) or len(set(findings)) != len(findings):
        problems.append(f"{label}: findings must list the entries whose checks carry the gate, each once")
        findings = []
    unknown = [item for item in findings if item not in entries]
    if unknown:
        problems.append(f"{label}: cites unknown findings {unknown}")
    if row["status"] == "cleared":
        if not _key(row["cleared_by"]) or row["evidence"] is None:
            problems.append(f"{label}: a cleared gate needs cleared_by (the item that cleared it) and evidence")
        still_open = [item for item in findings if item in entries and entries[item]["status"] in OPEN_STATUSES]
        if still_open:
            problems.append(f"{label}: cleared while its findings {still_open} are still open")
    elif row["cleared_by"] is not None:
        problems.append(f"{label}: an open gate cannot have cleared_by")
    return problems


def _live_check_problems(label: str, row: dict, entries: dict[str, dict]) -> list[str]:
    problems = [f"{label}: {field} must be a non-empty string" for field in ("what", "live_check") if not _text(row[field])]
    if not _key(row["settled_by"]):
        problems.append(f"{label}: settled_by must name the blocked-live item that settles it")
    if row["status"] != "requires-live-conformance" and row["evidence"] is None:
        problems.append(f"{label}: a {row['status']} live check needs the recorded live result in evidence")
    entry = entries.get(row["finding"]) if isinstance(row["finding"], str) else None
    if entry is None:
        problems.append(f"{label}: cites unknown finding {row['finding']!r}")
    elif isinstance(row["id"], str) and not re.search(rf"\b{re.escape(row['id'])}(?![\w-])", entry["notes"] or ""):
        problems.append(f"{label}: the notes of {row['finding']} must name this live check ({row['id']})")
    return problems


def summary_lines(data: dict) -> list[str]:
    """The run summary: entries by status, then the sections, which are never counted as findings."""
    entries = data["entries"]
    counts = Counter(entry["status"] for entry in entries)
    parts = ", ".join(f"{counts[status]} {status}" for status in STATUS_ORDER if counts[status])
    sections = []
    for name, (_, statuses, _) in SECTIONS.items():
        rows = Counter(row["status"] for row in data[name])
        detail = ", ".join(f"{rows[status]} {status}" for status in statuses if rows[status])
        sections.append(f"{name} {sum(rows.values())}" + (f" ({detail})" if detail else ""))
    legacy = sum(1 for entry in entries if entry["legacy_check"] is not None)
    return [f"audit register: {len(entries)} entries ({parts}); rules in {RULES_REFERENCE}",
            f"audit register sections (not findings): {', '.join(sections)}; legacy checks {legacy}"]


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


def python_test_defined(root: Path, reference: str, identity: str, cache: dict | None = None, kind: str = "test") -> str | None:
    """Return why a registered pytest function (a test or a legacy check) is missing, or None when it exists."""
    relative, _, selector = reference.partition("::")
    path = root / relative
    if not path.is_file():
        return f"{identity}: registered {kind} file {relative} does not exist"
    body = _module_body(path, {} if cache is None else cache)
    if body is None:
        return f"{identity}: registered {kind} file {relative} cannot be parsed"
    scope: list[ast.stmt] = body
    *classes, function = selector.split("::")
    for name in classes:
        container = next((node for node in scope if isinstance(node, ast.ClassDef) and node.name == name), None)
        if container is None:
            return f"{identity}: registered {kind} class {relative}::{name} does not exist"
        scope = container.body
    node = next((node for node in scope if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function), None)
    if node is None:
        return f"{identity}: registered {kind} {reference} does not exist"
    for decorator in node.decorator_list:
        if (isinstance(decorator, ast.Call) and _callee(decorator.func) == "finding" and len(decorator.args) == 1
                and not decorator.keywords and isinstance(decorator.args[0], ast.Constant) and decorator.args[0].value == identity):
            return None
    return f"{identity}: registered {kind} {reference} lacks @finding({identity!r})"


# Vitest modifiers that skip, narrow or invert cases. A registered frontend file
# may not use them anywhere, because any of them can stop a registered case from
# running (or, for .only, every other case in the file).
FRONTEND_FORBIDDEN = re.compile(r"\.(?:skip|skipIf|runIf|only|todo|fails|concurrent|sequential)\b|\bdescribe\s*[.(]")


def frontend_test_defined(root: Path, reference: str, identity: str) -> str | None:
    """Return why a registered Vitest case (a test or a legacy check) is missing, or None when it exists."""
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


def link_role(entry: dict, reference: str | None) -> str | None:
    """How the register links a collected check to the entry it claims: "test", "legacy" or None (not linked).

    reference is None when the binding computed none for the item (its path is not under the root,
    for example through a symlinked directory), and an entry's unset link is null, so a None
    reference never matches: it is unlinked, and the run stops (docs/adr/0001).
    """
    if reference is None:
        return None
    if entry["test"] is not None and reference == entry["test"]:
        return "test"
    if entry["legacy_check"] is not None and reference == entry["legacy_check"]:
        return "legacy"
    return None


@dataclass(frozen=True)
class _Link:
    """A collected registered test: its entry, its role (test or legacy check) and how it must run."""

    entry: dict
    role: str  # "test" or "legacy"
    expected: bool  # runs as xfail(strict=True, raises=DefectStillPresent)

    @property
    def noun(self) -> str:
        return "legacy check" if self.role == "legacy" else "test"


class RegisterBinding:
    """Pytest plugin that applies register statuses to linked tests and legacy checks."""

    def __init__(self, register_path: Path = REGISTER_PATH, root: Path = ROOT):
        self.root = Path(root).resolve()
        self.register_path = Path(register_path)
        self.register = load_register(self.register_path)
        self.entries = {entry["id"]: entry for entry in self.register["entries"]}
        # register-style reference -> (entry, role) for every pytest check the register links
        self.python_links: dict[str, tuple[dict, str]] = {
            reference: (entry, role) for entry in self.entries.values()
            for role, reference in (("test", entry["test"]), ("legacy", entry["legacy_check"])) if is_python_test(reference)}
        self.config: pytest.Config | None = None
        self.linked_items: dict[str, _Link] = {}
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
            linked = self.python_links.get(reference)
            if not markers:
                if linked is not None:
                    entry, role = linked
                    as_legacy = " as its legacy check" if role == "legacy" else ""
                    problems.append(f"{reference} is linked to {entry['id']}{as_legacy} but has no @finding marker")
                continue
            label = reference or item.nodeid
            identities = [marker.args[0] if len(marker.args) == 1 and not marker.kwargs else None for marker in markers]
            if len(identities) != 1 or not isinstance(identities[0], str):
                problems.append(f"{label}: use exactly one @finding(<id>)")
                continue
            identity = identities[0]
            entry = self.entries.get(identity)
            if entry is None:
                problems.append(f"{label}: unknown finding id {identity!r}")
                continue
            role = link_role(entry, reference)
            if role is None:
                links = [f"{entry['test']!r}" if entry["test"] else "", f"{entry['legacy_check']!r} as its legacy check" if entry["legacy_check"] else ""]
                outside = (f"; its path is not under the register's root {self.root}, so the register cannot link it"
                           if reference is None else "")
                problems.append(f"{label} claims {identity} ({entry['status']}), but the register links "
                                f"{' and '.join(link for link in links if link) or 'no test'} to it{outside}")
                continue
            own = [name for name in ("xfail", "skip", "skipif") if item.get_closest_marker(name)]
            if own:
                problems.append(f"{reference}: registered tests may not carry their own {'/'.join(own)} marker; the register status decides")
                continue
            if role == "legacy":
                link = _Link(entry, "legacy", expected=True)
                item.add_marker(pytest.mark.xfail(strict=True, raises=DefectStillPresent, reason=(
                    f"the legacy check of {identity} ({entry['status']}): the legacy code keeps the defect, which the redesign supersedes "
                    f"instead of patching, until the item that deletes that code deletes this check ({RULES_REFERENCE})")))
            elif entry["status"] in XFAIL_STATUSES:
                link = _Link(entry, "test", expected=True)
                item.add_marker(pytest.mark.xfail(strict=True, raises=DefectStillPresent,
                                                  reason=f"{identity} is registered as {entry['status']}; once this check passes, set the entry to passing ({RULES_REFERENCE})"))
            elif entry["status"] in PASSING_STATUSES:
                link = _Link(entry, "test", expected=False)
            else:
                problems.append(f"{reference}: {identity} has status {entry['status']}, which links no test")
                continue
            self.linked_items[item.nodeid] = link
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
        """Every registered test and legacy check under the run's paths must exist; under whole-path arguments it must also be collected.

        The existence check is static, so it holds even when -k, --lf or a
        ::-selector narrows the run. Collection is checked for directory and
        whole-file arguments only, and not under --lf, which skips whole files.
        """
        every, whole = self.argument_roots(config)
        check_collection = not config.getoption("lf", False)
        problems, parsed = [], {}
        for reference, (entry, role) in sorted(self.python_links.items()):
            noun = "legacy check" if role == "legacy" else "test"
            path = (self.root / reference.partition("::")[0]).resolve()
            if not _within(path, every):
                continue
            reason = python_test_defined(self.root, reference, entry["id"], parsed, kind=noun)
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
            problems.append(f"{entry['id']}: registered {noun} {reference} was not collected: {why}; registered checks must run")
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
            self.refuse(session.config, [f"registered {self.linked_items[nodeid].noun} {nodeid} was dropped from the run without being deselected"
                                         for nodeid in dropped])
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
        link = self.linked_items.get(item.nodeid)
        if link is None:
            return
        report = outcome.get_result()
        problem = self.report_problem(link, item, call, report)
        if problem:
            report.outcome = "failed"
            report.__dict__.pop("wasxfail", None)
            label = "Legacy check" if link.role == "legacy" else "Registered test"
            report.longrepr = f"{label} for {link.entry['id']} ({link.entry['status']}): {problem} ({RULES_REFERENCE})"
        if call.when == "call" or report.outcome != "passed":
            self.finished.add(item.nodeid)

    def report_problem(self, link: _Link, item, call, report) -> str | None:
        """Why this phase's result breaks the register's rules, or None."""
        when = call.when
        excinfo = call.excinfo
        tally = self.tallies.get(item.nodeid) if when == "call" else None
        if hasattr(report, "wasxfail"):
            if excinfo is not None and excinfo.errisinstance(pytest.xfail.Exception):
                return f"it called pytest.xfail({excinfo.value.msg!r}); only the register status may make a check an expected failure"
            if not link.expected:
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
        if when == "call" and report.passed and not link.expected:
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
        for line in summary_lines(self.register):
            terminalreporter.write_line(line)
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
