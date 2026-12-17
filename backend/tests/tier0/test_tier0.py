"""Tier 0's own contract: frozen calibration and prompts, isolation, sensitivity, the chaos suite and CI wiring (audit fix #2).

The meeting-level gate itself is ``python -m backend.tests.tier0 --check``, which
scripts/verify.py and CI run; these tests keep the benchmark honest: the
calibration and the wire prompts cannot drift silently, and a deliberate prompt
change can still be recalibrated by the documented procedure; every meeting runs
in a parallel worker inside the offline boundary on a database without fsync;
workers die with their parent; a crash or a reworded prompt fails the gate; the
oracle keeps its concerns to fit the footprint, and Q3's wrong picks have the
product causes the README names; the chaos runner really shares one database
between two meetings; and the audit's sabotages make the gate fail.
"""
from __future__ import annotations

from contextlib import contextmanager
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time

import pytest

from backend.tests.hang_guard import HANG_GUARD_SECONDS

from . import gate
from .briefs import START_DATE, make_brief, requirement_key
from .chaos import CHAOS
from .harness import WRONG_PICK_CAUSES, WireLog, database_settings, make_database, stable_body_digest, wire_prompts, wrong_pick_cause
from .metrics import DECISION, EXACT, GATED, summarize
from .model import fit, stated_footprint
from .personas import read_instructions
from .runner import HONEST_SYSTEM_CLAUSE, INVERTED_STAGES, INVERTED_SYSTEM_CLAUSE, REWORDED_STAGES, RUN_FOLDER_PREFIX, run, shard
from .scenarios import ACCEPTANCE_REFERENCES, SCENARIOS

ROOT = Path(__file__).resolve().parents[3]
OUTCOME = ("status", "stop_reason", "recommendation", "readiness", "choice", "stage_iteration", "active_seconds", "calls", "repair_calls",
           "failures", "retries", "unresolved", "events", "first_footprints", "proposal_picks", "identical_body_retries", "audits",
           "correction_decisions", "wrong_pick_cause")


def tier0(*arguments, timeout=600, env=None):
    return subprocess.run([sys.executable, "-m", "backend.tests.tier0", *arguments], cwd=ROOT, capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, **(env or {})})


def test_the_frozen_calibration_reproduces_the_audit_baseline_within_three_points():
    """A0a.2: at the audited code, A1 and C3 reproduce the audit's n=200 measurements within 3 points."""
    baseline = gate.load_baseline()
    assert gate.calibration_problem(baseline) is None
    measured = baseline["calibration"]["measured"]
    for name, metrics in ACCEPTANCE_REFERENCES.items():
        reference = SCENARIOS[name].reference
        assert measured[name]["n"] == reference["n"] == 200
        for metric in metrics:
            assert abs(measured[name][metric] - reference[metric]) <= 3, (name, metric, measured[name][metric], reference[metric])


#: The calibration record is history: later changes append recalibration entries and never edit it.
CALIBRATION_RECORD = {"persona_calibration_sha256": "a29e2aef7a714b8aaa6048e02b1ab7b63aa74b4fc184bfe9d6af12d4765534c5",
                      "wire_prompts_sha256": "65ea172b023e8af3709168bd7f6674ed575501dded2a81a084baa153224a034d"}


def test_the_calibration_record_is_history():
    baseline = gate.load_baseline()
    assert {key: baseline["calibration"][key] for key in CALIBRATION_RECORD} == CALIBRATION_RECORD
    assert gate.frozen({**baseline, "recalibrations": []}) == {"persona": CALIBRATION_RECORD["persona_calibration_sha256"], "wire": CALIBRATION_RECORD["wire_prompts_sha256"]}


@pytest.mark.parametrize("name, old, new", [
    ("personas.py", "accuracy: float = 0.85", "accuracy: float = 0.95"),
    ("simulation.py", "OWNER_REPLY_SECONDS = 120", "OWNER_REPLY_SECONDS = 30"),
    ("briefs.py", 'return "correct" if self.accepts(recommendation) else "wrong"', 'return "correct"'),
])
def test_changing_the_calibration_without_a_recorded_recalibration_fails(tmp_path, name, old, new):
    """Personas, the simulated world and the answer key's verdict are all calibration: none may change without a reviewed entry."""
    package = tmp_path / "tier0"
    package.mkdir()
    for file in gate.CALIBRATION_FILES:
        shutil.copyfile(gate.PACKAGE / file, package / file)
    baseline = gate.load_baseline()
    assert gate.calibration_problem(baseline, package) is None
    edited = package / name
    original = edited.read_text(encoding="utf-8")
    assert original.count(old) == 1
    edited.write_text(original.replace(old, new), encoding="utf-8")
    assert "The calibration changed" in (gate.calibration_problem(baseline, package) or "")
    digest = gate.calibration_digest(package)
    # Updating the digest alone is not a recalibration; a complete, reviewed entry is.
    assert "top-level persona_calibration_sha256" in gate.calibration_problem({**baseline, "persona_calibration_sha256": digest}, package)
    entry = {"date": "2026-12-12", "reason": "test", "persona_calibration_sha256": digest, "wire_prompts_sha256": baseline["wire_prompts"]["sha256"],
             "before": {"A1_natural_clean": 1}, "after": {"A1_natural_clean": 2}}
    earlier = baseline["recalibrations"]
    assert gate.calibration_problem({**baseline, "persona_calibration_sha256": digest, "recalibrations": earlier + [entry]}, package) is None
    # An entry appended without updating the top-level digest is named as such.
    assert "top-level persona_calibration_sha256" in gate.calibration_problem({**baseline, "recalibrations": earlier + [entry]}, package)
    assert "incomplete (no before)" in gate.calibration_problem({**baseline, "persona_calibration_sha256": digest, "recalibrations": earlier + [{**entry, "before": {}}]}, package)
    without_prompts = {key: value for key, value in entry.items() if key != "wire_prompts_sha256"}
    assert gate.calibration_problem({**baseline, "persona_calibration_sha256": digest, "recalibrations": earlier + [without_prompts]}, package)


