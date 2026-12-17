"""The legacy arm's mechanics: the scoped bypass, the frozen flag, the diligent owner, and meetings that publish nothing."""

from __future__ import annotations

import os
from pathlib import Path
import runpy
import subprocess
import sys

import pytest

from backend.tests.hang_guard import HANG_GUARD_SECONDS
from evals.golden import baseline, legacy_arm
from evals.golden.cases import cases
from round_robin.orchestration import configuration as frozen_configuration

ROOT = Path(__file__).resolve().parents[2]
BY_ID = {case.id: case for case in cases()}


def test_the_live_configuration_check_is_skipped_only_inside_the_arms_runs(monkeypatch):
    calls = []

    class Run:
        def __init__(self, mode):
            self.configuration = {"mode": mode}

    def checked(run, **kwargs):
        calls.append((run.configuration["mode"], kwargs))
        return "checked"

    monkeypatch.setattr(frozen_configuration, "verify_frozen_configuration", checked)
    with legacy_arm.live_configuration_bypass():
        assert frozen_configuration.verify_frozen_configuration(Run("live")) is None
        assert frozen_configuration.verify_frozen_configuration(Run("simulated"), operator_settings=None) == "checked"
    assert frozen_configuration.verify_frozen_configuration is checked
    with pytest.raises(RuntimeError, match="a failing run"):
        with legacy_arm.live_configuration_bypass():
            raise RuntimeError("a failing run")
    assert frozen_configuration.verify_frozen_configuration is checked
    assert calls == [("simulated", {"operator_settings": None})]


def test_the_arm_measures_the_product_with_the_real_model_flag_off(monkeypatch):
    monkeypatch.setenv("ROUND_ROBIN_REAL_MODEL_V0", "1")
    assert legacy_arm.legacy_settings().real_model_v0 is False


@pytest.mark.parametrize("target, rows, expected", [
    ({"target_type": "option_costs", "option_id": "candidate_a", "reference_ids": ["quote_candidate_a"]},
     {"candidate_a": {"total": "1600.00"}}, ("costs", "supported", ["quote_candidate_a"])),
    ({"target_type": "option_costs", "option_id": "candidate_a", "reference_ids": ["quote_candidate_a"]},
     {"candidate_a": {"total": None}}, ("costs", None, "not attested: quote incomplete")),
    ({"target_type": "option_costs", "option_id": "candidate_a", "reference_ids": []}, {}, ("costs", None, "not attested: quote incomplete")),
    ({"target_type": "requirement", "option_id": "candidate_a", "requirement_id": "requirement_goal", "reference_ids": ["evidence_1", "quote_candidate_a"]},
     {}, ("requirement_goal", "pass", ["quote_candidate_a"])),
    ({"target_type": "requirement", "option_id": "status_quo", "requirement_id": "requirement_goal", "reference_ids": ["evidence_1", "evidence_2"]},
     {}, ("requirement_goal", "fail", ["evidence_1"])),
    ({"target_type": "requirement", "option_id": "candidate_b", "requirement_id": "requirement_goal", "reference_ids": []},
     {}, ("requirement_goal", None, "not attested: no current passage to cite")),
    ({"target_type": "requirement", "option_id": "candidate_a", "requirement_id": "requirement_budget", "reference_ids": ["quote_candidate_a"]},
     {}, ("requirement_budget", None, "not attested: owner does not know")),
])
def test_the_diligent_owner_attests_what_they_know_with_a_passage_they_can_cite(target, rows, expected):
    case = BY_ID["A2"]
    requirements = {item["id"]: item for item in case.brief["hard_requirements"]}
    options = {item["id"]: item for item in case.brief["options"]}
    assert legacy_arm.planned_attestation(case, target, requirements, options, rows) == expected


