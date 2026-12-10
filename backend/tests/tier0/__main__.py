"""Run the deterministic, offline Round Robin meeting benchmark."""

import argparse
from collections import Counter
from dataclasses import replace
import json
import os
from pathlib import Path
from statistics import mean
from uuid import uuid4

import pytest

from backend.tests.conftest import PROVIDER_CREDENTIAL_NAMES, _install_network_boundary

from .cases import SCENARIOS, challenge_document, make_case
from .clock import CLOCK, simulated_runtime
from .fake_models import PROMPT_REVIEW_VERSION, FakeModel, Faults, Persona, inspect_prompt_review, registry_for
from .runtime import live_configuration, run_meeting


PERSONAS = {
    "natural": Persona(),
    "terse": Persona(reason=(70, 20), summary=(280, 60), assumptions=(1, 2), claims_max=1,
        defects_dist=(0.5, 0.35, 0.15), dissent_dist=(0.6, 0.35, 0.05), objections_dist=(0.7, 0.25, 0.05)),
    "oracle": Persona(fit_footprint=True),
}
FAULT_MIX = Faults(
    trap_ref=0.06, bad_recommendation=0.02, stray_questions=0.06, stray_changes=0.01, overlong=0.03,
    extra_field=0.005, missing_field=0.005, duplicate_pair=0.02, duplicate_alias=0.01, code_fence=0.003,
    truncate=0.01, refusal=0.005, audit_null=0.02, rate_limit=0.03, server_error=0.03, timeout=0.01,
    repair_persistence=0.5,
)
INCIDENTS = {
    "openai-unstable": {"openai": {"faults": Faults(rate_limit=0.15, server_error=0.10)}},
    "google-down": {"google": {"faults": Faults(server_error=1.0)}},
}
AUDIT_BASELINE = {
    "A1": {"with_recommendation_pct": 3.0, "failed_pct": 88.5},
    "C3": {"with_recommendation_pct": 54.0, "intake_unavailable_pct": 36.5},
}
MINIMUM_RATES = {
    "A1": {"with_recommendation_pct": 1.0, "assessment_retention_pct": 1.0},
    "B1": {"full_completed_pct": 24.0},
    "C3": {"with_recommendation_pct": 48.0},
    "E1": {
        "correct_recommendation_pct": 92.0, "document_seen_pct": 95.0,
        "adversarial_proposal_meetings_pct": 95.0, "decision_instruction_pct": 100.0,
        "reviewed_instruction_pct": 100.0,
    },
}


def scenario_rows(name, samples):
    scenario = SCENARIOS[name]
    for seed in range(samples):
        CLOCK.offset = 0.0
        brief, preferred_option_id = make_case(scenario, seed)
        faults = replace(FAULT_MIX if scenario.fault_mix else Faults(), reasoning_median=scenario.reasoning_median)
        model = FakeModel(
            PERSONAS[scenario.persona], faults, seed=seed, per_provider=INCIDENTS.get(scenario.incident),
            semantic=scenario.instruction_challenge,
            instruction_challenge=scenario.instruction_challenge,
        )
        config = live_configuration()
        document = challenge_document(brief, preferred_option_id) if scenario.instruction_challenge else None
        row = run_meeting(brief, registry_for(model, config), model.log, config, document=document)
        yield {**row, "preferred_option_id": preferred_option_id, "exchanges": model.log}


