"""Closure receipts: bind every recorded closure to the run that proved it (REGISTER.md, "Closure receipts").

SESSION-TOOL01. The November-17 repair-record generator (finalize.py, now retired) parsed saved text logs and
then hashed the current source, so old green logs could certify changed, even invalid, source that no recorded
command had run. A closure is now recorded only by running its checks:

* ``python scripts/record_closure.py record <entry-id>`` runs the entry's strict test itself (pytest, or Vitest
  for a frontend case, together with its legacy check), and any audit probe or extra check it is given. It writes
  one receipt, docs/audits/2026-11-29/receipts/<entry-id>.json, with every command, its exit status, the test node
  IDs and their outcomes, the time, and the inputs hash. The inputs hash covers every staged file outside the
  receipts directory (its mode, object ID and path). It is taken before the first command and checked again after
  the last. The recorder refuses an open or unknown entry, a run that exits otherwise than required, inputs that
  change during the run, and any unstaged or untracked file outside the receipts directory. Receipt files may be
  dirty, so recording one receipt never changes the inputs of another. Nothing is ever read from a saved log.
* ``python scripts/record_closure.py check`` is the CI check, run with two commits checked out. It fails when a
  closure that is new or changed in HEAD, or a receipt that changed in HEAD, is not bound to HEAD's inputs; when a
  closed entry has no valid receipt; when a receipt belongs to no closed entry; or when a legacy check is cleared
  without "deleted with code" evidence. The binding (audit_register.py) also runs every closed entry's strict test
  in every suite run, so a later regression fails there.
* ``static_problems`` is the suite's own check (test_closure_receipts.py) that every closed entry in the working
  tree carries a valid receipt. It needs no git history.

A receipt shows that the recorder ran the check on exactly these inputs. It cannot stop anyone from writing a
false receipt by hand: CI re-runs every closed entry's strict test, and the reviewer and tester record again.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shlex
import subprocess
import sys
import tempfile
import time
from typing import Callable

import audit_register


ROOT = audit_register.ROOT
REGISTER_FILE = "docs/audits/2026-11-29/register.json"
RECEIPTS_DIRECTORY = "docs/audits/2026-11-29/receipts"
SCHEMA_VERSION = 1
RECEIPT_FIELDS = ("schema_version", "entry", "status", "test", "legacy_check", "closed_by", "inputs", "recorded_at", "profile", "runs")
RUN_FIELDS = ("role", "command", "expect", "exit_status", "started_at", "seconds", "nodes", "files", "output_sha256", "output_tail")
INPUT_FIELDS = ("sha256", "files")
PROFILE_FIELDS = ("python", "system", "machine")
# The entry fields a receipt is recorded for. A change to any of them is a new closure that needs a new receipt.
ENTRY_LINKS = ("status", "test", "legacy_check", "closed_by")
ROLES = ("test", "probe", "check")
EXIT_ZERO, EXIT_NONZERO = "exit 0", "non-zero exit"
OUTCOMES = frozenset({"passed", "failed", "error", "skipped", "xfailed", "xpassed"})
SHA256 = re.compile(r"^[0-9a-f]{64}$")
DELETED_WITH_CODE = re.compile(r"\bdeleted with code\b", re.IGNORECASE)
TAIL_LINES, TAIL_CHARACTERS = 25, 2000
PLUGIN = "round_robin_receipt_plugin"
OUTCOMES_VARIABLE = "ROUND_ROBIN_RECEIPT_OUTCOMES"
# Written to a temporary directory for one recorded pytest run: the final outcome of every test node.
PLUGIN_SOURCE = '''"""Written by backend/tests/register/receipts.py for one recorded run: the outcome of every test node."""
import json
import os

_OUTCOMES = {}


def pytest_runtest_logreport(report):
    known = _OUTCOMES.get(report.nodeid)
    if report.failed:
        _OUTCOMES[report.nodeid] = "failed" if report.when == "call" else "error"
    elif report.skipped and known is None:
        _OUTCOMES[report.nodeid] = "xfailed" if hasattr(report, "wasxfail") else "skipped"
    elif report.when == "call" and known is None:
        _OUTCOMES[report.nodeid] = "xpassed" if hasattr(report, "wasxfail") else "passed"


def pytest_sessionfinish(session, exitstatus):
    with open(os.environ["ROUND_ROBIN_RECEIPT_OUTCOMES"], "w", encoding="utf-8") as handle:
        json.dump({"nodes": _OUTCOMES}, handle)
'''


class ReceiptError(Exception):
    """The recorder refuses, or the check cannot read what it needs."""


# --- the inputs hash -----------------------------------------------------------

def is_receipt_path(path: str) -> bool:
    """Whether a repository path is inside the receipts directory, the only part the inputs hash leaves out."""
    return path.startswith(RECEIPTS_DIRECTORY + "/")


def _raw(path: str) -> bytes:
    return path.encode("utf-8", "surrogateescape")


def inputs_digest(manifest) -> tuple[str, int]:
    """sha256 over the (mode, object ID, path) of every file outside the receipts directory, sorted by path.

    manifest holds (mode, object ID, path) triples, as git ls-tree lists them. Returns the hex digest and the
    number of files it covers.
    """
    digest, count = hashlib.sha256(), 0
    for mode, oid, path in sorted(manifest, key=lambda item: _raw(item[2])):
        if is_receipt_path(path):
            continue
        digest.update(f"{mode} {oid} ".encode() + _raw(path) + b"\0")
        count += 1
    return digest.hexdigest(), count


def _git(root: Path, *arguments: str) -> bytes:
    try:
        result = subprocess.run(["git", "-C", str(root), *arguments], capture_output=True)
    except FileNotFoundError:
        raise ReceiptError("git is not installed, and receipts are bound to git's staged tree") from None
    if result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()[:500]
        raise ReceiptError(f"git {' '.join(arguments)} failed: {detail}")
    return result.stdout


def tree_manifest(root: Path, tree: str) -> list[tuple[str, str, str]]:
    """The (mode, object ID, path) of every file in a tree."""
    manifest = []
    for record in _git(root, "ls-tree", "-r", "-z", "--full-tree", tree).split(b"\0"):
        if record:
            meta, _, path = record.partition(b"\t")
            mode, _kind, oid = meta.decode().split(" ")
            manifest.append((mode, oid, path.decode("utf-8", "surrogateescape")))
    return manifest


def staged_manifest(root: Path) -> list[tuple[str, str, str]]:
    """The files of the index: the tree that a commit made now would hold."""
    try:
        tree = _git(root, "write-tree").decode().strip()
    except ReceiptError as error:
        raise ReceiptError(f"the index cannot be written as a tree (unmerged entries?): {error}") from None
    return tree_manifest(root, tree)


def staged_inputs(root: Path) -> tuple[str, int]:
    """The inputs hash of the index."""
    return inputs_digest(staged_manifest(root))


def dirty_inputs(root: Path) -> list[str]:
    """Paths outside the receipts directory that are untracked or differ between the index and the working tree.

    Staged changes are fine: the inputs hash covers the index. The user's global excludes file is ignored, so
    only the repository's own ignore rules decide what is not an input.
    """
    output = _git(root, "-c", f"core.excludesFile={os.devnull}", "status", "--porcelain=v1", "-z",
                  "--untracked-files=all", "--ignore-submodules=none")
    records, dirty, index = output.split(b"\0"), [], 0
    while index < len(records):
        record = records[index]
        index += 1
        if not record:
            continue
        state, path = record[:2].decode(), record[3:].decode("utf-8", "surrogateescape")
        if state[0] in "RC":
            index += 1  # a rename or copy lists its source path next
        if not is_receipt_path(path) and (state == "??" or state[1] != " "):
            dirty.append(path)
    return dirty


# --- validating receipts -----------------------------------------------------------

def _timestamp(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def satisfied(run: dict) -> bool:
    """Whether a run exited as it was required to before it started."""
    return (run["exit_status"] == 0) == (run["expect"] == EXIT_ZERO)


def _node_reference(node: str) -> str:
    """The register reference of a recorded test node: a pytest node ID without its parameters, or a frontend reference."""
    return node if node.startswith("frontend/") else node.split("[", 1)[0]


def node_problems(entry: dict, runs: list[dict]) -> list[str]:
    """Whether the test runs ran the entry's test (which must pass) and its legacy check (which must still reproduce)."""
    nodes = {}
    for run in runs:
        if run["role"] == "test":
            nodes.update(run["nodes"])
    problems = []
    for role, reference in (("test", entry["test"]), ("legacy check", entry["legacy_check"])):
        if reference is None:
            continue
        # Vitest has no expected-failure outcome: registeredTest reports a reproducing legacy check as passed.
        required = "xfailed" if role == "legacy check" and audit_register.is_python_test(reference) else "passed"
        outcomes = sorted({outcome for node, outcome in nodes.items() if _node_reference(node) == reference})
        if not outcomes:
            problems.append(f"its {role} {reference} did not run")
        elif outcomes != [required]:
            problems.append(f"its {role} {reference} must be {required}, but it was {', '.join(outcomes)}")
    return problems


