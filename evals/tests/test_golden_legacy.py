"""The legacy baseline: the golden briefs through today's pipeline reproduce the gap round, case by case.

One module-scoped run of the full legacy arm (40 cases; 156 meetings in the gap round's four variants, through the real
controller, worker, finalize_run, build_report and assessments route) feeds every test here.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from backend.tests.hang_guard import HANG_GUARD_SECONDS
from evals.golden import baseline
from evals.golden.__main__ import main
from evals.golden.cases import cases
from evals.golden.legacy_arm import SuiteResult, run_suite

ROOT = Path(__file__).resolve().parents[2]
#: A guard against a runaway legacy run, in seconds of CPU. It is not a budget: rd-1's 60 s budget applies to the
#: measurement the newest results file records (baseline.BUDGET_SECONDS), because the same run's CPU time depends on the
#: cores that run it and on coverage. On 2026-12-17 one run of the suite on the reference machine (Apple M5 Pro) took
#: 28.2 s of CPU with default scheduling, 111.7 s confined to its slower cores (taskpolicy -b) and 208.8 s there under
#: the gate's coverage (.coveragerc). The guard is more than five times the slowest of these.
LEGACY_RUN_CPU_GUARD_SECONDS = 10 * HANG_GUARD_SECONDS


@pytest.fixture(scope="module")
def suite():
    golden = cases()
    return golden, run_suite(golden)


def test_every_meeting_runs_and_every_report_is_judged(suite):
    golden, result = suite
    assert len(result.meetings) == 156 and len(result.rows) == 272
    assert [meeting for meeting in result.meetings if meeting.crash is not None] == []
    assert all(meeting.reports.get(phase) is not None for meeting in result.meetings for phase in meeting.reports)
    assert baseline.attestation_counts(result.meetings) == {"recorded": 317, "skipped": 50, "refused": 0}


def test_the_legacy_run_reproduces_the_gap_round(suite):
    """rd-1 acceptance 1, with every case that differs listed with the landed fix that changed it."""
    golden, result = suite
    by_id = {case.id: case for case in golden}
    assert baseline.check(result.rows, by_id) == []
    figures = baseline.headline(result.rows, by_id)
    assert figures["wrong_final"] == {"n": 38, "wrong": 29, "genuine": 37, "certified": 20,
                                      "withheld": ["B1", "B2", "B3", "B4", "B5", "C2", "E1", "E2"]}
    assert figures["caught_final"] == {"n": 38, "wrong": 29, "genuine": 37, "certified": 0,
                                       "withheld": ["B1", "B2", "B3", "B4", "B5", "C2", "E1", "E2"]}
    assert figures["oracle_final"] == {"n": 40, "wrong": 0} and figures["sim"] == {"n": 40, "wrong": 2, "missed": 18}
    changed = baseline.differences(result.rows, baseline.gap_round()["rows"])
    assert {name[0] for name in changed} == set(baseline.CHANGED_SINCE_GAP_ROUND) == {"B3", "B4", "E3", "K3"}
    assert len(changed) == 22


def test_the_newest_results_file_records_this_tree(suite):
    golden, result = suite
    newest = baseline.newest_results()
    assert newest is not None and newest.parent == baseline.RESULTS
    recorded = baseline.read_results(newest)
    assert baseline.differences(result.rows, recorded["rows"]) == {}
    assert recorded["attestations"] == baseline.attestation_counts(result.meetings)
    assert recorded["headline"] == baseline.headline(result.rows, {case.id: case for case in golden})
    assert baseline.check(result.rows, {case.id: case for case in golden}, recorded=recorded["rows"]) == []


def test_the_newest_results_file_is_what_this_code_renders(suite, monkeypatch):
    """Its whole text is what render gives for a fresh run and the facts the file records, so its tables and prose cannot
    go stale: a changed explanation in CHANGED_SINCE_GAP_ROUND, with no new file recorded, fails here."""
    golden, result = suite
    by_id = {case.id: case for case in golden}
    newest = baseline.newest_results()
    assert baseline.render_problem(result, by_id, newest) is None
    edited = replace(baseline.CHANGED_SINCE_GAP_ROUND["B4"][0], why="Every variant now ends no_feasible_option.")
    monkeypatch.setitem(baseline.CHANGED_SINCE_GAP_ROUND, "B4", (edited,))
    problem = baseline.render_problem(result, by_id, newest)
    assert problem.startswith(f"{newest.name} is not what this code renders") and "Every variant now ends no_feasible_option." in problem


def test_the_recorded_legacy_run_is_within_rd1s_time_budget():
    """rd-1 acceptance 5, on the measurement the newest results file records: one run of the legacy suite took at most
    60 s of wall time and of CPU time on the reference machine, with default scheduling and no coverage (docs/adr/0023).
    The answer is the same on any machine that runs this test."""
    measured = baseline.read_results(baseline.newest_results())["measurement"]
    assert baseline.BUDGET_SECONDS == 60 and baseline.budget_problem(measured) is None, measured
    assert measured["seconds"] <= 60 and measured["cpu_seconds"] <= 60, measured
    assert measured["python"] and measured["platform"] and measured["processors"] >= 1 and measured["seeds"] >= 1, measured
    over = dict(measured, cpu_seconds=60.1)
    assert baseline.budget_problem(over) == (f"the recorded legacy run took {measured['seconds']:.1f} s (60.1 s of CPU), over "
                                             "rd-1's budget of 60 s of each")


def test_the_legacy_run_is_not_a_runaway(suite):
    """Not a budget (LEGACY_RUN_CPU_GUARD_SECONDS): it fails only on a run that takes far more CPU than any healthy run
    measured, on any of the machine's cores, with or without coverage."""
    _, result = suite
    assert result.cpu_seconds <= LEGACY_RUN_CPU_GUARD_SECONDS, (result.cpu_seconds, result.seconds)