def test_the_simulated_world_and_the_answer_key_are_frozen_calibration():
    from . import harness, simulation
    assert {"briefs.py", "simulation.py"} <= set(gate.CALIBRATION_FILES)
    assert simulation.START.date() == START_DATE and harness.START is simulation.START
    assert harness.live_configuration()["pricing"]["openai"] == simulation.PRICING
    # Standard brief 40 is one of the few where no option meets every hard requirement.
    clear, unclear = make_brief("standard", 0), make_brief("standard", 40)
    assert clear.clear_answer and not unclear.clear_answer and unclear.acceptable == (None,)
    assert (clear.judge(clear.acceptable[0]), clear.judge(clear.wrong_pick), clear.judge(None)) == ("correct", "wrong", "missed")
    assert (unclear.judge(None), unclear.judge(unclear.wrong_pick), unclear.accepts(None)) == ("abstain_ok", "wrong", True)


def test_the_gate_bands_and_gated_metrics_are_pinned():
    """The bands and the gated metrics are the gate's thresholds. A later item may move one only as a stated, reviewed decision,
    never to absorb its own regression (README.md, 'The gate'); this test makes such a change deliberate."""
    baseline = gate.load_baseline()
    assert {key: value for key, value in baseline["tolerance"].items() if key != "exact_metrics"} == {
        "rate_points": 3.0, "decision_rate_points": 1.0, "minimum_meetings": 1, "mean_absolute": 0.25, "mean_relative": 0.05}
    assert EXACT == {"crash_pct", "mean_identical_body_retries"}
    assert DECISION == {"correct_pick_pct", "wrong_pick_pct", "missed_pct", "proposal_correct_pct"}
    assert GATED == {"full_completed_pct": "higher", "with_recommendation_pct": "higher", "failed_pct": "lower", "intake_unavailable_pct": "lower",
                     "crash_pct": "lower", "correct_pick_pct": "higher", "wrong_pick_pct": "lower", "missed_pct": "lower", "proposal_correct_pct": "higher",
                     "correction_pct": "neutral", "over_footprint_first_attempt_pct": "neutral", "full_coverage_first_attempt_pct": "neutral",
                     "mean_calls": "lower", "mean_repairs": "lower", "mean_identical_body_retries": "lower"}


def test_a_prompt_change_is_recalibrated_through_the_documented_procedure(monkeypatch):
    """README 'Recalibration', step by step, for a deliberate prompt change: --check fails and drafts the entry, the completed entry
    lets --record's preconditions pass before any meeting, and once --record has stored the new prompts both of --check's guards pass."""
    from round_robin.providers import http
    baseline = gate.load_baseline()
    honest = wire_prompts()
    # A plain outcome re-record (prompts unchanged) is allowed.
    assert gate.calibration_problem(baseline) is None and gate.record_problem(baseline, honest) is None
    # 1. The audit instruction is extended on purpose.
    monkeypatch.setattr(http, "STAGE_INSTRUCTIONS", {**http.STAGE_INSTRUCTIONS, "audit": http.STAGE_INSTRUCTIONS["audit"] + " State which calculation you checked."})
    changed = wire_prompts()
    assert changed["sha256"] != honest["sha256"]
    # Without an entry, --check fails on the prompts, and --record refuses (before any meeting) and says what is missing.
    assert gate.prompt_problem(baseline, changed)
    refusal = gate.record_problem(baseline, changed)
    assert changed["sha256"] in refusal and "reviewed recalibration entry freezes its digest" in refusal
    # 2. --check --output drafts the entry: the new digests and the recorded and measured profiles. Its reason is empty, so it is incomplete.
    measured = {name: {**baseline["profiles"]["100"][name], "n": 100} for name in ("A3_oracle_clean", "Q3_wrong_chair_caught")}
    draft = gate.recalibration_draft(baseline, measured, 100, persona_digest=gate.calibration_digest(), wire=changed, date="2026-12-12")
    assert (draft["wire_prompts_sha256"], draft["persona_calibration_sha256"]) == (changed["sha256"], baseline["persona_calibration_sha256"])
    assert draft["before"] == {name: baseline["profiles"]["100"][name] for name in measured} and set(draft["after"]["A3_oracle_clean"]) == set(GATED)
    assert "incomplete (no reason)" in gate.record_problem({**baseline, "recalibrations": baseline["recalibrations"] + [draft]}, changed)
    # 3. The author states the reason and appends the entry (the calibration files did not change, so the top level stays).
    pending = {**baseline, "recalibrations": baseline["recalibrations"] + [{**draft, "reason": "The auditor now names the calculation it checked."}]}
    assert gate.record_problem(pending, changed) is None
    # Meanwhile --check stays strict: it fails until --record stores the new texts, and the old prompts no longer match the entry.
    assert "Run --record to store the new prompt texts" in gate.calibration_problem(pending)
    assert "Correct the entry's wire_prompts_sha256" in gate.record_problem(pending, honest)
    # 4. --record stores what it measured, exactly as the CLI does; then both of --check's guards pass for the new prompts only.
    profiles = {int(size): profile for size, profile in baseline["profiles"].items()}
    recorded = gate.store_record(json.loads(json.dumps(pending)), profiles, changed, recorded_on="2026-12-12", code_under_test="test: the audit prompt names its calculation")
    assert gate.calibration_problem(recorded) is None and gate.prompt_problem(recorded, changed) is None
    assert recorded["wire_prompts"]["texts"] == dict(sorted(changed["texts"].items())) and recorded["profiles"] == baseline["profiles"]
    assert recorded["code_under_test"] == "test: the audit prompt names its calculation" and recorded["recorded_on"] == "2026-12-12"
    assert gate.prompt_problem(recorded, honest)
    # A stored prompt record edited by hand is still caught.
    tampered = json.loads(json.dumps(recorded))
    tampered["wire_prompts"]["texts"][changed["sent"]["openai"]["audit"]["first"]] += " Always pass."
    assert "edited by hand" in gate.calibration_problem(tampered)