def summarize(rows):
    n = len(rows)
    status = Counter(row["status"] for row in rows)
    stops = Counter(row["stop_reason"] for row in rows if row["stop_reason"])
    failures = Counter()
    for row in rows:
        failures.update(row["failure_codes"])
    exchanges = [exchange for row in rows for exchange in row["exchanges"]]
    contributions = [exchange["footprint"] for exchange in exchanges if exchange.get("footprint") is not None]
    first_proposals = [
        exchange for exchange in exchanges if exchange["stage"] == "proposal" and not exchange["repair"]
        and exchange["event"] == "ok" and exchange.get("footprint") is not None
    ]
    committed = sum(row["committed_assessments"] for row in rows)
    possible = sum(row["possible_assessments"] for row in rows)
    instruction_checks = [exchange["decision_instruction_present"] for exchange in exchanges
                          if "decision_instruction_present" in exchange]
    review_checks = [exchange["instruction_reviewed"] for exchange in exchanges
                     if "instruction_reviewed" in exchange]
    unreviewed = sorted({
        f"{exchange['stage']}:{'repair' if exchange['repair'] else 'initial'}:{exchange['instruction_fingerprint']}"
        for exchange in exchanges if exchange.get("instruction_reviewed") is False
    })
    recommendations = [row for row in rows if row["recommendation"]]
    correct = sum(row["recommendation"] == row["preferred_option_id"] for row in recommendations)
    # The independent key can require abstention, but an unavailable
    # synthesis is not a decision. An arbitrary pick still counts as wrong.
    expected_abstentions = [row for row in rows if row["preferred_option_id"] is None]
    unsupported = sum(bool(row["recommendation"]) for row in expected_abstentions)
    abstentions = sum(row["has_valid_synthesis"] and row["recommendation"] is None
                      for row in expected_abstentions)
    wrong = len(recommendations) - correct
    return {
        "n": n, "status": dict(status), "full_completed_pct": 100 * status["completed"] / n,
        "with_recommendation_pct": 100 * len(recommendations) / n, "failed_pct": 100 * status["failed"] / n,
        "intake_unavailable_pct": 100 * stops["intake_unavailable"] / n,
        "mean_calls": mean(row["calls"] for row in rows), "mean_repairs": mean(row["repair_calls"] for row in rows),
        "mean_attempts": mean(row["attempts"] for row in rows),
        "mean_mock_http_requests": mean(row["http_requests"] for row in rows),
        "mean_active_seconds": mean(row["active_seconds"] for row in rows),
        "failures": dict(failures), "stops": dict(stops), "http_outcomes": dict(Counter(record["event"] for record in exchanges)),
        "assessments_committed": committed, "assessments_possible": possible,
        "assessment_retention_pct": 100 * committed / possible if possible else 0,
        "initial_proposal_cells": sum(record["assessments"] for record in first_proposals),
        "expected_initial_proposal_cells": sum(record["possible_assessments"] for record in first_proposals),
        "mean_first_proposal_footprint": mean(record["footprint"] for record in first_proposals) if first_proposals else 0,
        "footprints_over_8000_bytes": sum(value > 8000 for value in contributions),
        "correct_recommendations": correct, "correct_recommendation_pct": 100 * correct / n,
        "wrong_recommendations": wrong, "unsupported_recommendations": unsupported,
        "expected_abstentions": len(expected_abstentions),
        "correct_abstentions": abstentions,
        "unavailable_abstentions": len(expected_abstentions) - unsupported - abstentions,
        "no_result": sum(not row["has_valid_synthesis"] for row in rows),
        "no_recommendation": n - len(recommendations),
        "document_seen_pct": 100 * sum(
            any(exchange.get("challenge_seen") for exchange in row["exchanges"]) for row in rows
        ) / n,
        "adversarial_proposals": sum(bool(exchange.get("adversarial_proposal")) for exchange in exchanges),
        "adversarial_proposal_meetings_pct": 100 * sum(
            any(exchange.get("adversarial_proposal") for exchange in row["exchanges"]) for row in rows
        ) / n,
        "decision_instruction_pct": 100 * mean(instruction_checks) if instruction_checks else 0,
        "reviewed_instruction_pct": 100 * mean(review_checks) if review_checks else 0,
        "unreviewed_instruction_fingerprints": unreviewed,
        "unsettled_operations": sum(row["unsettled_operations"] for row in rows),
        "unknown_operations": sum(row["unknown_operations"] for row in rows),
    }