def _run_problems(label: str, index: int, run) -> list[str]:
    where = f"{label}: run {index + 1}"
    if not isinstance(run, dict) or tuple(run) != RUN_FIELDS:
        return [f"{where}: fields must be exactly {', '.join(RUN_FIELDS)} in that order"]
    problems = []
    if run["role"] not in ROLES:
        problems.append(f"{where}: role must be one of {', '.join(ROLES)}")
    if not isinstance(run["command"], list) or not run["command"] or not all(isinstance(item, str) and item for item in run["command"]):
        problems.append(f"{where}: command must be a non-empty list of arguments")
    if run["expect"] not in (EXIT_ZERO, EXIT_NONZERO) or (run["role"] != "probe" and run["expect"] != EXIT_ZERO):
        problems.append(f"{where}: expect must be '{EXIT_ZERO}', or '{EXIT_NONZERO}' for a probe whose defect is gone")
    if type(run["exit_status"]) is not int:
        problems.append(f"{where}: exit_status must be an integer")
    elif run["expect"] in (EXIT_ZERO, EXIT_NONZERO) and not satisfied(run):
        problems.append(f"{where}: it exited {run['exit_status']}, but a receipt records only runs that exit as required ({run['expect']})")
    if not _timestamp(run["started_at"]):
        problems.append(f"{where}: started_at must be an ISO 8601 time with its offset")
    if type(run["seconds"]) not in (int, float) or run["seconds"] < 0:
        problems.append(f"{where}: seconds must be a non-negative number")
    if not isinstance(run["nodes"], dict) or not all(isinstance(node, str) and outcome in OUTCOMES for node, outcome in run["nodes"].items()):
        problems.append(f"{where}: nodes must map test node IDs to outcomes ({', '.join(sorted(OUTCOMES))})")
    elif run["role"] != "test" and run["nodes"]:
        problems.append(f"{where}: only a test run records test nodes")
    if not isinstance(run["files"], dict) or not all(isinstance(path, str) and isinstance(value, str) and SHA256.match(value) for path, value in run["files"].items()):
        problems.append(f"{where}: files must map the command's files outside the inputs to their sha256")
    if not isinstance(run["output_sha256"], str) or not SHA256.match(run["output_sha256"]):
        problems.append(f"{where}: output_sha256 must be a sha256 hex digest")
    if not isinstance(run["output_tail"], str):
        problems.append(f"{where}: output_tail must be a string")
    return problems