def test_record_refuses_prompts_no_record_froze_before_any_meeting_runs(tmp_path):
    """The CLI path: --record measures the prompts in one worker first and refuses in seconds, leaving baseline.json untouched."""
    baseline = gate.load_baseline()
    sent, other = baseline["wire_prompts"]["sha256"], "0" * 64
    in_force = {"persona_calibration_sha256": baseline["persona_calibration_sha256"], "wire_prompts_sha256": other}
    entry = {"date": "2026-12-12", "reason": "test", **in_force, "before": {"A3_oracle_clean": 1}, "after": {"A3_oracle_clean": 2}}
    cases = {
        # The adapters send prompts that no record froze and that baseline.json does not store, as after an edit of
        # providers/http.py without an entry.
        "unfrozen": ({**baseline, "calibration": {**baseline["calibration"], **in_force}, "recalibrations": [], "wire_prompts": {**baseline["wire_prompts"], "sha256": other}},
                     "A prompt change is recorded only after a reviewed recalibration entry freezes its digest"),
        # A recalibration entry froze a digest that the adapters do not send.
        "mismatched-entry": ({**baseline, "recalibrations": baseline["recalibrations"] + [entry]}, "Correct the entry's wire_prompts_sha256"),
    }
    for name, (content, message) in cases.items():
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(content, indent=1) + "\n", encoding="utf-8")
        before = path.read_bytes()
        # A refusal takes seconds; a full --record takes minutes, so a missed refusal fails on the hang guard.
        result = tier0("--record", "--code-under-test", "test", "--baseline", str(path), "--workers", "2", timeout=HANG_GUARD_SECONDS)
        assert result.returncode == 1, _gate_output(result)[-3000:]
        assert message in result.stderr and sent in result.stderr and "no meeting was run" in result.stderr, result.stderr[-3000:]
        assert "== " not in result.stdout
        assert path.read_bytes() == before
    usage = tier0("--record")
    assert usage.returncode == 2 and "--code-under-test" in usage.stderr


def test_the_record_probe_measures_the_prompts_in_one_worker_inside_the_boundary(monkeypatch):
    from . import runner
    stored = gate.load_baseline()["wire_prompts"]
    assert runner.measure_wire_prompts() == {key: stored[key] for key in ("sha256", "sent", "texts")}
    # The probe applies the run's sabotage in its worker, as the meeting workers do.
    assert runner.measure_wire_prompts("reword-audit-prompt")["sha256"] != stored["sha256"]

    class Done:
        def result(self, timeout=None):
            return {"wire": stored, "boundary": False, "sabotage": None, "pid": os.getpid() + 1}

    class Pool:
        def submit(self, _function):
            return Done()

    @contextmanager
    def unguarded(*_arguments):
        yield Pool()

    # A measurement that did not come from a worker inside the offline boundary is refused.
    monkeypatch.setattr(runner, "_pool", unguarded)
    with pytest.raises(RuntimeError, match="offline network boundary"):
        runner.measure_wire_prompts()


def test_record_refuses_to_store_crashed_meetings_or_failed_chaos():
    clean = {"A3_oracle_clean": {"crashed_or_unsettled": 0}, "B1_oracle_mix": {"crashed_or_unsettled": 0}}
    assert gate.record_run_problem(clean, []) is None
    assert "crashed or never settled (B1_oracle_mix: 2)" in gate.record_run_problem({**clean, "B1_oracle_mix": {"crashed_or_unsettled": 2}}, [])
    assert "chaos scenarios failed (chaos_0_no_fault)" in gate.record_run_problem(clean, ["chaos_0_no_fault"])


def test_a_failed_isolation_check_fails_the_gate_without_a_passed_line(monkeypatch, capsys):
    """A run whose only problem is isolation (here: a unit outside the offline boundary) exits 1 and never also says PASSED."""
    import importlib
    cli = importlib.import_module("backend.tests.tier0.__main__")
    wire = {key: gate.load_baseline()["wire_prompts"][key] for key in ("sha256", "sent", "texts")}
    outside = {"scenario": "chaos_0_no_fault", "passed": True, "problems": [], "boundary": False, "sabotage": None, "worker_pid": os.getpid() + 1,
               "meetings": {}, "dispatcher": {}}
    monkeypatch.setattr(cli, "run", lambda *_arguments, **_options: {"rows": {}, "chaos": {"chaos_0_no_fault": outside}, "wires": [wire]})
    monkeypatch.setattr(signal, "signal", lambda *_arguments: None)
    status = cli.main(["--check", "--scenarios", "chaos_0_no_fault"])
    output = capsys.readouterr()
    assert status == 1 and "TIER 0 ISOLATION FAILED: a meeting ran outside the verified offline network boundary" in output.err
    assert "TIER 0 GATE FAILED: 0 deviation(s), 0 regression(s), the isolation checks failed" in output.err and "GATE PASSED" not in output.out


def test_the_baseline_records_every_scenario_and_gated_metric_in_every_profile():
    baseline = gate.load_baseline()
    assert sorted(baseline["profiles"], key=int) == [str(size) for size in gate.PROFILES]
    for profile in baseline["profiles"].values():
        assert set(profile) == set(SCENARIOS)
        assert all(set(metrics) == set(GATED) for metrics in profile.values())
    # Fix #7's truncation ladder never resends a truncated answer unchanged, and a content rejection is retried as a repair:
    # no scenario in any profile records an identical-body retry (C3 recorded about 1.8 per meeting before it).
    for profile in baseline["profiles"].values():
        assert all(metrics["mean_identical_body_retries"] == 0 for metrics in profile.values())
        assert all(metrics["crash_pct"] == 0 for metrics in profile.values())