def test_a_drifted_outcome_or_an_unlisted_change_fails_the_check(suite, monkeypatch):
    golden, result = suite
    by_id = {case.id: case for case in golden}
    drifted = [dict(row) for row in result.rows]
    target = next(row for row in drifted if (row["case"], row["variant"], row["phase"]) == ("A1", "wrong", "final"))
    target.update(choice=None, readiness="insufficient_evidence", choice_status="abstain_ok", readiness_status="ok")
    problems = baseline.check(drifted, by_id, recorded=baseline.ordered(result.rows))
    assert any("A1" in problem and "withheld set" in problem for problem in problems)
    assert any("no landed fix listed: ['A1']" in problem for problem in problems)
    assert any("differ from the newest results file" in problem for problem in problems)
    monkeypatch.setitem(baseline.CHANGED_SINCE_GAP_ROUND, "Z9", ())
    assert any("no longer differ from the gap round: ['Z9']" in problem for problem in baseline.check(result.rows, by_id))
    crashed = [dict(row) for row in result.rows]
    crashed[0].update(choice_status="crash", readiness_status="crash")
    assert any(problem.startswith("a meeting crashed: A1/sim/sim") for problem in baseline.check(crashed, by_id))
    worse = [dict(row) for row in result.rows]
    for row in worse:
        if row["variant"] == "oracle" and row["phase"] == "final" and row["case"] in {"A1", "A2", "A3"}:
            row.update(choice="candidate_b" if row["case"] != "A3" else "candidate_a", choice_status="wrong")
    assert any(problem.startswith("oracle_final wrong: 3 against the gap round's 0") for problem in baseline.check(worse, by_id))


