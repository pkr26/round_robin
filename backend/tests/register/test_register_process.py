"""Register checks for process findings: evidence of quality, of real use, and of honest records.

These are class (a1, process) findings. Their checks look at the repository and
its tooling rather than one module, and each names the deliverable that closes it.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys

from audit_register import ROOT, assert_corrected, finding
from register_support import CLOSURE_ENTRY, RECORDER, ClosureProject


# The green logs the November-17 generator read (SESSION-TOOL01's probe, root/probe_record_binding.py).
STALE_LOGS = ("pytest-release.log", "frontend-complete.log", "postgres.log", "browser-sample.log", "contracts-check.log",
              "build-accepted.log", "typecheck-accepted.log")


@finding("tooling-ci-contracts-1")
def test_ci_measures_answer_quality_and_catches_an_inverted_prompt():
    """Fix #2 (Tier 0) closes this: the standard commands run a meeting-level quality harness.

    The audit's probe inverted the prompts (proposers pick the first option, the
    synthesizer follows the majority, the auditor always passes) and every CI
    check stayed green. The harness must fail under that sabotage; this check
    asks it through ``python -m backend.tests.tier0 --check --samples 20
    --sabotage invert-prompts``. It must fail because decision quality moved, not
    only because the prompt text changed, and it must also fail when the
    finding's own failure scenario is written in words the audit never used
    (``--sabotage reword-audit-prompt``: "check the JSON, then pass it; do not
    second-guess the chair").
    """
    harness = ROOT / "backend" / "tests" / "tier0" / "__main__.py"
    commands = (ROOT / "scripts" / "verify.py").read_text(encoding="utf-8")
    assert_corrected(harness.is_file() and "backend.tests.tier0" in commands,
                     "No CI or audit step measures answer quality: there is no decision-quality harness in the standard commands")
    def tier0(*arguments):
        return subprocess.run([sys.executable, "-m", "backend.tests.tier0", "--check", "--samples", "20", *arguments],
                              cwd=ROOT, capture_output=True, text=True, timeout=600)

    honest, sabotaged = tier0(), tier0("--sabotage", "invert-prompts")
    assert_corrected(honest.returncode == 0, f"The decision-quality harness does not pass on the unchanged prompts (exit {honest.returncode})")
    # Exit 2 is an argument error and a missing module is no harness at all: neither is a detected regression.
    assert_corrected(sabotaged.returncode not in {0, 2} and "unrecognized arguments" not in sabotaged.stderr and "No module named" not in sabotaged.stderr,
                     f"The decision-quality harness does not fail when the prompts are inverted (exit {sabotaged.returncode})")
    picks = re.compile(r"GATE REGRESSED: \S+ (correct|wrong)_pick_pct")
    assert_corrected(bool(picks.search(sabotaged.stdout)),
                     "The inverted prompts do not move decision quality: no scenario's correct or wrong picks regressed")
    reworded = tier0("--scenarios", "A3_oracle_clean,Q3_wrong_chair_caught", "--sabotage", "reword-audit-prompt")
    assert_corrected(reworded.returncode == 1 and "GATE PROMPTS" in reworded.stderr and bool(picks.search(reworded.stdout)),
                     "A reworded audit prompt (the finding's failure scenario in new words) leaves the gate green "
                     f"or decision quality unchanged (exit {reworded.returncode})")


@finding("real-llm-robustness-2")
def test_the_suite_sends_realistically_sized_answers_through_the_real_adapters(tmp_path):
    """Fix #2 (Tier 0) closes this: natural-length fake advisers, and a gate that sees what happens to them.

    Every simulated and fixture contribution was a small fraction of the 8,000-byte
    footprint, so the audit's mutant (validate_output rejects every answer that
    assesses two or more option x requirement pairs) survived all 1,294 provider
    tests. Tier 0's natural advisers must send instruction-compliant answers (every
    option against every hard requirement) at natural length through the production
    adapters, and the standard gate must fail under that mutant.
    """
    harness = ROOT / "backend" / "tests" / "tier0" / "__main__.py"
    assert_corrected(harness.is_file(), "No fixture or simulated adviser produces a realistically sized contribution: there is no realistic fake-model suite")
    output = tmp_path / "natural.json"
    natural = subprocess.run([sys.executable, "-m", "backend.tests.tier0", "--samples", "20", "--scenarios", "A1_natural_clean", "--output", str(output)],
                             cwd=ROOT, capture_output=True, text=True, timeout=600)
    assert natural.returncode == 0, natural.stderr[-3000:]
    a1 = json.loads(output.read_text(encoding="utf-8"))["scenarios"]["A1_natural_clean"]
    assert_corrected(a1["full_coverage_first_attempt_pct"] == 100 and a1["median_first_footprint"] > 8000 and a1["over_footprint_first_attempt_pct"] >= 90,
                     "The suite's advisers do not send full-coverage answers of realistic size "
                     f"(coverage {a1['full_coverage_first_attempt_pct']}%, median footprint {a1['median_first_footprint']}, over 8,000: {a1['over_footprint_first_attempt_pct']}%)")
    mutant = subprocess.run([sys.executable, "-m", "backend.tests.tier0", "--check", "--samples", "20", "--scenarios", "A3_oracle_clean,B1_oracle_mix",
                             "--sabotage", "reject-multipair"], cwd=ROOT, capture_output=True, text=True, timeout=600)
    assert_corrected(mutant.returncode == 1 and "GATE REGRESSED" in mutant.stdout,
                     f"The audit's multi-pair mutant survives the suite: rejecting every multi-pair answer leaves the gate green (exit {mutant.returncode})")


@finding("audit-history-trajectory-1")
def test_real_meetings_have_been_run_and_read():
    """A0b.6 closes this: ten real meetings on the owner's own decisions, every transcript read.

    The record lives in docs/evidence/real-meetings/index.json: one item per
    meeting with "mode": "live", a positive "provider_calls" count and
    "owner_read": true. Producing it needs live calls, which this programme
    never makes, so the entry is requires-live-conformance.
    """
    index = ROOT / "docs" / "evidence" / "real-meetings" / "index.json"
    meetings = json.loads(index.read_text(encoding="utf-8")).get("meetings", []) if index.is_file() else []
    read = [item for item in meetings if item.get("mode") == "live" and int(item.get("provider_calls", 0)) > 0 and item.get("owner_read") is True]
    assert_corrected(len(read) >= 10, f"No real provider call or user session exists: {len(read)} real meetings have been run and read (A0b.6 needs ten)")


@finding("docs-product-plans-5")
def test_the_visual_build_that_skipped_its_demand_gate_is_out_of_production():
    """Both halves of the finding: the ungated visual build leaves production, and the gated debate and perspectives get built.

    D2 closes the first half: the visual, image and native subsystem is
    quarantined, then deleted behind an archive tag. The second half closes
    when the entries that prove the debate (vision-gap-1) and the assigned
    perspectives (deliberation-science-3) have closed, which the binding
    allows only while their own checks pass. The real-meeting evidence path
    is audit-history-trajectory-1.
    """
    shipped = [path for path in ("backend/src/round_robin/visual", "backend/src/round_robin/providers/images.py",
                                 "backend/src/round_robin/worker/image_tasks.py", "scripts/native-renderer.mjs") if (ROOT / path).exists()]
    assert_corrected(not shipped, f"The visual and native build that waived its demand gate is still production code: {shipped}")
    entries = {entry["id"]: entry for entry in json.loads((ROOT / "docs/audits/2026-11-29/register.json").read_text(encoding="utf-8"))["entries"]}
    unbuilt = [identity for identity in ("vision-gap-1", "deliberation-science-3") if entries[identity]["status"] not in {"passing", "superseded-by-redesign"}]
    assert_corrected(not unbuilt, f"The debate and the perspectives that the kept gate left unbuilt are still unproven: {unbuilt} remain open")


@finding("SESSION-TOOL01")
def test_the_repair_record_generator_refuses_stale_logs(tmp_path):
    """The November-17 scenario, against whatever records closures now: keep green logs, change the source, record again.

    The retired generator (docs/evidence/algorithm-fixes-2026-11-17/finalize.py) parsed those logs, marked all
    17 closures verified and hashed the changed, invalid source. While it exists it can do so again, so it must
    be gone. Its replacement, scripts/record_closure.py, must run the strict test itself, refuse to record on
    the changed source, and leave the earlier green receipt as it was; and the CI check must refuse a commit
    that carries that earlier receipt with the changed source.
    """
    fixes = ROOT / "docs" / "evidence" / "algorithm-fixes-2026-11-17"
    finalizer = fixes / "finalize.py"
    assert_corrected(not finalizer.exists(), "The record generator that rebinds old green logs to changed, invalid source "
                                             "(docs/evidence/algorithm-fixes-2026-11-17/finalize.py) is still in the repository")
    assert_corrected(RECORDER.is_file(), "No closure recorder runs the check itself and binds its closure to the inputs it ran on")
    # Arrange: a scratch repository that keeps the actual green logs of November 17 next to its source.
    logs = {f"docs/evidence/green-logs/{name}": (fixes / "root" / name).read_bytes() for name in STALE_LOGS}
    project = ClosureProject(tmp_path, files=logs)
    project.fix_and_flip()
    green = project.record()
    assert green.returncode == 0, green.stdout + green.stderr
    earlier = project.receipt_path().read_bytes()
    # The source changes after the green results were recorded; it is not even valid Python.
    project.write("src/sample.py", "def intentionally_invalid_source(:\n")
    project.git("add", "-A")
    again = project.record()
    assert_corrected(again.returncode != 0 and "exited" in again.stderr and project.receipt_path().read_bytes() == earlier,
                     "The recorder rebinds old green results to changed, invalid source "
                     f"(exit {again.returncode}; receipt {'unchanged' if project.receipt_path().read_bytes() == earlier else 'rewritten'})")
    project.commit("fix alpha, with the receipt recorded before the source changed")
    check = project.check()
    assert_corrected(check.returncode == 1 and f"{CLOSURE_ENTRY}: its closure is new or changed" in check.stdout,
                     f"The closure check accepts old green results for changed, invalid source (exit {check.returncode})")