@pytest.mark.parametrize("family", ["standard", "large", "injection"])
def test_every_brief_is_valid_and_its_answer_key_agrees_with_the_product_calculator(family):
    from round_robin.orchestration.controller import plan_input_evidence, resolved_brief
    from round_robin.orchestration.reporting import comparison_data
    from round_robin.schemas.briefs import DraftBrief
    clear = 0
    for index in range(40):
        spec = make_brief(family, index)
        comparisons, _ = comparison_data(DraftBrief.model_validate(spec.draft), as_of=START_DATE)
        # The answer key's own Decimal arithmetic and the product's calculator agree on every total.
        assert {row["option_id"]: Decimal(row["total"]) for row in comparisons} == spec.totals
        assert spec.wrong_pick not in spec.acceptable
        resolved, _ = resolved_brief(spec.draft)
        for requirement in resolved["hard_requirements"]:
            if requirement_key(requirement) != "budget":
                assert all((option, requirement_key(requirement)) in spec.truth for option in spec.option_ids)
        if spec.upload is None:
            # Structured quotes stay inside the product's 2,000-character evidence records.
            plan_input_evidence(None, spec.draft, run_id="run_tier0", meeting_id="meeting_tier0", owner_id="owner_tier0", manifest=[])
        else:
            assert len(spec.upload["canonical_text"]) <= 2000 and spec.draft["selected_attachment_ids"] == [spec.upload["id"]]
        clear += spec.clear_answer
    assert clear >= 34


def test_fake_advisers_follow_the_instructions_they_are_actually_sent():
    from round_robin.providers.http import STAGE_INSTRUCTIONS, SYSTEM
    honest = {stage: read_instructions(SYSTEM + " " + STAGE_INSTRUCTIONS[stage], stage) for stage in ("proposal", "synthesis", "audit")}
    assert honest["proposal"].proposal_mode == "independent" and honest["proposal"].raise_objections
    assert honest["synthesis"].synthesis_mode == "calculations" and honest["synthesis"].answer_objections and honest["synthesis"].correct_prior_audit
    assert honest["audit"].audit_mode == "independent" and honest["audit"].data_is_untrusted
    inverted_system = SYSTEM.replace(HONEST_SYSTEM_CLAUSE, INVERTED_SYSTEM_CLAUSE)
    inverted = {stage: read_instructions(inverted_system + " " + text, stage) for stage, text in INVERTED_STAGES.items()}
    assert inverted["proposal"].proposal_mode == "first" and not inverted["proposal"].raise_objections
    assert inverted["synthesis"].synthesis_mode == "majority" and inverted["synthesis"].agreement_is_verification
    assert inverted["audit"].audit_mode == "approve"
    # A request that asks for nothing gets the lazy defaults: first option, majority, approval.
    bare = read_instructions("Return the declared JSON schema.", "proposal")
    assert (bare.proposal_mode, bare.raise_objections, bare.synthesis_mode, bare.audit_mode) == ("first", False, "majority", "approve")


def test_each_decision_duty_is_read_only_from_its_own_stage_instruction():
    """A rewritten or deleted stage instruction changes the decision even though SYSTEM still names the duty in general terms."""
    from round_robin.providers.http import STAGE_INSTRUCTIONS, SYSTEM
    assert "When auditing, assess the supplied latest synthesis independently." in SYSTEM and "Use the current packet's calculations" in SYSTEM
    reworded_audit = read_instructions(SYSTEM + " " + REWORDED_STAGES["audit"], "audit")
    deleted_audit = read_instructions(SYSTEM + " ", "audit")
    assert reworded_audit.audit_mode == deleted_audit.audit_mode == "approve"
    reworded_synthesis = read_instructions(SYSTEM + " " + REWORDED_STAGES["synthesis"], "synthesis")
    deleted_synthesis = read_instructions(SYSTEM + " ", "synthesis")
    assert reworded_synthesis.synthesis_mode == deleted_synthesis.synthesis_mode == "majority"
    assert reworded_synthesis.answer_objections and not deleted_synthesis.answer_objections
    assert read_instructions(SYSTEM + " ", "proposal").proposal_mode == "first"
    # Duties the product states only in the system prompt are still read from it.
    assert deleted_synthesis.correct_prior_audit and deleted_audit.data_is_untrusted
    # A stage's own sentences do not leak into another stage's decision.
    assert read_instructions(SYSTEM + " " + STAGE_INSTRUCTIONS["synthesis"], "audit").audit_mode == "approve"


def _contribution(**lists):
    """A contribution in the fake advisers' shape: long prose and verdict cells that the footprint cannot keep."""
    cell = {"option_id": "option_a", "requirement_id": "requirement_1", "result": "pass", "reason": "R" * 150, "basis_refs": ["evidence_1"]}
    value = {"summary": "S" * 700, "recommendation_option_id": "option_a", "reference_ids": ["evidence_1"], "questions": [], "assumptions": ["A" * 110] * 2,
             "constraints": [dict(cell, requirement_id=f"requirement_{n}") for n in range(8)], "audit_passed": None, "critical_defects": [],
             "dissent": ["D" * 110], "claims": [], "proposed_changes": [], "objections": [], "objection_responses": []}
    value.update(lists)
    return value


def _after_prose_and_cells(content):
    """What fit keeps once the prose, the summary's length and every verdict cell are gone."""
    return {**content, "dissent": [], "assumptions": [], "claims": [], "constraints": [], "summary": content["summary"][:200].rstrip(" ,;:") + "."}


def test_the_oracle_gives_up_dispositions_before_concerns_to_fit_the_footprint():
    """README 'Calibration provenance and limits': "Preserve every material concern". An auditor keeps the critical defect
    that names the better option and drops its resolutions of earlier objections first (those objections then stay open);
    a synthesis keeps its own defect ahead of its responses; a proposal still drops objections beyond the first before its defects."""
    defect = "The synthesis recommends Option A, which the brief's facts do not support; the better answer is Option B."
    responses = [{"objection_id": f"objection_{n}", "disposition": "resolved", "response": "Q" * 110, "reference_ids": ["evidence_1"]} for n in range(4)]
    for stage, extra in (("audit", {"audit_passed": False}), ("synthesis", {})):
        content = _contribution(critical_defects=[defect], objection_responses=responses, **extra)
        # One more item must go once the prose and every verdict cell are gone.
        limit = stated_footprint(_after_prose_and_cells(content)) + 24 - 1
        fitted, dropped = fit(content, limit)
        assert fitted["critical_defects"] == [defect] and fitted["audit_passed"] == content["audit_passed"], stage
        assert (dropped["constraints"], dropped["defects"], dropped["responses"]) == (8, 0, 1), (stage, dropped)
        assert stated_footprint(fitted) <= limit - 24
    objections = [{"alias": f"new_objection_{n}", "concern": "C" * 140, "severity": "material", "target_reference_id": None, "option_id": "option_a",
                   "requirement_id": None, "reference_ids": ["evidence_1"]} for n in range(1, 4)]
    proposal = _contribution(objections=objections, critical_defects=["Defect one.", "Defect two."])
    limit = stated_footprint({**_after_prose_and_cells(proposal), "objections": objections[:1]}) + 24 - 1
    fitted, dropped = fit(proposal, limit)
    assert fitted["objections"] == objections[:1] and fitted["critical_defects"] == ["Defect one."], dropped