def test_a_results_file_round_trips_and_names_every_change(suite, tmp_path):
    golden, result = suite
    by_id = {case.id: case for case in golden}
    measured = baseline.measure(result, seeds=1)
    assert measured["seconds"] == round(result.seconds, 1) and measured["cpu_seconds"] == round(result.cpu_seconds, 1)
    text = baseline.render(result, by_id, valuation_date="2026-12-17", code_under_test="test", measurement=measured)
    path = tmp_path / "legacy-2026-12-17.md"
    path.write_text(text, encoding="utf-8")
    assert baseline.newest_results(tmp_path) == path and baseline.newest_results(tmp_path / "missing") is None
    recorded = baseline.read_results(path)
    assert baseline.differences(result.rows, recorded["rows"]) == {}
    assert recorded["measurement"] == measured and recorded["agreement"] is None
    assert baseline.render_problem(result, by_id, path) is None
    assert "in the gap round's variants with 1 seed: 156 meetings" in text and "## Repeat-decision agreement" not in text
    for case_id, entries in baseline.CHANGED_SINCE_GAP_ROUND.items():
        assert all(f"| {case_id} | {entry.item} ({entry.commit}, {entry.finding}) |" in text for entry in entries)
    # A file that is not what the code renders is named with its first differing line, and one that does not record
    # every fact render needs is named with the missing ones.
    path.write_text(text + "an extra line\n", encoding="utf-8")
    assert f"line {len(text.split(chr(10)))} reads 'an extra line' where this code renders ''" in baseline.render_problem(result, by_id, path)
    path.write_text(text[:-1], encoding="utf-8")
    assert "reads '(no line)' where this code renders ''" in baseline.render_problem(result, by_id, path)
    path.write_text(text.replace('"measurement": {', '"measured": {'), encoding="utf-8")
    assert baseline.render_problem(result, by_id, path) == f"{path.name} does not record measurement: record a new results file with --write"
    (tmp_path / "legacy-2026-12-18.md").write_text("no block", encoding="utf-8")
    with pytest.raises(ValueError, match="exactly one json block"):
        baseline.read_results(baseline.newest_results(tmp_path))


def test_the_command_line_runs_checks_and_writes_the_suite(suite, monkeypatch, tmp_path, capsys):
    golden, result = suite
    calls = []

    def recorded_run(selected, *, variants=None, seed=0):
        # The fixture's outcomes with fixed timings: this machine's own timings never decide what the command does.
        calls.append(([case.id for case in selected], variants, seed))
        return SuiteResult(list(result.meetings), list(result.rows), 28.44, 28.21)
    monkeypatch.setattr("evals.golden.__main__.run_suite", recorded_run)
    assert main(["--check"]) == 0 and "CHECK PASSED" in capsys.readouterr().out
    monkeypatch.setattr(baseline, "RESULTS", tmp_path)
    assert main(["--write", "--code-under-test", "test", "--seeds", "2"]) == 0
    assert "warning" not in capsys.readouterr().err
    written = baseline.newest_results(tmp_path)
    recorded = baseline.read_results(written)
    assert baseline.differences(result.rows, recorded["rows"]) == {}
    assert {name: recorded["measurement"][name] for name in ("seconds", "cpu_seconds", "seeds")} == {"seconds": 28.4, "cpu_seconds": 28.2, "seeds": 2}
    assert recorded["agreement"]["legacy-oracle-final"] == {"rate": "1", "cases": 40, "flipped": []}
    assert baseline.render_problem(result, {case.id: case for case in golden}, written) is None
    text = written.read_text(encoding="utf-8")
    assert "with 2 seeds: 156 meetings" in text and "## Repeat-decision agreement" in text and "--write --seeds 2 --code-under-test" in text
    assert [call[2] for call in calls] == [0, 0, 1] and calls[0][0] == [case.id for case in golden]
    assert main(["--check", "--seeds", "2"]) == 0 and "CHECK PASSED" in capsys.readouterr().out

    # --check checks every seed's run, and names the seed whose outcomes drift.
    def drifting_run(selected, *, variants=None, seed=0):
        drift = {"choice": None, "choice_status": "missed"}
        rows = [dict(row) | (drift if seed == 1 and (row["case"], row["variant"], row["phase"]) == ("A1", "oracle", "final") else {})
                for row in result.rows]
        return SuiteResult(list(result.meetings), rows, 28.44, 28.21)
    monkeypatch.setattr("evals.golden.__main__.run_suite", drifting_run)
    assert main(["--check", "--seeds", "2"]) == 1
    errors = capsys.readouterr().err
    assert "CHECK FAILED: seed 1: 1 reports differ from the newest results file" in errors and "seed 0:" not in errors
    # --check fails when the newest file's text is not what this code renders, even though its outcomes are reproduced.
    monkeypatch.setattr("evals.golden.__main__.run_suite", recorded_run)
    (tmp_path / "stale").mkdir()
    (tmp_path / "stale" / written.name).write_text(text.replace("Code under test: test.", "Code under test: other."), encoding="utf-8")
    monkeypatch.setattr(baseline, "RESULTS", tmp_path / "stale")
    assert main(["--check"]) == 1
    assert f"CHECK FAILED: {written.name} is not what this code renders" in capsys.readouterr().err
    # A run over rd-1's budget is still written, with a warning.
    slow = lambda selected, *, variants=None, seed=0: SuiteResult(list(result.meetings), list(result.rows), 61.04, 30.0)
    monkeypatch.setattr("evals.golden.__main__.run_suite", slow)
    monkeypatch.setattr(baseline, "RESULTS", tmp_path / "slow")
    assert main(["--write", "--code-under-test", "test"]) == 0
    assert ("warning: the recorded legacy run took 61.0 s (30.0 s of CPU), over rd-1's budget of 60 s of each; record it "
            "again on an idle machine") in capsys.readouterr().err
    assert baseline.read_results(baseline.newest_results(tmp_path / "slow"))["measurement"]["seconds"] == 61.0
    monkeypatch.setattr(baseline, "RESULTS", tmp_path / "empty")
    assert main(["--check"]) == 1 and "no results file is recorded yet" in capsys.readouterr().err