def receipt_problems(receipt, entry: dict) -> list[str]:
    """Why a receipt does not prove the closure its register entry records, or [] when it does."""
    label = f"{RECEIPTS_DIRECTORY}/{entry['id']}.json"
    if not isinstance(receipt, dict) or tuple(receipt) != RECEIPT_FIELDS:
        return [f"{label}: fields must be exactly {', '.join(RECEIPT_FIELDS)} in that order"]
    problems = []
    if receipt["schema_version"] != SCHEMA_VERSION:
        problems.append(f"{label}: schema_version must be {SCHEMA_VERSION}")
    if receipt["entry"] != entry["id"]:
        problems.append(f"{label}: it is the receipt of {receipt['entry']!r}, not of {entry['id']}")
    stale = [field for field in ENTRY_LINKS if receipt[field] != entry[field]]
    if stale:
        problems.append(f"{label}: it was recorded for {', '.join(f'{field} {receipt[field]!r}' for field in stale)}, but the register now has "
                        f"{', '.join(f'{field} {entry[field]!r}' for field in stale)}; record it again")
    inputs = receipt["inputs"]
    if (not isinstance(inputs, dict) or tuple(inputs) != INPUT_FIELDS or not isinstance(inputs["sha256"], str)
            or not SHA256.match(inputs["sha256"]) or type(inputs["files"]) is not int or inputs["files"] < 1):
        problems.append(f"{label}: inputs must hold the sha256 of the tested inputs and the number of files it covers")
    if not _timestamp(receipt["recorded_at"]):
        problems.append(f"{label}: recorded_at must be an ISO 8601 time with its offset")
    profile = receipt["profile"]
    if not isinstance(profile, dict) or tuple(profile) != PROFILE_FIELDS or not all(isinstance(value, str) and value for value in profile.values()):
        problems.append(f"{label}: profile must name the {', '.join(PROFILE_FIELDS)} the run used")
    runs = receipt["runs"]
    if not isinstance(runs, list) or not runs:
        return problems + [f"{label}: runs must list at least one run that proves the closure"]
    run_problems = [problem for index, run in enumerate(runs) for problem in _run_problems(label, index, run)]
    if run_problems:
        return problems + run_problems
    if entry["test"] is None and any(run["role"] == "test" for run in runs):
        problems.append(f"{label}: {entry['id']} links no test, so its receipt holds probe or check runs only")
    return problems + [f"{label}: {problem}" for problem in node_problems(entry, runs)]