def test_the_owners_own_attestations_replace_the_truth_when_a_case_sets_them():
    case = BY_ID["C3"]
    owned = type(case)(**{**case.__dict__, "owner_attests": {("candidate_a", "requirement_multisite"): "unknown"}})
    requirements = {item["id"]: item for item in case.brief["hard_requirements"]}
    options = {item["id"]: item for item in case.brief["options"]}
    target = {"target_type": "requirement", "option_id": "candidate_a", "requirement_id": "requirement_multisite", "reference_ids": ["quote_candidate_a"]}
    assert legacy_arm.planned_attestation(case, target, requirements, options, {})[1] == "pass"
    assert legacy_arm.planned_attestation(owned, target, requirements, options, {})[1] is None
    assert legacy_arm.requirement_key({"metric": "manual", "description": "Complete by 2027-01-01; obtain a schedule", "id": "x"}) == "deadline"


def test_a_refused_attestation_is_logged_and_the_report_stays_as_published(monkeypatch):
    monkeypatch.setattr(legacy_arm, "ATTESTATION", "too short")
    meeting = legacy_arm.run_meeting(BY_ID["A1"], "oracle")
    assert meeting.crash is None and meeting.attestations
    assert all(": refused 422 " in result for _, _, result in meeting.attestations if not result.startswith("not attested"))
    assert baseline.attestation_counts([meeting])["recorded"] == 0
    assert meeting.reports["final"]["readiness"] == meeting.reports["v1"]["readiness"] == "conditional"


def test_a_meeting_that_publishes_no_report_is_judged_as_recommending_nothing(monkeypatch):
    monkeypatch.setattr("evals.driver.latest_report", lambda factory, run_id: None)
    meeting = legacy_arm.run_meeting(BY_ID["A1"], "oracle")
    assert meeting.crash is None and meeting.reports == {"v1": None, "final": None} and meeting.attestations == []
    rows = legacy_arm.judged_rows(BY_ID["A1"], meeting)
    assert [(row["phase"], row["choice"], row["choice_status"]) for row in rows] == [("v1", None, "missed"), ("final", None, "missed")]
    sim = legacy_arm.run_meeting(BY_ID["A3"], "sim")
    assert sim.crash is None and sim.reports == {"sim": None} and sim.intake_questions


def test_a_crashing_simulated_meeting_is_recorded_for_every_phase(monkeypatch):
    monkeypatch.setattr("evals.golden.legacy_arm._run_sim", lambda *args: (_ for _ in ()).throw(ValueError("scripted")))
    meeting = legacy_arm.run_meeting(BY_ID["B2"], "sim")
    assert meeting.crash.startswith("ValueError: scripted")
    assert [row["choice_status"] for row in legacy_arm.judged_rows(BY_ID["B2"], meeting)] == ["crash"]
    assert legacy_arm.decisions([meeting])[0].option_id is None


def test_the_module_runs_as_a_command(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["python -m evals.golden", "--cases", "H1", "--variants", "sim"])
    with pytest.raises(SystemExit) as stopped:
        runpy.run_module("evals.golden", run_name="__main__", alter_sys=True)
    assert stopped.value.code == 0 and "1 meetings per seed" in capsys.readouterr().out


def test_the_documented_command_runs_without_pythonpath():
    """`uv run python -m evals.golden` as README.md documents it: a child Python from the repository root whose
    environment is this one without PYTHONPATH (uv sets none, and pytest's pythonpath does not reach a child). It must
    find round_robin itself. The child imports the application, so its limit is a hang guard."""
    environment = {name: value for name, value in os.environ.items() if name != "PYTHONPATH"}
    done = subprocess.run([sys.executable, "-m", "evals.golden", "--cases", "A1", "--variants", "oracle"], cwd=ROOT, env=environment,
                          capture_output=True, text=True, timeout=HANG_GUARD_SECONDS)
    assert done.returncode == 0, done.stderr[-3000:]
    assert "1 meetings per seed, 1 seed(s), 2 judged reports per seed" in done.stdout, done.stdout[-3000:]


def test_a_report_only_one_side_has_is_a_difference():
    row = {"case": "A1", "variant": "sim", "phase": "sim", "choice": None, "readiness": None, "choice_status": "missed",
           "readiness_status": "underconfident", "flags": []}
    assert baseline.differences([row], []) == {("A1", "sim", "sim"): {"report": (False, True)}}
    assert baseline.differences([], [row]) == {("A1", "sim", "sim"): {"report": (True, False)}}