def test_the_command_line_runs_a_partial_suite_and_reports_crashes(monkeypatch, capsys):
    assert main(["--cases", "A1", "--variants", "oracle"]) == 0
    assert "1 meetings per seed" in capsys.readouterr().out
    monkeypatch.setattr("evals.golden.legacy_arm._run_live", lambda *args: (_ for _ in ()).throw(RuntimeError("scripted failure")))
    assert main(["--cases", "B2", "--variants", "wrong"]) == 1
    assert "CRASH B2/wrong seed 0: RuntimeError: scripted failure" in capsys.readouterr().err


@pytest.mark.parametrize("arguments, message", [
    (["--cases", "Z9"], "unknown cases: Z9"),
    (["--variants", "random"], "unknown variants: random"),
    (["--seeds", "0"], "--seeds must be at least 1"),
    (["--check", "--cases", "A1"], "need the full suite"),
    (["--write"], "--write needs --code-under-test"),
])
def test_the_command_line_refuses_unusable_arguments(arguments, message, capsys):
    with pytest.raises(SystemExit) as stopped:
        main(arguments)
    assert stopped.value.code == 2 and message in capsys.readouterr().err


def test_ci_runs_the_golden_suite_with_tier0():
    """The suite joins the Tier 0 CI job (IMPROVEMENT_PLAN 5.8), and the official verifier runs it after Tier 0."""
    verify = (ROOT / "scripts" / "verify.py").read_text(encoding="utf-8")
    assert "        check(['uv', 'run', '--frozen', 'pytest', 'evals/tests', '-q'])\n" in verify
    assert verify.index("'evals/tests'") > verify.index("'backend.tests.tier0'")
    workflow = (ROOT / ".github" / "workflows" / "verification.yml").read_text(encoding="utf-8")
    job = workflow[workflow.index("\n  tier0:\n"):workflow.index("\n  services:\n")]
    assert "          - 'golden'\n" in job and "if: matrix.shard == 'golden'" in job and "if: matrix.shard != 'golden'" in job
    assert "run: uv run --frozen pytest evals/tests -q" in job