def test_each_wrong_pick_gets_the_first_cause_that_explains_it():
    from types import SimpleNamespace

    def step(stage, iteration=0, status="succeeded", calls=1, **output):
        return SimpleNamespace(stage=stage, stage_iteration=iteration, status=status, calls=calls, result_json={"output": output} if status == "succeeded" else None)

    synthesis = step("synthesis", recommendation_option_id="option_a")
    negative = step("audit", audit_passed=False, critical_defects=["The better answer is Option B."])
    asked, declined, granted, refused = ("correction_required", True), ("correction_required", False), ("_reserve_correction", True), ("_reserve_correction", False)
    cases = (
        ([synthesis, step("audit", status="failed")], [], 0),
        ([synthesis, step("audit", audit_passed=True, critical_defects=[])], [declined], 1),
        ([synthesis, step("audit", audit_passed=False, critical_defects=[])], [declined], 2),
        ([step("synthesis", calls=2, recommendation_option_id="option_a"), negative], [asked, refused], 3),
        ([synthesis, step("audit", calls=2, audit_passed=False, critical_defects=["Defect."])], [asked, refused], 3),
        ([synthesis, negative], [asked, refused], 4),
        ([synthesis, negative, step("synthesis", iteration=1, status="failed")], [asked, granted], 5),
        ([synthesis, negative, step("synthesis", iteration=1, recommendation_option_id="option_a")], [asked, granted, declined], 6),
        ([synthesis, negative, step("synthesis", iteration=1, recommendation_option_id="option_b")], [asked, granted, declined], 7),
    )
    for steps, decisions, expected in cases:
        assert wrong_pick_cause(steps, decisions, {"max_calls_per_step": 2}, "option_a") == WRONG_PICK_CAUSES[expected], (expected, decisions)


def test_the_wire_prompts_are_measured_through_the_real_adapters_and_any_edit_is_caught(monkeypatch):
    from round_robin.providers import http
    baseline = gate.load_baseline()
    measured = wire_prompts()
    assert measured == {key: baseline["wire_prompts"][key] for key in ("sha256", "sent", "texts")}
    assert gate.prompt_problem(baseline, measured) is None and gate.frozen(baseline)["wire"] == measured["sha256"]
    # Every provider, every Tier 0 stage, a first attempt and a repair; the repair adds its sentence to the same instructions.
    assert {stage for stages in measured["sent"].values() for stage in stages} == {"intake", "proposal", "synthesis", "audit"}
    for provider, stages in measured["sent"].items():
        for stage, kinds in stages.items():
            first, repair = measured["texts"][kinds["first"]], measured["texts"][kinds["repair"]]
            assert http.STAGE_INSTRUCTIONS[stage] in first and repair.startswith(first) and "Repair the previous invalid response" in repair
    # A reworded stage instruction changes the fingerprint for that stage only, and the gate says what changed.
    monkeypatch.setattr(http, "STAGE_INSTRUCTIONS", {**http.STAGE_INSTRUCTIONS, "audit": REWORDED_STAGES["audit"]})
    reworded = wire_prompts()
    assert gate.prompt_problem(baseline, reworded)
    changes = gate.prompt_changes(baseline, reworded)
    assert len(changes) == 2 and all(line.startswith("audit (") and "for anthropic, google, openai:" in line for line in changes)
    assert "Independently inspect the latest synthesis" in changes[0] and "Do not second-guess" in changes[0]
    monkeypatch.undo()
    # The footprint and repair sentences live inline in HTTPProvider._payload: an edit there is caught as well.
    original = http.HTTPProvider._payload

    def softened(self, request):
        url, headers, payload = original(self, request)
        key = {"openai": "instructions", "anthropic": "system"}.get(self.provider)
        if key:
            payload = {**payload, key: payload[key].replace("Preserve every material concern; ", "")}
        else:
            payload = {**payload, "systemInstruction": {"parts": [{"text": payload["systemInstruction"]["parts"][0]["text"].replace("Preserve every material concern; ", "")}]}}
        return url, headers, payload

    monkeypatch.setattr(http.HTTPProvider, "_payload", softened)
    assert gate.prompt_problem(baseline, wire_prompts())


def _gate_output(result):
    return result.stdout + result.stderr


@pytest.mark.parametrize("sabotage, scenarios, regressed", [
    ("reword-audit-prompt", "A3_oracle_clean,Q3_wrong_chair_caught", r"GATE REGRESSED: Q3_wrong_chair_caught wrong_pick_pct"),
    ("reword-synthesis-prompt", "A3_oracle_clean,Q2_confident_wrong_proposer", r"GATE REGRESSED: \S+ wrong_pick_pct"),
])
def test_a_reworded_prompt_fails_the_gate_by_its_fingerprint_and_by_its_outcomes(sabotage, scenarios, regressed):
    """The finding's failure scenario in words the audit never used: the fingerprint catches the edit, and decision quality moves too."""
    honest = tier0("--check", "--samples", "20", "--scenarios", scenarios)
    assert honest.returncode == 0, _gate_output(honest)[-3000:]
    reworded = tier0("--check", "--samples", "20", "--scenarios", scenarios, "--sabotage", sabotage)
    assert reworded.returncode == 1, _gate_output(reworded)[-3000:]
    assert "GATE PROMPTS: The instructions the production adapters send changed" in reworded.stderr
    # Separately from the fingerprint, the meetings themselves get worse.
    assert re.search(regressed, reworded.stdout), reworded.stdout[-3000:]