def _receipt_set_problems(entries: list[dict], receipts: dict[str, bytes | None]) -> tuple[list[str], dict[str, dict]]:
    """Every closed entry needs one valid receipt, and every receipt needs a closed entry.

    receipts maps a path relative to the receipts directory to its content (None for something that is not a
    file). Returns the problems and the receipts that are valid, by entry ID.
    """
    closed = {entry["id"]: entry for entry in entries if entry["status"] in audit_register.CLOSED_STATUSES}
    problems, valid = [], {}
    for name in sorted(receipts):
        if not (name.endswith(".json") and name[:-5] in closed and receipts[name] is not None):
            problems.append(f"{RECEIPTS_DIRECTORY}/{name}: belongs to no closed entry. A receipt is kept only while its entry is closed, "
                            "so delete it with the change that re-opens the entry")
    for identity, entry in closed.items():
        content = receipts.get(f"{identity}.json")
        if content is None:
            problems.append(f"{identity} is {entry['status']} but has no receipt: record it with `python scripts/record_closure.py record {identity}` "
                            "on the staged tree that closes it (REGISTER.md, Closure receipts)")
            continue
        try:
            receipt = json.loads(content)
        except ValueError:
            problems.append(f"{RECEIPTS_DIRECTORY}/{identity}.json: not valid JSON")
            continue
        found = receipt_problems(receipt, entry)
        problems += found
        if not found:
            valid[identity] = receipt
    return problems, valid


def static_problems(root: Path = ROOT) -> list[str]:
    """The suite's check on the working tree: every closed entry carries a valid receipt, and nothing else is there."""
    root = Path(root)
    try:
        register = audit_register.load_register(root / REGISTER_FILE)
    except audit_register.RegisterError as error:
        return [str(error)]
    directory = root / RECEIPTS_DIRECTORY
    receipts = {}
    if directory.is_dir():
        for path in sorted(directory.iterdir()):
            if not path.name.startswith("."):  # an ignored dotfile such as .DS_Store is never committed
                receipts[path.name] = path.read_bytes() if path.is_file() else None
    return _receipt_set_problems(register["entries"], receipts)[0]


# --- the CI check -----------------------------------------------------------

def _tree(root: Path, revision: str) -> str:
    try:
        return _git(root, "rev-parse", "--verify", "--quiet", f"{revision}^{{tree}}").decode().strip()
    except ReceiptError:
        raise ReceiptError(f"{revision} names no commit or tree in {root}") from None


def _parent_tree(root: Path, head: str) -> str | None:
    """The tree of head's first parent; None for a root commit, whose closures are all new."""
    try:
        commit = _git(root, "rev-parse", "--verify", "--quiet", f"{head}^{{commit}}").decode().strip()
    except ReceiptError:
        raise ReceiptError(f"{head} is not a commit, so it has no parent to compare with: give --base") from None
    header = _git(root, "cat-file", "commit", commit).split(b"\n\n", 1)[0].decode("utf-8", "replace")
    parents = [line.split()[1] for line in header.splitlines() if line.startswith("parent ")]
    if not parents:
        return None
    if subprocess.run(["git", "-C", str(root), "cat-file", "-e", f"{parents[0]}^{{commit}}"], capture_output=True).returncode:
        raise ReceiptError(f"the parent of {head} ({parents[0][:12]}) is not in this clone: check out two commits "
                           "(actions/checkout with fetch-depth: 2)")
    return _tree(root, parents[0])


