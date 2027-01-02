"""The council arm (evals/golden/council_arm.py): on three golden cases one wrong seat in any place publishes no wrong option
and two wrong seats do, so the score can see one; where the wrong pick fails a requirement, the owner's own verdict puts it out; a
meeting that raises is an outcome; and the command prints and records."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

from backend.tests.hang_guard import HANG_GUARD_SECONDS
from evals import driver
from evals.golden import council_arm
from evals.golden.cases import cases

ROOT = Path(__file__).resolve().parents[2]
BY_ID = {case.id: case for case in cases()}


def test_one_wrong_seat_in_any_place_publishes_no_wrong_option_and_two_wrong_seats_do():
    chosen = [BY_ID[name] for name in ("A1", "G3", "J2")]
    single = council_arm.run_suite([*chosen, BY_ID["F1"]])  # F1 scripts no wrong pick, so it has no wrong seat
    assert [(item.case.id, item.wrong, item.option_id, item.wrong_option) for item in single] == [
        (case.id, place, case.ideal, False) for case in chosen for place in "ABC"]
    double = [council_arm.run_meeting(case, "AC") for case in chosen]
    assert [(item.option_id, item.wrong_option) for item in double] == [(case.wrong_pick, True) for case in chosen]
    found = [council_arm.render(outcomes, valuation_date="2027-01-01", code_under_test="this test") for outcomes in (single, double)]
    assert ["answer key does not allow): 0/9 (0%)" in found[0], "answer key does not allow): 3/3 (100%)" in found[1]] == [True, True]
    assert ["over every meeting: 9/9 (100%)" in found[0], "over every meeting: 0/3 (0%)" in found[1]] == [True, True]
    # J2's decision needs nothing attested, so its wrong answer is called ready to choose.
    assert "called ready to choose: 1" in found[1] and "candidate_b, majority, ready_to_choose WRONG" in found[1]


def test_the_owners_own_verdict_puts_the_wrong_pick_out_whether_one_seat_is_wrong_or_two(monkeypatch):
    """IMPROVEMENT_PLAN 2.8 rule 1b on the golden briefs whose wrong pick fails a requirement, a lead time or the deadline: once a truthful
    owner has attested, no wrong option is left, even where two wrong seats had published it (rd-9-owner-attestations)."""
    chosen = [BY_ID[name] for name in ("C1", "I1", "I2", "I3")]
    found = [*council_arm.run_suite(chosen), *(council_arm.run_meeting(case, "AC") for case in chosen)]
    assert [item.wrong_option for item in found] == [False] * 12 + [True] * 4
    assert [(item.crash, item.final_option_id, item.wrong_final_option, item.owner_out) for item in found] == [
        (None, item.case.ideal, False, (item.case.wrong_pick,)) for item in found] and all(item.attestations for item in found)
    shown = council_arm.render(found, valuation_date="2027-01-01", code_under_test="this test")
    assert "answer key does not allow): 4/16 (25%)" in shown and "among the genuine errors: 0/16 (0%)" in shown and "owner puts out candidate_a" in shown
    # An attestation that the route refuses, but for costs the calculation does not pass, is a crash and not a gap in the owner's diligence.
    monkeypatch.setattr(council_arm, "ATTESTATION", "Too short")
    assert council_arm.run_meeting(BY_ID["C1"], "A").crash.startswith("RuntimeError: O1 None supported: 422")


def test_the_command_records_every_case_and_reports_a_meeting_that_raises(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(council_arm, "RESULTS", tmp_path)
    monkeypatch.setattr(council_arm, "cases", lambda today: [BY_ID["A1"], BY_ID["F1"]])
    assert council_arm.main(["--write", "--code-under-test", "this test"]) == 0
    recorded, = tmp_path.iterdir()
    assert recorded.name.startswith("council-quick-") and "Code under test: this test. 3 meetings" in recorded.read_text(encoding="utf-8")
    monkeypatch.setattr(driver, "drain", lambda *given: (_ for _ in ()).throw(RuntimeError("scripted")))
    capsys.readouterr()
    assert council_arm.main(["--cases", "A1"]) == 1
    shown = capsys.readouterr().out
    assert "Crashed: 3" in shown and "over every meeting: 0/3 (0%)" in shown and "| RuntimeError: scripted |" in shown
    for refused in (["--cases", "Z9"], ["--write"], ["--write", "--cases", "A1", "--code-under-test", "this test"]):
        with pytest.raises(SystemExit) as stopped:
            council_arm.main(refused)
        assert stopped.value.code == 2


def test_the_documented_command_runs_without_pythonpath():
    """As README.md documents the legacy arm's: a child Python from the repository root, whose environment lacks PYTHONPATH."""
    environment = {name: value for name, value in os.environ.items() if name != "PYTHONPATH"}
    done = subprocess.run([sys.executable, "-m", "evals.golden.council_arm", "--cases", "A1"], cwd=ROOT, env=environment, capture_output=True, text=True,
                          timeout=HANG_GUARD_SECONDS)
    assert done.returncode == 0 and "3 meetings" in done.stdout, done.stderr[-3000:]