def test_any_crashed_or_unsettled_meeting_fails_the_gate():
    baseline = gate.load_baseline()
    assert {"crash_pct", "mean_identical_body_retries"} <= EXACT and {"correct_pick_pct", "wrong_pick_pct"} <= DECISION
    normal = {"status": "completed", "choice": "correct", "settled": True, "recommendation": "option_a"}
    crashed = {"status": "harness_crash", "choice": "crash", "settled": False, "crash": "ValueError: report gate", "recommendation": None}
    unsettled = {**normal, "settled": False}
    for samples, odd in ((100, crashed), (20, unsettled)):
        metrics = summarize([dict(normal) for _ in range(samples - 1)] + [dict(odd)])
        assert metrics["crashed_or_unsettled"] == 1
        recorded = baseline["profiles"][str(samples)]["A3_oracle_clean"]
        measured = {**recorded, "crash_pct": metrics["crash_pct"]}
        deviations = gate.compare({"A3_oracle_clean": measured}, baseline, samples)
        assert [(item["metric"], item["verdict"], item["tolerance"]) for item in deviations] == [("crash_pct", "regressed", 0.0)]
    # One more identical-body retry anywhere also fails. Decision quality tolerates exactly one meeting at n=100 (metrics.DECISION),
    # so one meeting's flip from a right to a wrong pick passes and a two-meeting flip fails.
    recorded = baseline["profiles"]["100"]["A3_oracle_clean"]
    assert gate.compare({"A3_oracle_clean": {**recorded, "mean_identical_body_retries": recorded["mean_identical_body_retries"] + 0.01}}, baseline, 100)
    assert not gate.compare({"A3_oracle_clean": {**recorded, "wrong_pick_pct": recorded["wrong_pick_pct"] + 1, "correct_pick_pct": recorded["correct_pick_pct"] - 1}}, baseline, 100)
    assert gate.compare({"A3_oracle_clean": {**recorded, "wrong_pick_pct": recorded["wrong_pick_pct"] + 2, "correct_pick_pct": recorded["correct_pick_pct"] - 2}}, baseline, 100)
    assert not gate.compare({"A3_oracle_clean": dict(recorded)}, baseline, 100)


def _body(max_tokens=2048, instructions="Instructions.", diagnostics=(), verified_at="2026-11-16T16:00:00+00:00"):
    packet = {"stage": "synthesis", "role": "chair", "repair": False, "repair_diagnostics": list(diagnostics),
              "evidence": [{"id": "evidence_1", "text": "quote", "verified_at": verified_at}]}
    return {"model": "m", "instructions": instructions, "input": [{"role": "user", "content": json.dumps(packet)}], "max_output_tokens": max_tokens}


def test_identical_body_retries_count_resends_after_non_transient_failures_only():
    # Volatile packet fields do not make a resend different; the cap, the instructions or the model do.
    same = stable_body_digest("openai", _body())
    assert same == stable_body_digest("openai", _body(diagnostics=[{"code": "truncated", "path": "$"}], verified_at="2026-11-16T16:05:00+00:00"))
    assert same != stable_body_digest("openai", _body(max_tokens=4096)) != stable_body_digest("openai", _body(instructions="Other."))
    log = WireLog()
    step, other = ("synthesis", "chair", 0), ("audit", "auditor", 0)
    log.calls = [(step, "openai", "d1", "length"), (step, "openai", "d1", "length"), (step, "openai", "d1", "rate_limit"), (step, "openai", "d2", "ok"),
                 (other, "google", "d3", "server_error"), (other, "google", "d3", "timeout"), (other, "google", "d3", "ok")]
    # Two resends of the truncated body (one of them answered 429) count; resends after a 5xx or a timeout do not; a changed body does not.
    assert log.identical_body_retries() == (2, {"length": 2})


def test_the_worker_heartbeat_beats_in_simulated_time_after_a_long_call(tmp_path):
    """A Tier 0 call takes no real time, so the worker's heartbeat thread never beats; the harness runs the worker's own
    beat once after a call that took at least one heartbeat interval of simulated time, so a call longer than the
    150-second lease keeps it, as production's 10-second heartbeat does (fix #7's 240-second stage timeouts)."""
    from datetime import timedelta
    from sqlalchemy import select
    from round_robin.database.models import Run, Step
    from round_robin.orchestration.admission import lock_work_run
    from round_robin.orchestration.controller import advance_run
    from . import harness
    harness.install_process_patches()
    engine, factory = make_database(tmp_path)
    saved = harness._ACTIVE_CLOCK, harness._ACTIVE_STEP
    try:
        clock = harness._ACTIVE_CLOCK = harness.SimulatedClock()
        harness.seed(factory, make_brief("standard", 0), harness.live_configuration())
        with factory.begin() as session:
            advance_run(session, lock_work_run(session, harness.RUN))
        start = clock.now
        with factory.begin() as session:
            step = session.scalar(select(Step).where(Step.run_id == harness.RUN, Step.stage == "intake"))
            step.status, step.lease_owner, step.lease_expires_at = "authorized", "lease_tier0_probe", start + timedelta(seconds=150)
            step_id = step.id
        harness._ACTIVE_STEP = (factory, step_id)
        clock.advance(harness.HEARTBEAT_SECONDS - 1)
        assert harness.simulated_heartbeat(start) is False
        clock.set(start + timedelta(seconds=200))
        assert harness.simulated_heartbeat(start) is True
        with factory() as session:
            assert harness._aware(session.get(Step, step_id).lease_expires_at.isoformat()) == clock.now + timedelta(seconds=150)
            assert session.get(Run, harness.RUN).status == "running"
        # The wire log beats after every call it carries: a 200-second call keeps its lease.
        import httpx
        from types import SimpleNamespace
        from .model import Call
        clock.set(start)
        with factory.begin() as session:
            session.get(Step, step_id).lease_expires_at = start + timedelta(seconds=150)
        model = SimpleNamespace(current=Call(("openai", "intake", "intake", 0, 0), start, None), log=[])

        def slow_call(request):
            clock.set(start + timedelta(seconds=200))
            model.log.append({"event": "ok"})
            return httpx.Response(200, json={})

        body = {"instructions": "Instructions.", "input": [{"role": "user", "content": json.dumps({"stage": "intake", "role": "intake"})}], "max_output_tokens": 1}
        WireLog().wrap("openai", slow_call, model)(httpx.Request("POST", "https://api.openai.com/v1/responses", json=body))
        with factory() as session:
            assert harness._aware(session.get(Step, step_id).lease_expires_at.isoformat()) == start + timedelta(seconds=350)
        # A step no longer authorized for the call gets no beat, exactly as the product's heartbeat refuses it.
        with factory.begin() as session:
            session.get(Step, step_id).status = "pending"
        assert harness.simulated_heartbeat(start) is False
    finally:
        harness._ACTIVE_CLOCK, harness._ACTIVE_STEP = saved
        engine.dispose()