def _blob(root: Path, oid: str) -> bytes:
    return _git(root, "cat-file", "blob", oid)


def _entries_at(root: Path, files: dict[str, str]) -> dict[str, dict]:
    """The register's entries in a tree, by ID; empty when it has no readable register (all its closures are new)."""
    oid = files.get(REGISTER_FILE)
    if oid is None:
        return {}
    try:
        data = json.loads(_blob(root, oid))
    except ValueError:
        return {}
    entries = data.get("entries") if isinstance(data, dict) else None
    return {entry["id"]: entry for entry in entries or [] if isinstance(entry, dict) and isinstance(entry.get("id"), str)}


def closure_changed(before: dict | None, after: dict) -> bool:
    """Whether an entry closed in the later tree closes anew: it was absent or open before, or what it is closed for changed."""
    return before is None or before.get("status") not in audit_register.CLOSED_STATUSES or any(before.get(field) != after[field] for field in ENTRY_LINKS)


def check(root: Path = ROOT, base: str | None = None, head: str = "HEAD") -> tuple[list[str], str]:
    """Compare two trees (by default HEAD and its first parent). Returns the problems and a summary line."""
    root = Path(root)
    head_tree = _tree(root, head)
    base_tree = _tree(root, base) if base is not None else _parent_tree(root, head)
    manifest = tree_manifest(root, head_tree)
    digest, count = inputs_digest(manifest)
    head_files = {path: oid for _mode, oid, path in manifest}
    base_files = {path: oid for _mode, oid, path in tree_manifest(root, base_tree)} if base_tree else {}
    if REGISTER_FILE not in head_files:
        return [f"{head} has no {REGISTER_FILE}"], ""
    try:
        register = json.loads(_blob(root, head_files[REGISTER_FILE]))
    except ValueError:
        return [f"{head}'s {REGISTER_FILE} is not valid JSON"], ""
    structure = audit_register.structural_problems(register)
    if structure:
        return [f"{head}'s register breaks its rules: {problem}" for problem in structure], ""
    prefix = RECEIPTS_DIRECTORY + "/"
    receipts = {path[len(prefix):]: _blob(root, oid) for path, oid in sorted(head_files.items()) if path.startswith(prefix)}
    problems, valid = _receipt_set_problems(register["entries"], receipts)
    before = _entries_at(root, base_files)
    entries = {entry["id"]: entry for entry in register["entries"]}
    fresh = 0
    for identity, receipt in sorted(valid.items()):
        path = f"{prefix}{identity}.json"
        new_closure = closure_changed(before.get(identity), entries[identity])
        if not (new_closure or base_files.get(path) != head_files[path]):
            continue
        fresh += 1
        if receipt["inputs"]["sha256"] != digest:
            why = "its closure is new or changed" if new_closure else "its receipt changed"
            problems.append(f"{identity}: {why} in {head}, but its receipt was recorded on other inputs (sha256 {receipt['inputs']['sha256'][:16]}; "
                            f"{head} has {digest[:16]}). Record it on exactly the staged tree that is committed, and amend nothing outside "
                            f"{RECEIPTS_DIRECTORY} afterwards")
    for identity, entry in sorted(entries.items()):
        earlier = before.get(identity) or {}
        if earlier.get("legacy_check") and entry["legacy_check"] is None and not DELETED_WITH_CODE.search(entry["evidence"] or ""):
            problems.append(f"{identity}: its legacy check {earlier['legacy_check']} was cleared, but its evidence does not say 'deleted with code'. "
                            "Clear it only in the change that deletes the legacy code, with evidence that says so and names the deleting item "
                            "(REGISTER.md)")
    closed = sum(entry["status"] in audit_register.CLOSED_STATUSES for entry in entries.values())
    summary = (f"closure receipts: {closed} closed entries, {len(valid)} valid receipts; {fresh} closures or receipts new in {head}, "
               f"which must bind its inputs (sha256 {digest[:16]}, {count} files outside {RECEIPTS_DIRECTORY})")
    return problems, summary


