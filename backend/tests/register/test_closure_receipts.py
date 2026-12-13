"""Closure receipts: every recorded closure is bound to the run that proved it (SESSION-TOOL01; REGISTER.md, Closure receipts).

The acceptance of x-session-tool01, as plain tests. The register links one check to each finding, and
SESSION-TOOL01's is test_register_process.py::test_the_repair_record_generator_refuses_stale_logs. Most of these
tests drive the real recorder and CI check, scripts/record_closure.py, against a scratch git repository that
uses the real binding (register_support.ClosureProject). None of them runs on this repository's own git
history: the suite also runs in exported copies that have none.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import subprocess

from hypothesis import given, settings, strategies as st
import pytest

import audit_register
from audit_register import ROOT
import receipts
from register_support import CLOSURE_ENTRY, CLOSURE_FIX, CLOSURE_RECEIPTS, CLOSURE_TEST_REFERENCE, ClosureProject, closure_entry


RECEIPTS_PREFIX = "docs/audits/2026-11-29/receipts/"
OTHER_INPUTS = "recorded on other inputs"


def recorded(project: ClosureProject, *arguments: str) -> dict:
    result = project.record(*arguments)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(project.receipt_path().read_text())


def closed_commit(tmp_path, files=None) -> ClosureProject:
    """The one commit a work item makes: the fix, the register flip and the receipt recorded on exactly that tree."""
    project = ClosureProject(tmp_path, files=files)
    project.fix_and_flip()
    recorded(project)
    project.commit("fix alpha [probe-item]")
    return project


# --- the repository's own register -------------------------------------------------------

def test_every_closed_entry_in_the_register_carries_its_receipt():
    assert receipts.static_problems(ROOT) == []
    closed = sorted(entry["id"] for entry in audit_register.load_register()["entries"] if entry["status"] in audit_register.CLOSED_STATUSES)
    assert closed and sorted(path.stem for path in (ROOT / receipts.RECEIPTS_DIRECTORY).glob("*.json")) == closed


def test_ci_checks_the_receipts_with_two_commits_checked_out():
    workflow = (ROOT / ".github" / "workflows" / "verification.yml").read_text(encoding="utf-8")
    jobs = re.split(r"(?m)^  (?=[\w-]+:\s*$)", workflow.split("\njobs:\n", 1)[1])
    [job] = [job for job in jobs if "python scripts/record_closure.py check" in job]
    assert re.search(r"uses: actions/checkout@v4\n\s+with:\n(?:\s+[\w-]+: .+\n)*?\s+fetch-depth: 2\n", job), job
    assert "ref: ${{ github.event.pull_request.head.sha || github.sha }}" in job, "a pull request is checked on its own last commit"


# --- acceptance (1): an earlier green receipt followed by a source change fails ------------------------------

def test_an_earlier_green_receipt_followed_by_a_source_change_fails_the_closure_check(tmp_path):
    project = ClosureProject(tmp_path)
    project.fix_and_flip()
    recorded(project)
    project.write("src/sample.py", CLOSURE_FIX + "# changed after the green run\n")
    project.commit("fix alpha [probe-item]")
    check = project.check()
    assert check.returncode == 1, check.stdout
    assert f"FAIL {CLOSURE_ENTRY}: its closure is new or changed in HEAD, but its receipt was {OTHER_INPUTS}" in check.stdout


# --- acceptance (2): a receipt with exit status 1, or a missing receipt, is refused ------------------------------

DAMAGE = {
    "exit status 1": (lambda receipt: receipt["runs"][0].update(exit_status=1), "run 1: it exited 1, but a receipt records only runs that exit as required"),
    "a failed test node": (lambda receipt: receipt["runs"][0]["nodes"].update({CLOSURE_TEST_REFERENCE: "failed"}),
                           f"its test {CLOSURE_TEST_REFERENCE} must be passed, but it was failed"),
    "no run of the test": (lambda receipt: receipt["runs"][0].update(nodes={}), f"its test {CLOSURE_TEST_REFERENCE} did not run"),
    "another test": (lambda receipt: receipt.update(test="backend/tests/test_sample.py::test_other"), "it was recorded for test"),
    "an unknown field": (lambda receipt: receipt.update(log="pytest-release.log"), "fields must be exactly"),
}


@pytest.mark.parametrize("damage", sorted(DAMAGE))
def test_a_receipt_that_does_not_prove_its_closure_is_refused(tmp_path, damage):
    project = ClosureProject(tmp_path)
    project.fix_and_flip()
    receipt = recorded(project)
    change, message = DAMAGE[damage]
    change(receipt)
    project.receipt_path().write_text(json.dumps(receipt))
    project.commit("fix alpha [probe-item]")
    check = project.check()
    assert check.returncode == 1 and message in check.stdout, check.stdout
    assert any(message in problem for problem in receipts.static_problems(project.root))


def test_a_closure_without_a_receipt_is_refused(tmp_path):
    project = ClosureProject(tmp_path)
    project.fix_and_flip()
    project.commit("fix alpha [probe-item], without a receipt")
    check = project.check()
    expected = f"{CLOSURE_ENTRY} is passing but has no receipt: record it with `python scripts/record_closure.py record {CLOSURE_ENTRY}`"
    assert check.returncode == 1 and f"FAIL {expected}" in check.stdout, check.stdout
    assert receipts.static_problems(project.root) == [next(line[5:] for line in check.stdout.splitlines() if line.startswith("FAIL "))]


def test_the_recorder_writes_no_receipt_after_a_failing_run(tmp_path):
    project = ClosureProject(tmp_path)
    project.set_entry(closure_entry("passing"))  # flipped, but the defect is still there
    project.git("add", "-A")
    result = project.record()
    assert result.returncode == 1
    assert "REFUSED: the test `python -m pytest -q -p no:cacheprovider" in result.stderr and "exited 1 (exit 0 required)" in result.stderr
    assert "alpha still reproduces" in result.stderr  # the run's own output, not a saved log
    assert not project.receipt_path().exists()


@pytest.mark.parametrize("flag, exit_status, written", [
    ("--probe", 0, True), ("--probe", 3, False), ("--probe-fails", 3, True), ("--probe-fails", 0, False), ("--run", 1, False)])
def test_a_probe_or_check_is_recorded_only_when_it_exits_as_declared(tmp_path, flag, exit_status, written):
    project = ClosureProject(tmp_path)
    project.fix_and_flip()
    result = project.record(flag, f"python -c 'raise SystemExit({exit_status})'")
    assert (result.returncode == 0) is written and project.receipt_path().exists() is written, result.stderr
    if written:
        run = json.loads(project.receipt_path().read_text())["runs"][1]
        assert run["role"] == "probe" and run["exit_status"] == exit_status
        assert run["expect"] == (receipts.EXIT_NONZERO if flag == "--probe-fails" else receipts.EXIT_ZERO)
        assert run["command"] == ["python", "-c", f"raise SystemExit({exit_status})"]


def test_a_kit_probe_outside_the_repository_is_bound_by_its_hash_and_shown_relative_to_the_kit(tmp_path):
    probe = tmp_path / "owner" / ".local" / "audit-2026-11-29" / "probes" / "audit" / "verify" / "alpha" / "probe.py"
    probe.parent.mkdir(parents=True)
    probe.write_text("print('defect gone at', __file__)\n")
    project = ClosureProject(tmp_path)
    project.fix_and_flip()
    run = recorded(project, "--probe", f"python {probe}")["runs"][1]
    shown = "<kit>/probes/audit/verify/alpha/probe.py"
    assert run["command"] == ["python", shown] and run["files"] == {shown: hashlib.sha256(probe.read_bytes()).hexdigest()}
    assert run["output_tail"] == f"defect gone at {shown}" and str(tmp_path) not in project.receipt_path().read_text()


def test_an_entry_without_a_test_records_the_run_that_proves_it(tmp_path):
    project = ClosureProject(tmp_path)
    project.set_entry(closure_entry("not-reproducible", test=None, evidence="The reproduction attempt shows the defect is gone."))
    project.git("add", "-A")
    refused = project.record()
    assert refused.returncode == 1 and "links no test, so name the run that proves its closure" in refused.stderr
    receipt = recorded(project, "--probe", "python -c 'print(\"defect gone\")'")
    assert [run["role"] for run in receipt["runs"]] == ["probe"] and receipt["runs"][0]["output_tail"] == "defect gone"
    assert receipts.receipt_problems(receipt, closure_entry("not-reproducible", test=None)) == []


@pytest.mark.parametrize("case", ["an open entry", "an unknown entry", "a subdirectory", "a directory outside git", "a broken register"])
def test_the_recorder_refuses_what_is_not_a_closure(tmp_path, case):
    project = ClosureProject(tmp_path)
    if case == "an open entry":
        result, expected = project.record(), f"{CLOSURE_ENTRY} is expected-failure. A receipt proves a closure"
    elif case == "an unknown entry":
        result, expected = project.record(identity="beta-finding-2"), "beta-finding-2 is not an entry of"
    elif case == "a subdirectory":
        result, expected = project.recorder("record", CLOSURE_ENTRY, repo=project.root / "src"), "record from the top level of the git work tree"
    elif case == "a directory outside git":
        (tmp_path / "plain").mkdir()
        result, expected = project.recorder("record", CLOSURE_ENTRY, repo=tmp_path / "plain"), "not a git repository"
    else:
        project.write("docs/audits/2026-11-29/register.json", "{\"entries\": [")
        project.git("add", "-A")
        result, expected = project.record(), "is unreadable"
    assert result.returncode == 1 and expected in result.stderr, result.stderr
    assert not project.receipt_path().exists()


@pytest.mark.parametrize("command, expected", [
    ("no-such-program-for-receipts --version", "the check command no-such-program-for-receipts was not found"),
    ("", "an empty check command"),
])
def test_a_run_that_cannot_start_writes_no_receipt(tmp_path, command, expected):
    project = ClosureProject(tmp_path)
    project.fix_and_flip()
    result = project.record("--run", command)
    assert result.returncode == 1 and expected in result.stderr, result.stderr
    assert not project.receipt_path().exists()


def test_a_run_that_does_not_finish_in_time_is_refused(tmp_path):
    display = receipts._Display(tmp_path, tmp_path / "scratch")
    with pytest.raises(receipts.ReceiptError, match=r"the check `python -c 'import time; time.sleep\(30\)'` did not finish within 0.5 s"):
        receipts._command_run(tmp_path, "check", "python -c 'import time; time.sleep(30)'", receipts.EXIT_ZERO, set(), tmp_path, display, 0.5)


# --- acceptance (3): a clean run records exactly one receipt ------------------------------

def test_a_clean_run_records_exactly_one_receipt(tmp_path):
    project = ClosureProject(tmp_path)
    project.fix_and_flip()
    before = project.status()
    receipt = recorded(project)
    assert sorted(project.status()) == sorted([*before, f"?? {CLOSURE_RECEIPTS}/{CLOSURE_ENTRY}.json"])
    assert sorted(path.name for path in project.receipt_path().parent.iterdir()) == [f"{CLOSURE_ENTRY}.json"]
    assert receipts.receipt_problems(receipt, closure_entry("passing")) == []
    assert receipt["inputs"] == dict(zip(("sha256", "files"), receipts.staged_inputs(project.root)))
    [run] = receipt["runs"]
    assert run["role"] == "test" and run["exit_status"] == 0 and run["nodes"] == {CLOSURE_TEST_REFERENCE: "passed"}
    assert run["command"] == ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", receipts.PLUGIN, CLOSURE_TEST_REFERENCE]
    assert "1 passed" in run["output_tail"] and str(project.root) not in project.receipt_path().read_text()


# --- acceptance (4): only receipt files may be dirty ------------------------------

DIRTY = {
    "an untracked receipt of another entry": (lambda project: project.write(f"{CLOSURE_RECEIPTS}/beta-finding-2.json", "{}"), None),
    "an edited tracked receipt": (lambda project: project.write(f"{CLOSURE_RECEIPTS}/kept.json", "{\"edited\": true}"), None),
    "a staged change": (lambda project: (project.write("docs/readme.md", "staged\n"), project.git("add", "docs/readme.md")), None),
    "an unstaged change": (lambda project: project.write("src/sample.py", CLOSURE_FIX + "# not staged\n"), "src/sample.py"),
    "an unstaged deletion": (lambda project: (project.root / "docs/readme.md").unlink(), "docs/readme.md"),
    "an untracked file": (lambda project: project.write("src/extra.py", ""), "src/extra.py"),
    "a file beside the receipts directory": (lambda project: project.write("docs/audits/2026-11-29/receipts.json", "{}"),
                                             "docs/audits/2026-11-29/receipts.json"),
    "a lookalike directory": (lambda project: project.write("docs/audits/2026-11-29/receipts-old/a.json", "{}"),
                              "docs/audits/2026-11-29/receipts-old/a.json"),
}


@pytest.mark.parametrize("state", sorted(DIRTY))
def test_recording_allows_dirty_receipts_and_refuses_any_other_unstaged_or_untracked_file(tmp_path, state):
    project = ClosureProject(tmp_path, files={"docs/readme.md": "readme\n", f"{CLOSURE_RECEIPTS}/kept.json": "{}"})
    project.fix_and_flip()
    change, refused_path = DIRTY[state]
    change(project)
    result = project.record()
    if refused_path is None:
        assert result.returncode == 0 and project.receipt_path().is_file(), result.stderr
    else:
        assert result.returncode == 1 and "unstaged or untracked" in result.stderr and refused_path in result.stderr, result.stderr
        assert not project.receipt_path().exists()


@pytest.mark.parametrize("action, detail", [
    ("open('docs/readme.md', 'a').write('touched during the run')", "(docs/readme.md)"),
    ("import subprocess; open('docs/added.md', 'w').write('x'); subprocess.run(['git', 'add', 'docs/added.md'], check=True)", "(the index changed)"),
])
def test_inputs_that_change_during_the_run_are_refused(tmp_path, action, detail):
    project = ClosureProject(tmp_path, files={"docs/readme.md": "readme\n"})
    project.fix_and_flip()
    result = project.record("--run", f"python -c {shlex.quote(action)}")
    assert result.returncode == 1 and f"the tested inputs changed during the run {detail}" in result.stderr, result.stderr
    assert not project.receipt_path().exists()


# --- acceptance (5): one commit with the fix, the flip and its receipt; amending it ------------------------------

AMENDS = {
    "a source change": lambda project: project.write("src/sample.py", CLOSURE_FIX + "# amended\n"),
    "a new file": lambda project: project.write("docs/added.md", "added\n"),
    "a deleted file": lambda project: (project.root / "docs/readme.md").unlink(),
    "a mode change": lambda project: (project.root / "docs/readme.md").chmod(0o755),
    "a renamed file": lambda project: (project.root / "docs/readme.md").rename(project.root / "docs/renamed.md"),
    "a register note": lambda project: project.set_entry(closure_entry("passing", notes="Amended after the receipt.")),
    "a file beside the receipts directory": lambda project: project.write("docs/audits/2026-11-29/receipts.md", "beside\n"),
}


def test_one_commit_with_the_fix_the_flip_and_its_receipt_passes_the_ci_check(tmp_path):
    project = closed_commit(tmp_path, files={"docs/readme.md": "readme\n"})
    check = project.check()
    assert check.returncode == 0, check.stdout + check.stderr
    assert "1 closed entries, 1 valid receipts; 1 closures or receipts new in HEAD" in check.stdout
    project.write("docs/readme.md", "a later commit that leaves the closure alone\n")
    project.commit("later work")
    assert project.check().returncode == 0, "an unchanged closure keeps the receipt of the commit that closed it"


@pytest.mark.parametrize("change", sorted(AMENDS))
def test_amending_that_commit_with_any_change_outside_the_receipts_directory_fails(tmp_path, change):
    project = closed_commit(tmp_path, files={"docs/readme.md": "readme\n"})
    AMENDS[change](project)
    project.commit("fix alpha [probe-item]", amend=True)
    check = project.check()
    assert check.returncode == 1 and OTHER_INPUTS in check.stdout, check.stdout


def test_amending_that_commit_inside_the_receipts_directory_only_keeps_it_valid(tmp_path):
    project = closed_commit(tmp_path)
    recorded(project)  # recorded again on the same inputs, as a tester does
    project.commit("fix alpha [probe-item]", amend=True)
    assert project.check().returncode == 0


def test_a_receipt_changed_in_a_later_commit_must_bind_that_commit(tmp_path):
    project = closed_commit(tmp_path, files={"docs/readme.md": "readme\n"})
    stale = project.receipt_path().read_text()
    project.write("docs/readme.md", "changed\n")
    project.commit("later work")
    recorded(project)
    project.commit("record alpha again")
    assert project.check().returncode == 0
    project.receipt_path().write_text(stale)
    project.commit("copy the older receipt back in")
    check = project.check()
    assert check.returncode == 1 and f"{CLOSURE_ENTRY}: its receipt changed in HEAD, but its receipt was {OTHER_INPUTS}" in check.stdout


def test_a_receipt_of_an_open_entry_is_refused(tmp_path):
    project = closed_commit(tmp_path)
    project.write("src/sample.py", "def fixed():\n    return False\n")
    project.set_entry(closure_entry("expected-failure", notes="Re-opened: a regression the linked test missed."))
    project.commit("re-open alpha, forgetting its receipt")
    check = project.check()
    assert check.returncode == 1 and f"FAIL {CLOSURE_RECEIPTS}/{CLOSURE_ENTRY}.json: belongs to no closed entry" in check.stdout
    project.receipt_path().unlink()
    project.commit("re-open alpha", amend=True)
    assert project.check().returncode == 0


def test_a_cleared_legacy_check_needs_deleted_with_code_evidence(tmp_path):
    project = ClosureProject(tmp_path)
    legacy = "backend/tests/test_sample.py::test_legacy_alpha"
    project.set_entry(closure_entry(legacy_check=legacy))
    project.commit("alpha keeps a legacy check")
    project.set_entry(closure_entry(evidence="The legacy check is no longer needed."))
    project.commit("clear the legacy check")
    check = project.check()
    assert check.returncode == 1 and f"its legacy check {legacy} was cleared, but its evidence does not say 'deleted with code'" in check.stdout
    project.set_entry(closure_entry(evidence="Deleted with code by probe-item, which deleted the legacy module and this check."))
    project.commit("clear the legacy check", amend=True)
    assert project.check().returncode == 0


def test_the_check_needs_the_parent_commit(tmp_path):
    project = closed_commit(tmp_path)
    for depth in (1, 2):
        subprocess.run(["git", "clone", "-q", "--depth", str(depth), f"file://{project.root}", str(tmp_path / f"depth-{depth}")],
                       check=True, env=project.env, capture_output=True)
    shallow, enough = (project.check(repo=tmp_path / f"depth-{depth}") for depth in (1, 2))
    assert shallow.returncode == 1 and "is not in this clone: check out two commits (actions/checkout with fetch-depth: 2)" in shallow.stderr
    assert enough.returncode == 0, enough.stdout + enough.stderr
    root_commit = project.check("--head", "HEAD~1")
    assert root_commit.returncode == 0 and "0 closed entries" in root_commit.stdout, "a root commit is compared with an empty tree"
    unknown = project.check("--head", "no-such-revision")
    assert unknown.returncode == 1 and "no-such-revision names no commit or tree" in unknown.stderr


# --- acceptance (6): the inputs hash ignores the receipts directory and nothing else ------------------------------

NEAR_MISSES = ["docs/audits/2026-11-29/receipts", "docs/audits/2026-11-29/receipts.json", "docs/audits/2026-11-29/receipts-old/a.json",
               "docs/audits/2026-11-29/Receipts/a.json", "docs/audits/2026-11-29/receipt/a.json", "docs/audits/2026-11-30/receipts/a.json",
               "receipts/a.json", "docs/audits/2026-11-29/register.json", "docs/audits/2026-11-29/REGISTER.md", "src/receipts/a.json"]
INSIDE = ["docs/audits/2026-11-29/receipts/a.json", "docs/audits/2026-11-29/receipts/SESSION-TOOL01.json", "docs/audits/2026-11-29/receipts/sub/b.json"]
OIDS = st.text("0123456789abcdef", min_size=40, max_size=40)
FILES = st.tuples(st.sampled_from(["100644", "100755", "120000"]), OIDS, st.sampled_from(NEAR_MISSES + INSIDE + ["a.py", "src/b.py", "docs/c.md"]))


@pytest.mark.parametrize("path", NEAR_MISSES + INSIDE)
def test_only_paths_inside_the_receipts_directory_are_left_out(path):
    assert receipts.is_receipt_path(path) is path.startswith(RECEIPTS_PREFIX)
    base = [("100644", "0" * 40, "src/b.py")]
    changed = receipts.inputs_digest(base + [("100644", "1" * 40, path)]) != receipts.inputs_digest(base)
    assert changed is not path.startswith(RECEIPTS_PREFIX)


@settings(max_examples=300, deadline=None)
@given(manifest=st.lists(FILES, unique_by=lambda item: item[2], max_size=8), data=st.data())
def test_the_inputs_hash_ignores_the_receipts_directory_and_nothing_else(manifest, data):
    digest = receipts.inputs_digest(manifest)[0]
    paths = [path for _mode, _oid, path in manifest]
    kind = data.draw(st.sampled_from(["add", "remove", "mode", "object", "rename"] if manifest else ["add"]))
    if kind == "add":
        path = data.draw(st.sampled_from(NEAR_MISSES + INSIDE + ["new.py"]).filter(lambda item: item not in paths))
        changed, touched = manifest + [("100644", data.draw(OIDS), path)], [path]
    else:
        index = data.draw(st.integers(0, len(manifest) - 1))
        mode, oid, path = manifest[index]
        rest = manifest[:index] + manifest[index + 1:]
        if kind == "remove":
            changed, touched = rest, [path]
        elif kind == "mode":
            changed, touched = rest + [(data.draw(st.sampled_from(["100644", "100755", "120000"]).filter(lambda item: item != mode)), oid, path)], [path]
        elif kind == "object":
            changed, touched = rest + [(mode, data.draw(OIDS.filter(lambda item: item != oid)), path)], [path]
        else:
            target = data.draw(st.sampled_from(NEAR_MISSES + INSIDE + ["moved.py"]).filter(lambda item: item not in paths))
            changed, touched = rest + [(mode, oid, target)], [path, target]
    ignored = all(path.startswith(RECEIPTS_PREFIX) for path in touched)
    assert (receipts.inputs_digest(changed)[0] == digest) is ignored
    assert receipts.inputs_digest(list(reversed(manifest)))[0] == digest, "the order git lists files in does not matter"


def test_the_recorder_and_the_ci_check_hash_the_same_inputs(tmp_path):
    project = ClosureProject(tmp_path, files={"docs/readme.md": "readme\n", "tools/run.sh": "#!/bin/sh\n"})
    (project.root / "tools/run.sh").chmod(0o755)
    project.fix_and_flip()
    staged = receipts.staged_inputs(project.root)
    project.write(f"{CLOSURE_RECEIPTS}/beta-finding-2.json", "{}")
    project.commit("fix alpha with a stray receipt file")
    assert receipts.inputs_digest(receipts.tree_manifest(project.root, "HEAD"))[0] == staged[0]
    assert ("100755", "tools/run.sh") in {(mode, path) for mode, _oid, path in receipts.tree_manifest(project.root, "HEAD")}


# --- frontend cases (Vitest) ------------------------------

def test_a_frontend_case_runs_alone_under_vitest_with_a_json_report(tmp_path):
    reference = "frontend/tests/register/live-workspace.test.tsx::a failed history page keeps Stop (and the saved exports) available?"
    command = receipts.vitest_command(reference, tmp_path / "report.json")
    assert command == ["pnpm", "--dir", "frontend", "exec", "vitest", "run", "tests/register/live-workspace.test.tsx", "--testNamePattern",
                       r"^a failed history page keeps Stop \(and the saved exports\) available\?$", "--reporter=json", f"--outputFile={tmp_path / 'report.json'}"]
    title = reference.partition("::")[2]
    report = {"testResults": [
        {"name": "/work/frontend/tests/register/other.test.tsx", "assertionResults": [{"title": title, "ancestorTitles": [], "status": "failed"}]},
        {"name": "/work/frontend/tests/register/live-workspace.test.tsx", "assertionResults": [
            {"title": title, "ancestorTitles": ["a describe block"], "status": "failed"},
            {"title": "another case", "ancestorTitles": [], "status": "failed"},
            {"title": title, "ancestorTitles": [], "status": "passed"}]}]}
    assert receipts.vitest_outcome(report, reference) == "passed"
    report["testResults"][1]["assertionResults"][2]["status"] = "skipped"
    assert receipts.vitest_outcome(report, reference) == "skipped"
    assert receipts.vitest_outcome({"testResults": []}, reference) is None


def test_a_frontend_legacy_check_counts_as_passed_because_vitest_has_no_expected_failure():
    entry = closure_entry("superseded-by-redesign", test="frontend/tests/register/a.test.tsx::the new path",
                          legacy_check="frontend/tests/register/a.test.tsx::the legacy path")
    runs = [{"role": "test", "nodes": {entry["test"]: "passed", entry["legacy_check"]: "passed"}}]
    assert receipts.node_problems(entry, runs) == []
    python = closure_entry("superseded-by-redesign", legacy_check="backend/tests/test_sample.py::test_legacy")
    nodes = {CLOSURE_TEST_REFERENCE + "[one]": "passed", CLOSURE_TEST_REFERENCE + "[two]": "passed", python["legacy_check"]: "passed"}
    assert receipts.node_problems(python, [{"role": "test", "nodes": nodes}]) == [
        "its legacy check backend/tests/test_sample.py::test_legacy must be xfailed, but it was passed"]
    nodes.update({python["legacy_check"]: "xfailed", CLOSURE_TEST_REFERENCE + "[two]": "failed"})
    assert receipts.node_problems(python, [{"role": "test", "nodes": nodes}]) == [
        f"its test {CLOSURE_TEST_REFERENCE} must be passed, but it was failed, passed"]


def test_the_static_check_ignores_dotfiles_and_refuses_anything_else(tmp_path):
    project = closed_commit(tmp_path)
    assert receipts.static_problems(project.root) == []
    project.write(f"{CLOSURE_RECEIPTS}/.DS_Store", b"\0")
    assert receipts.static_problems(project.root) == []
    (project.root / CLOSURE_RECEIPTS / "nested").mkdir()
    project.write(f"{CLOSURE_RECEIPTS}/beta-finding-2.json", "{}")
    assert receipts.static_problems(project.root) == [
        f"{CLOSURE_RECEIPTS}/{name}: belongs to no closed entry. A receipt is kept only while its entry is closed, "
        "so delete it with the change that re-opens the entry" for name in ("beta-finding-2.json", "nested")]
    project.write(f"{CLOSURE_RECEIPTS}/{CLOSURE_ENTRY}.json", "not json")
    assert f"{CLOSURE_RECEIPTS}/{CLOSURE_ENTRY}.json: not valid JSON" in receipts.static_problems(project.root)