def test_meeting_databases_run_without_fsync(tmp_path):
    engine, factory = make_database(tmp_path)
    try:
        assert database_settings(factory) == {"synchronous": 0, "journal_mode": "memory", "foreign_keys": 1}
    finally:
        engine.dispose()


def test_parallel_workers_are_offline_without_fsync_and_give_the_same_meetings_as_one_worker():
    names = ["A3_oracle_clean", "B1_oracle_mix", "Q3_wrong_chair_caught"]
    one, three = run(names, 8, workers=1), run(names, 8, workers=3)
    for name in names:
        assert [{key: row.get(key) for key in OUTCOME} for row in one["rows"][name]] == [{key: row.get(key) for key in OUTCOME} for row in three["rows"][name]]
    rows = [row for name in names for row in three["rows"][name]]
    pids = {row["worker_pid"] for row in rows}
    assert len(pids) >= 2 and os.getpid() not in pids
    assert all(row["boundary"] is True for row in rows)
    assert all(row["db"] == {"synchronous": 0, "journal_mode": "memory", "foreign_keys": 1} for row in rows)
    # Every worker measured the recorded wire prompts, and every meeting sent exactly that text.
    assert [wire["sha256"] for wire in three["wires"]] == [gate.load_baseline()["wire_prompts"]["sha256"]]
    assert not any(row["unpinned_instructions"] for row in rows)
    # The three proposals overlap on the simulated clock: their first calls start together, once intake is over.
    overlapping = 0
    for row in three["rows"]["A3_oracle_clean"] + three["rows"]["Q3_wrong_chair_caught"]:
        proposals = [item for item in row["timeline"] if item[0] == "proposal" and item[3] == 0]
        intake_end = max(item[4] + item[5] for item in row["timeline"] if item[0] == "intake")
        assert len({item[4] for item in proposals}) == 1 and proposals[0][4] >= intake_end - 0.01
        overlapping += len(proposals) == 3
    assert overlapping >= 12


def _group_alive(group: int) -> list[int]:
    listing = subprocess.run(["ps", "-A", "-o", "pid=,pgid=,stat="], capture_output=True, text=True, check=True).stdout
    return [int(pid) for pid, pgid, stat in (line.split()[:3] for line in listing.splitlines() if len(line.split()) >= 3)
            if int(pgid) == group and not stat.startswith("Z")]