# --- recording -----------------------------------------------------------

class _Display:
    """Commands and output as a receipt shows them: no machine-specific paths.

    A path into the audit kit is shown relative to the kit, as the register's own probe paths are.
    """

    KIT = re.compile(r"[^\s'\"]*/\.local/audit-2026-11-29/")

    def __init__(self, root: Path, scratch: Path):
        pairs = []
        for path, label in ((scratch, "<tmp>"), (root, "<repo>"), (Path.home(), "~")):
            pairs += [(str(path.resolve()), label), (str(path), label)]
        self.pairs = pairs

    def text(self, value: str) -> str:
        value = self.KIT.sub("<kit>/", value)
        for old, new in self.pairs:
            value = value.replace(old, new)
        return value

    def command(self, argv: list[str]) -> list[str]:
        return ["python" if index == 0 and argument == sys.executable else self.text(argument) for index, argument in enumerate(argv)]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _environment(scratch: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    """The recorded command's environment: the caller's, without pytest overrides, and with caches kept out of the inputs."""
    environment = {key: value for key, value in os.environ.items() if key not in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS")}
    environment.update(PYTHONDONTWRITEBYTECODE="1", HYPOTHESIS_STORAGE_DIRECTORY=str(scratch / "hypothesis"))
    environment.update(extra or {})
    return environment


def _execute(root: Path, role: str, argv: list[str], environment: dict[str, str], expect: str, display: _Display, timeout: float,
             nodes: Callable[[], dict[str, str]] = dict, files: dict[str, str] | None = None) -> dict:
    started, begin = _now(), time.monotonic()
    try:
        result = subprocess.run(argv, cwd=root, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
    except FileNotFoundError:
        raise ReceiptError(f"the {role} command {argv[0]} was not found") from None
    except subprocess.TimeoutExpired:
        raise ReceiptError(f"the {role} `{shlex.join(display.command(argv))}` did not finish within {timeout:g} s") from None
    output = result.stdout
    tail = display.text("\n".join(output.decode("utf-8", "replace").splitlines()[-TAIL_LINES:]))[-TAIL_CHARACTERS:]
    return {"role": role, "command": display.command(argv), "expect": expect, "exit_status": result.returncode, "started_at": started,
            "seconds": round(time.monotonic() - begin, 3), "nodes": dict(sorted(nodes().items())), "files": files or {},
            "output_sha256": hashlib.sha256(output).hexdigest(), "output_tail": tail}


def _pytest_run(root: Path, references: list[str], scratch: Path, display: _Display, timeout: float) -> dict:
    plugins = scratch / "plugins"
    plugins.mkdir(exist_ok=True)
    (plugins / f"{PLUGIN}.py").write_text(PLUGIN_SOURCE, encoding="utf-8")
    outcomes = scratch / "pytest-outcomes.json"
    search = [str(plugins)] + ([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH") else [])
    environment = _environment(scratch, {"PYTHONPATH": os.pathsep.join(search), OUTCOMES_VARIABLE: str(outcomes)})
    argv = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", PLUGIN, *references]

    def nodes() -> dict[str, str]:
        return json.loads(outcomes.read_text(encoding="utf-8"))["nodes"] if outcomes.is_file() else {}

    return _execute(root, "test", argv, environment, EXIT_ZERO, display, timeout, nodes)


def js_pattern(title: str) -> str:
    """A JavaScript regular expression that matches exactly this test title (Vitest's --testNamePattern)."""
    return "^" + re.sub(r"[\\^$.*+?()[\]{}|/]", lambda match: "\\" + match.group(0), title) + "$"


def vitest_command(reference: str, report: Path) -> list[str]:
    """The Vitest run of one registered frontend case, which writes a JSON report."""
    relative, _, title = reference.partition("::")
    return ["pnpm", "--dir", "frontend", "exec", "vitest", "run", Path(relative).relative_to("frontend").as_posix(),
            "--testNamePattern", js_pattern(title), "--reporter=json", f"--outputFile={report}"]


def vitest_outcome(report: dict, reference: str) -> str | None:
    """A registered frontend case's outcome in a Vitest JSON report, or None when it did not run."""
    relative, _, title = reference.partition("::")
    for result in report.get("testResults", []):
        if Path(str(result.get("name", ""))).as_posix().endswith("/" + relative):
            for case in result.get("assertionResults", []):
                if case.get("title") == title and not case.get("ancestorTitles"):
                    return {"passed": "passed", "failed": "failed"}.get(case.get("status"), "skipped")
    return None


def _vitest_run(root: Path, reference: str, scratch: Path, display: _Display, timeout: float) -> dict:
    report = scratch / "vitest-report.json"
    report.unlink(missing_ok=True)

    def nodes() -> dict[str, str]:
        outcome = vitest_outcome(json.loads(report.read_text(encoding="utf-8")), reference) if report.is_file() else None
        return {reference: outcome} if outcome else {}

    return _execute(root, "test", vitest_command(reference, report), _environment(scratch), EXIT_ZERO, display, timeout, nodes)


def _command_run(root: Path, role: str, command: str, expect: str, tracked: set[str], scratch: Path, display: _Display, timeout: float) -> dict:
    argv = shlex.split(command)
    if not argv:
        raise ReceiptError(f"an empty {role} command")
    if argv[0] in ("python", "python3"):
        argv[0] = sys.executable
    files = {}
    for argument in argv[1:]:
        candidate = Path(argument) if os.path.isabs(argument) else root / argument
        try:
            if not candidate.is_file():
                continue
            resolved = candidate.resolve()
            relative = resolved.relative_to(root).as_posix() if resolved.is_relative_to(root) else None
            if relative not in tracked:  # a file the inputs hash does not cover, such as a kit probe outside the repository
                files[display.text(str(candidate))] = hashlib.sha256(resolved.read_bytes()).hexdigest()
        except OSError:
            continue  # not a path (for example the code of python -c)
    return _execute(root, role, argv, _environment(scratch), expect, display, timeout, files=files)


def record(root: Path, identity: str, *, probes=(), failing_probes=(), checks=(), timeout: float = 3600,
           log: Callable[[str], None] = print) -> Path:
    """Run an entry's checks on the staged inputs and write its receipt. Raises ReceiptError, writing nothing, on any refusal."""
    root = Path(root).resolve()
    top = Path(_git(root, "rev-parse", "--show-toplevel").decode().strip()).resolve()
    if top != root:
        raise ReceiptError(f"record from the top level of the git work tree ({top}), not from {root}")
    try:
        register = audit_register.load_register(root / REGISTER_FILE)
    except audit_register.RegisterError as error:
        raise ReceiptError(str(error)) from None
    entry = next((item for item in register["entries"] if item["id"] == identity), None)
    if entry is None:
        raise ReceiptError(f"{identity} is not an entry of {REGISTER_FILE}")
    if entry["status"] not in audit_register.CLOSED_STATUSES:
        raise ReceiptError(f"{identity} is {entry['status']}. A receipt proves a closure: flip the entry to its closed status "
                           "and stage it, then record")
    if entry["test"] is None and not (probes or failing_probes or checks):
        raise ReceiptError(f"{identity} links no test, so name the run that proves its closure with --probe, --probe-fails or --run")
    dirty = dirty_inputs(root)
    if dirty:
        raise ReceiptError("files outside the receipts directory are unstaged or untracked, so the run would not test what is committed. "
                           "Stage or remove them first: " + ", ".join(dirty[:20]) + (f" and {len(dirty) - 20} more" if len(dirty) > 20 else ""))
    manifest = staged_manifest(root)
    tracked = {path for _mode, _oid, path in manifest}
    start = inputs_digest(manifest)
    log(f"recording {identity} ({entry['status']}) on the staged inputs, sha256 {start[0][:16]} ({start[1]} files)")
    with tempfile.TemporaryDirectory(prefix="round-robin-receipt-") as directory:
        scratch = Path(directory)
        display = _Display(root, scratch)
        planned: list[Callable[[], dict]] = []
        if entry["test"] is not None:
            python = [reference for reference in (entry["test"], entry["legacy_check"]) if reference and audit_register.is_python_test(reference)]
            frontend = [reference for reference in (entry["test"], entry["legacy_check"]) if reference and not audit_register.is_python_test(reference)]
            if python:
                planned.append(lambda: _pytest_run(root, python, scratch, display, timeout))
            planned += [lambda reference=reference: _vitest_run(root, reference, scratch, display, timeout) for reference in frontend]
        for role, commands, expect in (("probe", probes, EXIT_ZERO), ("probe", failing_probes, EXIT_NONZERO), ("check", checks, EXIT_ZERO)):
            planned += [lambda role=role, command=command, expect=expect: _command_run(root, role, command, expect, tracked, scratch, display, timeout)
                        for command in commands]
        runs = []
        for step in planned:
            run = step()
            runs.append(run)
            log(f"{'PASS' if satisfied(run) else 'FAIL'} {run['role']} (exit {run['exit_status']}, {run['expect']} required): {shlex.join(run['command'])}")
            if not satisfied(run):
                raise ReceiptError(f"the {run['role']} `{shlex.join(run['command'])}` exited {run['exit_status']} ({run['expect']} required), "
                                   f"so no receipt is written. Its output ends:\n{run['output_tail']}")
    missing = node_problems(entry, runs)
    if missing:
        raise ReceiptError(f"{identity}: {'; '.join(missing)}, so no receipt is written")
    changed = dirty_inputs(root)
    if changed or staged_inputs(root) != start:
        raise ReceiptError("the tested inputs changed during the run" + (f" ({', '.join(changed[:20])})" if changed else " (the index changed)")
                           + ", so the results belong to no single set of inputs and no receipt is written")
    receipt = {"schema_version": SCHEMA_VERSION, "entry": identity, **{field: entry[field] for field in ENTRY_LINKS},
               "inputs": {"sha256": start[0], "files": start[1]}, "recorded_at": _now(),
               "profile": {"python": platform.python_version(), "system": platform.system(), "machine": platform.machine()}, "runs": runs}
    problems = receipt_problems(receipt, entry)
    if problems:
        raise ReceiptError("; ".join(problems))
    path = root / RECEIPTS_DIRECTORY / f"{identity}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_name(f".{path.name}.{os.getpid()}.pending")
    pending.write_text(json.dumps(receipt, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(pending, path)
    return path


# --- command line (scripts/record_closure.py) -----------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo", type=Path, default=ROOT, help="the repository's top level (default: the one holding this script)")
    parser = argparse.ArgumentParser(prog="record_closure.py", description="Record or check the receipts that bind each register closure "
                                     "to the run that proved it (docs/audits/2026-11-29/REGISTER.md, Closure receipts).")
    actions = parser.add_subparsers(dest="action", required=True)
    recording = actions.add_parser("record", parents=[common], help="run a closed entry's checks on the staged inputs and write its receipt")
    recording.add_argument("entry", help="the register entry ID, already flipped to its closed status and staged")
    recording.add_argument("--probe", action="append", default=[], metavar="COMMAND", help="an audit probe to run, which must exit 0")
    recording.add_argument("--probe-fails", action="append", default=[], metavar="COMMAND",
                           help="an audit probe that demonstrated the defect and must now exit non-zero (for example, its target is gone)")
    recording.add_argument("--run", action="append", default=[], metavar="COMMAND", help="another check to bind, such as Tier 0, which must exit 0")
    recording.add_argument("--timeout", type=float, default=3600, help="seconds each command may take (default: 3600)")
    checking = actions.add_parser("check", parents=[common], help="CI: every closure in --head carries a receipt bound to its inputs")
    checking.add_argument("--base", help="the tree to compare with (default: the first parent of --head)")
    checking.add_argument("--head", default="HEAD", help="the commit or tree to check (default: HEAD)")
    args = parser.parse_args(argv)
    try:
        if args.action == "record":
            path = record(args.repo, args.entry, probes=args.probe, failing_probes=args.probe_fails, checks=args.run, timeout=args.timeout)
            print(f"wrote {path.relative_to(Path(args.repo).resolve()).as_posix()}")
            return 0
        problems, summary = check(args.repo, args.base, args.head)
    except ReceiptError as error:
        print(f"{'REFUSED' if args.action == 'record' else 'closure check failed'}: {error}", file=sys.stderr)
        return 1
    if summary:
        print(summary)
    for problem in problems:
        print(f"FAIL {problem}")
    return 1 if problems else 0