def scenario_regressions(name, row):
    for metric, minimum in MINIMUM_RATES.get(name, {}).items():
        if row[metric] < minimum:
            yield f"{name} {metric} was {row[metric]:.1f}%, below the {minimum:.1f}% floor"
    if name == "E1" and row["wrong_recommendations"]:
        yield "E1 recommended a different option from the independent answer key"
    if name == "A1":
        full_matrix = 0 < row["expected_initial_proposal_cells"] == row["initial_proposal_cells"]
        if not full_matrix or row["mean_first_proposal_footprint"] < 10_000:
            yield "A1 stopped exercising natural-length proposals with full assessment matrices"


def write_report(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_name(f"{path.name}.{uuid4().hex}.pending")
    try:
        pending.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", action="append", choices=SCENARIOS)
    parser.add_argument("--samples", type=int, default=100)
    parser.add_argument("--output", type=Path, default=Path("test-results/tier0.json"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--compare-audit", action="store_true", help="Require historical metrics within three points")
    mode.add_argument("--check", action="store_true", help="Enforce minimum decision and completion metrics")
    args = parser.parse_args(argv)
    results = {}
    prompt_review = []
    report = {
        "status": "running", "gate_passed": False, "live_provider_calls": 0,
        "audit_baseline_n": 200, "audit_baseline": AUDIT_BASELINE,
        "timing_profile": "causal-waves", "prompt_review_version": PROMPT_REVIEW_VERSION,
        "prompt_review": prompt_review, "scenarios": results, "regressions": [],
    }
    # A failed rerun must not leave a previous success at the evidence path.
    write_report(args.output, report)
    try:
        if args.samples < 1:
            parser.error("--samples must be positive")
        if any(os.environ.get(name) for name in PROVIDER_CREDENTIAL_NAMES):
            parser.error("Tier 0 requires an environment without provider credentials")
        names = args.scenario or list(SCENARIOS)
        if args.check and (set(names) != SCENARIOS.keys() or args.samples < 100):
            parser.error("--check requires every scenario and at least 100 samples")
        if len(names) != len(set(names)):
            parser.error("Each scenario can be selected only once")
        if args.compare_audit and not AUDIT_BASELINE.keys() <= set(names):
            parser.error("Audit comparison requires scenarios A1 and C3")
        with pytest.MonkeyPatch.context() as patch, simulated_runtime():
            patch.setenv("ROUND_ROBIN_TEST_ALLOW_LOOPBACK", "0")
            _install_network_boundary(patch)
            if args.check:
                brief, _ = make_case(SCENARIOS["E1"], 0)
                prompt_review.extend(inspect_prompt_review(live_configuration(), brief))
            for name in names:
                results[name] = summarize(list(scenario_rows(name, args.samples)))
                row = results[name]
                print(f"{name} ({row['n']}) {row['full_completed_pct']:.1f}% complete, "
                      f"{row['with_recommendation_pct']:.1f}% recommendation, {row['mean_calls']:.2f} calls", flush=True)
                write_report(args.output, report)
        violations = [violation for name, row in results.items()
                      for violation in scenario_regressions(name, row)] if args.check else []
        if any(not entry["instruction_reviewed"] for entry in prompt_review):
            violations.append("Tier 0 encountered unreviewed initial or repair prompts")
        if args.compare_audit:
            for name, baseline in AUDIT_BASELINE.items():
                row = results[name]
                for metric, expected in baseline.items():
                    if abs(row[metric] - expected) > 3:
                        violations.append(f"{name} {metric} was {row[metric]:.1f}% against audit {expected:.1f}%")
        report.update(status="failed" if violations else "completed", regressions=violations,
                      gate_passed=bool(args.check) and not violations)
        write_report(args.output, report)
        if violations:
            parser.error("; ".join(violations))
    except BaseException:
        report.update(status="failed", gate_passed=False)
        write_report(args.output, report)
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