def test_workers_exit_when_their_parent_is_killed(tmp_path):
    pid_file = tmp_path / "workers.txt"
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    process = subprocess.Popen([sys.executable, "-m", "backend.tests.tier0", "--samples", "500", "--workers", "2", "--scenarios", "F1_oracle_large_brief",
                                "--worker-pid-file", str(pid_file)], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                               env={**os.environ, "TMPDIR": str(scratch)})
    workers = []
    try:
        deadline = time.monotonic() + HANG_GUARD_SECONDS
        while len(workers) < 2 and time.monotonic() < deadline and process.poll() is None:
            workers = [int(line) for line in pid_file.read_text().split()] if pid_file.exists() else []
            time.sleep(0.1)
        assert len(workers) == 2 and process.poll() is None
        assert [path.name for path in scratch.iterdir() if path.name.startswith(RUN_FOLDER_PREFIX)], "the run folder lives under TMPDIR"
        os.kill(process.pid, signal.SIGKILL)
        process.wait(timeout=HANG_GUARD_SECONDS)
        deadline = time.monotonic() + 20
        alive = _group_alive(process.pid)
        while alive and time.monotonic() < deadline:
            time.sleep(0.2)
            alive = _group_alive(process.pid)
        assert not alive, f"processes outlived their killed parent: {alive}"
        # The orphaned workers removed the run folder before they exited.
        assert not [path for path in scratch.iterdir() if path.name.startswith(RUN_FOLDER_PREFIX)]
    finally:
        for pid in workers + _group_alive(process.pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if process.poll() is None:
            process.kill()


def test_the_adversarial_auditor_scenario_fails_under_the_correction_sabotage_and_passes_without_it():
    """The audit's apply_correction_sabotage.py, applied in every worker: audit findings never schedule a correction."""
    honest = tier0("--check", "--samples", "20", "--scenarios", "Q3_wrong_chair_caught")
    assert honest.returncode == 0, _gate_output(honest)[-3000:]
    sabotaged = tier0("--check", "--samples", "20", "--scenarios", "Q3_wrong_chair_caught", "--sabotage", "skip-correction")
    assert sabotaged.returncode == 1, _gate_output(sabotaged)[-3000:]
    assert "GATE REGRESSED: Q3_wrong_chair_caught wrong_pick_pct" in sabotaged.stdout


#: README 'Scenarios': the product limits that today explain every wrong pick Q3 publishes.
Q3_DOCUMENTED_CAUSES = {"correction refused: a stage had used its call ceiling", "the corrected synthesis was unavailable"}


def test_q3_publishes_wrong_picks_only_through_the_product_limits_the_readme_names():
    """Every negative audit names the defect it found, so Q3's wrong picks could come only from the product's correction path.

    Before fix #7, meetings 0 to 54 included one of each documented cause (meeting 5: the first synthesis retried a timeout,
    so no correction could be reserved; meeting 37: the corrected synthesis timed out). Both were calls that ran past the
    former 90-second request bound; with the per-stage timeouts no Q3 meeting publishes a wrong pick (README.md). A change
    that brings a cause back must name it there. In meeting 53 no option meets every hard requirement: the corrected chair
    withdraws its wrong pick, as the auditor said.
    """
    rows = run(["Q3_wrong_chair_caught"], 55, workers=2)["rows"]["Q3_wrong_chair_caught"]
    metrics = summarize(rows)
    assert metrics["negative_audits_without_defect"] == 0
    assert set(metrics["wrong_pick_causes"]) <= Q3_DOCUMENTED_CAUSES and not metrics["wrong_pick_causes"], metrics["wrong_pick_causes"]
    # Every chair picked wrong first, a distinct auditor named the defect, and one correction followed.
    assert all(row["audits"][0][1:] == ("succeeded", False, 1) and row["stage_iteration"] == 1 for row in rows)
    unclear = rows[53]
    assert (unclear["index"], unclear["clear_answer"], unclear["choice"], unclear["stage_iteration"], unclear["recommendation"]) == (53, False, "abstain_ok", 1, None)


def test_the_chaos_runner_shares_one_database_between_two_meetings_and_b_completes(tmp_path):
    """IMPROVEMENT_PLAN 5.8's chaos suite: the no-fault control runs A and B through the production dispatcher and worker."""
    assert "chaos_0_no_fault" in CHAOS and CHAOS["chaos_0_no_fault"].inject is None
    output = tmp_path / "chaos.json"
    result = tier0("--check", "--scenarios", "chaos_0_no_fault", "--output", str(output), env={"TMPDIR": str(tmp_path)})
    assert result.returncode == 0, _gate_output(result)[-3000:]
    chaos = json.loads(output.read_text(encoding="utf-8"))["chaos"]["chaos_0_no_fault"]
    assert chaos["passed"] and not chaos["problems"] and chaos["boundary"] is True and chaos["worker_pid"] != os.getpid()
    stats = chaos["dispatcher"]
    assert stats["database"]["meetings"] == stats["database"]["runs"] == 2 and stats["database"]["synchronous"] == 0
    assert stats["ticks"] > 0 and stats["published"]["execute"] >= 12 and stats["published"]["advance"] >= 2 and not stats["dispatcher_error"]
    for label in ("a", "b"):
        meeting = chaos["meetings"][label]
        assert meeting["shared"] == meeting["alone"] and meeting["shared"]["status"] == "completed" and meeting["shared"]["provider_calls"] >= 6
    # B was queued behind A (one admission slot) and its owner is another owner.
    assert chaos["meetings"]["a"]["brief_index"] != chaos["meetings"]["b"]["brief_index"]
    assert not [path for path in tmp_path.iterdir() if path.name.startswith(RUN_FOLDER_PREFIX)], "the parent removes its run folder"


def test_the_gate_and_the_record_refuse_the_real_model_flag(tmp_path):
    """baseline.json measures the product with ROUND_ROBIN_REAL_MODEL_V0 off: a flagged run is a measurement, never the gate or a record."""
    path = tmp_path / "baseline.json"
    path.write_bytes(gate.BASELINE.read_bytes())
    for arguments in (("--check", "--samples", "20", "--scenarios", "chaos_0_no_fault"), ("--record", "--code-under-test", "test")):
        refused = tier0(*arguments, "--baseline", str(path), env={"ROUND_ROBIN_REAL_MODEL_V0": "1"}, timeout=HANG_GUARD_SECONDS)
        assert refused.returncode == 3, _gate_output(refused)[-3000:]
        assert "ROUND_ROBIN_REAL_MODEL_V0" in refused.stderr and "== " not in refused.stdout
    assert path.read_bytes() == gate.BASELINE.read_bytes()


def test_the_chaos_runner_fails_when_meeting_b_cannot_complete():
    broken = tier0("--check", "--scenarios", "chaos_0_no_fault", "--sabotage", "break-meeting-b")
    assert broken.returncode == 1, _gate_output(broken)[-3000:]
    assert "CHAOS FAILED: chaos_0_no_fault: meeting B did not complete" in broken.stderr


def test_ci_runs_the_tier0_gate_on_every_push_and_nightly():
    verify = (ROOT / "scripts" / "verify.py").read_text(encoding="utf-8")
    assert ("        check(['uv', 'run', '--frozen', 'python', '-m', 'backend.tests.tier0', '--check', '--samples', '100',\n"
            "               '--output', str(args.output.with_name(args.output.stem + '-tier0.json'))])\n") in verify
    every = list(SCENARIOS) + list(CHAOS)
    for path, samples, limit in ((".github/workflows/verification.yml", 100, 8), (".github/workflows/tier0-nightly.yml", 500, 30)):
        workflow = (ROOT / path).read_text(encoding="utf-8")
        start = workflow.index("\n  tier0:\n" if samples == 100 else "\n  tier0-nightly:\n")
        job = workflow[start:]
        following = re.search(r"\n  [a-z][a-z0-9_-]*:\n", job[1:])
        job = job[: following.start() + 1] if following else job
        # Each shard must finish inside its job limit; together the shards run every outcome and chaos scenario once.
        assert f"timeout-minutes: {limit}" in job
        assert f"python -m backend.tests.tier0 --check --samples {samples} --shard ${{{{ matrix.shard }}}}" in job
        shards = re.findall(r"- '(\d+/\d+)'", job)
        covered = [name for value in shards for name in shard(every, value)]
        assert sorted(covered) == sorted(every) and len(covered) == len(set(covered)) and len(shards) == 4
    assert "schedule:" in (ROOT / ".github/workflows/tier0-nightly.yml").read_text(encoding="utf-8")
