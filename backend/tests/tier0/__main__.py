"""python -m backend.tests.tier0 [--check] [--samples N] [--scenarios A1_natural_clean,...] [--sabotage NAME] [--output FILE]
python -m backend.tests.tier0 --record --code-under-test TEXT

Runs the outcome scenarios (``scenarios.SCENARIOS``) and the chaos suite
(``chaos.CHAOS``); ``--scenarios`` may name either kind, and by default both run.
``--record`` re-records every profile and the wire prompts into baseline.json
(README.md, 'Recalibration' and 'The gate').

Exit status: 0 the run passed (with --check: every gated metric is inside its
recorded band, the wire prompts and the calibration match their frozen digests,
and every chaos scenario passed; with --record: the baseline was written); 1 the
gate failed (a metric left its band, a meeting crashed or never settled, the
prompts or the calibration changed, a chaos scenario failed, or the run's
isolation checks failed), or --record refused (its preconditions, checked before
any meeting runs, or a crashed meeting or failed chaos scenario); 2 usage error; 3 the environment was refused (provider credentials
present, no recorded baseline for this sample size, or ROUND_ROBIN_REAL_MODEL_V0 set
for --check or --record); 4 the harness could not
run its meetings (for example, a worker could not verify the offline network
boundary).

With ROUND_ROBIN_REAL_MODEL_V0=1 every meeting is frozen with the real-model flag
(IMPROVEMENT_PLAN 4.1), so a run without --check measures the flagged product. The
baseline is recorded with the flag off, so --check and --record refuse the flag.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import sys
import time

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT / "backend/src") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend/src"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from .chaos import CHAOS  # noqa: E402
from .gate import (BASELINE, PROFILES, calibration_digest, calibration_problem, compare, frozen, load_baseline, prompt_changes, prompt_problem,  # noqa: E402
                   recalibration_draft, record_problem, record_run_problem, store_record)
from .metrics import GATED, gated, summarize  # noqa: E402
from .runner import SABOTAGES, credentials_present, default_workers, measure_wire_prompts, run, shard  # noqa: E402
from .scenarios import ACCEPTANCE_REFERENCES, SCENARIOS  # noqa: E402

ALL_NAMES = list(SCENARIOS) + list(CHAOS)


def _arguments(argv):
    parser = argparse.ArgumentParser(prog="python -m backend.tests.tier0", description="Tier 0 meeting benchmark: realistic fake models through the production pipeline.")
    parser.add_argument("--check", action="store_true", help="compare the measured metrics with backend/tests/tier0/baseline.json and fail outside the recorded bands")
    parser.add_argument("--samples", type=int, default=100, help="meetings per outcome scenario (recorded profiles: %s)" % ", ".join(map(str, PROFILES)))
    parser.add_argument("--scenarios", help="comma-separated outcome or chaos scenario names (default: all %d outcome scenarios and %d chaos scenarios)" % (len(SCENARIOS), len(CHAOS)))
    parser.add_argument("--shard", help="K/N: run every Nth selected scenario starting with the Kth (CI splits the PR run this way)")
    parser.add_argument("--sabotage", choices=sorted(SABOTAGES), help="apply one sabotage in every worker (a sensitivity check: the gate must fail)")
    parser.add_argument("--workers", type=int, default=default_workers(), help="parallel worker processes (default: up to 8, one per CPU)")
    parser.add_argument("--output", type=Path, help="write the full results as JSON")
    parser.add_argument("--record", action="store_true", help="measure %d meetings per scenario and write every profile and the wire prompts into baseline.json" % max(PROFILES))
    parser.add_argument("--code-under-test", help="with --record: the code and the change the profiles are measured on (stored as baseline.json code_under_test)")
    parser.add_argument("--worker-pid-file", help=argparse.SUPPRESS)
    # Tests point --check and --record at a scratch copy of baseline.json; CI never passes it (test_tier0 pins CI's commands).
    parser.add_argument("--baseline", type=Path, default=BASELINE, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.samples < 1 or args.workers < 1:
        parser.error("--samples and --workers must be positive")
    if args.record and (args.sabotage or args.check or args.scenarios or args.shard):
        parser.error("--record measures every scenario without sabotage: it cannot be combined with --sabotage, --check, --scenarios or --shard")
    if args.record != bool((args.code_under_test or "").strip()):
        parser.error("--record needs --code-under-test TEXT (the code and the change these profiles are measured on), and only --record takes it")
    names = list(ALL_NAMES) if not args.scenarios else [name.strip() for name in args.scenarios.split(",") if name.strip()]
    unknown = [name for name in names if name not in SCENARIOS and name not in CHAOS]
    if unknown or not names:
        parser.error(f"unknown scenarios: {', '.join(unknown) or '(none given)'}; choose from {', '.join(ALL_NAMES)}")
    if args.shard:
        try:
            names = shard(names, args.shard)
        except ValueError as error:
            parser.error(str(error))
    return args, [name for name in names if name in SCENARIOS], [name for name in names if name in CHAOS]


def _isolation(result, *, sabotage, workers) -> dict:
    rows = [row for rows in result["rows"].values() for row in rows]
    chaos = list(result["chaos"].values())
    units = rows + chaos
    pids = sorted({unit["worker_pid"] for unit in units})
    databases = [row["db"] for row in rows if "db" in row]
    problems = []
    if any(unit.get("boundary") is not True for unit in units):
        problems.append("a meeting ran outside the verified offline network boundary")
    if os.getpid() in pids:
        problems.append("a meeting ran in the parent process instead of a worker")
    if any(item.get("synchronous") != 0 or str(item.get("journal_mode")).lower() != "memory" for item in databases) or len(databases) != sum(row["status"] != "harness_crash" for row in rows):
        problems.append("a meeting database did not run with synchronous=OFF and an in-memory journal")
    for outcome in chaos:
        database = (outcome.get("dispatcher") or {}).get("database")
        if database and (database.get("synchronous") != 0 or str(database.get("journal_mode")).lower() != "memory"):
            problems.append("a chaos database did not run with synchronous=OFF and an in-memory journal")
    if any(unit.get("sabotage") != sabotage for unit in units):
        problems.append("the requested sabotage was not applied in every worker")
    if len(result["wires"]) != 1:
        problems.append(f"the workers measured {len(result['wires'])} different sets of wire prompts")
    unpinned = sorted({key for row in rows for key in row.get("unpinned_instructions", [])})
    if unpinned:
        problems.append(f"meetings sent instruction text that the wire-prompt probe does not cover: {', '.join(unpinned[:8])}")
    return {"worker_processes": len(pids), "requested_workers": workers, "parent_pid": os.getpid(), "offline_boundary_verified": not any(unit.get("boundary") is not True for unit in units),
            "sqlite": {"synchronous": sorted({item.get("synchronous") for item in databases}), "journal_mode": sorted({str(item.get("journal_mode")) for item in databases})},
            "problems": problems}


def _print_scenario(name, metrics):
    keys = ("with_recommendation_pct", "full_completed_pct", "failed_pct", "intake_unavailable_pct", "correct_pick_pct", "wrong_pick_pct", "missed_pct",
            "proposal_correct_pct", "correction_pct", "mean_calls", "mean_repairs", "mean_identical_body_retries", "over_footprint_first_attempt_pct", "median_first_footprint")
    print(f"== {name} (n={metrics['n']}): " + ", ".join(f"{key}={metrics.get(key)}" for key in keys))
    print(f"   status {metrics['status']}; stops {metrics['stop_reasons']}; step failures {metrics['step_failures']}")
    if metrics.get("wrong_pick_causes"):
        print(f"   wrong picks by cause {metrics['wrong_pick_causes']}")
    if metrics.get("crashes"):
        print(f"   CRASHES {metrics['crashes']}")


def _print_chaos(name, outcome):
    meetings = outcome.get("meetings") or {}
    shared = {label: (item.get("shared") or {}) for label, item in meetings.items()}
    summary = "; ".join(f"{label.upper()} {item.get('status')} ({item.get('stop_reason')})" for label, item in sorted(shared.items()))
    stats = outcome.get("dispatcher") or {}
    print(f"== {name}: {'passed' if outcome['passed'] else 'FAILED'}: {summary or 'no meetings ran'}; {stats.get('ticks')} dispatcher ticks, published {stats.get('published')}")


def _real_model_v0() -> bool:
    """Whether the meetings will be frozen with ROUND_ROBIN_REAL_MODEL_V0, by the product's own Settings rule."""
    from round_robin.configuration import Settings
    return Settings().real_model_v0


def main(argv=None) -> int:
    # Gate lines go to stdout and stderr; keep them in order when both are redirected to one log.
    sys.stdout.reconfigure(line_buffering=True)
    args, names, chaos_names = _arguments(argv)
    missing = credentials_present()
    if missing:
        print(f"Tier 0 refuses provider credentials ({len(missing)} set); remove them. Values are never printed.", file=sys.stderr)
        return 3
    flagged = _real_model_v0()
    if flagged and (args.check or args.record):
        print("Tier 0's baseline measures the product with ROUND_ROBIN_REAL_MODEL_V0 off: unset it for --check and --record, "
              "or leave them out to measure the flagged product.", file=sys.stderr)
        return 3
    baseline = load_baseline(args.baseline)
    samples = max(PROFILES) if args.record else args.samples
    if args.check and names and str(samples) not in baseline["profiles"]:
        print(f"No recorded Tier 0 baseline for {samples} samples; recorded profiles: {', '.join(sorted(baseline['profiles'], key=int))}.", file=sys.stderr)
        return 3

    def stop(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, stop)
    probe = None
    if args.record:
        # Before any meeting runs: the entries, the calibration and the prompts the adapters send now (measured by one
        # worker inside the offline boundary) must be what the calibration record or its last recalibration froze.
        try:
            probe = measure_wire_prompts()
        except Exception as error:  # noqa: BLE001 - a probe that cannot run is a harness failure, reported plainly
            print(f"TIER 0 HARNESS ERROR: the wire-prompt probe could not run ({type(error).__name__}: {str(error)[:300]}).", file=sys.stderr)
            return 4
        problem = record_problem(baseline, probe)
        if problem:
            print("Refusing to record: " + problem, file=sys.stderr)
            print(f"   now: wire-prompt sha256 {probe['sha256']}, calibration sha256 {calibration_digest()}; no meeting was run.", file=sys.stderr)
            return 1
    started = time.monotonic()
    try:
        result = run(names, samples, workers=args.workers, sabotage=args.sabotage, pid_file=args.worker_pid_file, chaos=chaos_names)
    except Exception as error:  # noqa: BLE001 - a worker that cannot start is a harness failure, reported plainly
        print(f"TIER 0 HARNESS ERROR: the meetings could not run ({type(error).__name__}: {str(error)[:300]}).", file=sys.stderr)
        return 4
    elapsed = round(time.monotonic() - started, 1)
    isolation = _isolation(result, sabotage=args.sabotage, workers=args.workers)
    rows = result["rows"]
    summary = {name: summarize(rows[name]) for name in names}
    wire = result["wires"][0] if result["wires"] else {}
    failed_chaos = {name: result["chaos"][name]["problems"] for name in chaos_names if not result["chaos"][name]["passed"]}
    for name in names:
        _print_scenario(name, summary[name])
    for name in chaos_names:
        _print_chaos(name, result["chaos"][name])
    output = {"tier": 0, "recorded_at_utc": datetime.now(timezone.utc).isoformat(), "samples": samples, "workers": args.workers, "elapsed_seconds": elapsed,
              "sabotage": args.sabotage, "sabotage_description": SABOTAGES.get(args.sabotage), "isolation": isolation,
              "persona_calibration_sha256": calibration_digest(), "wire_prompts": wire, "scenarios": summary, "chaos": result["chaos"], "live_provider_calls": 0,
              "real_model_v0": flagged}
    status = 0
    if isolation["problems"]:
        print("TIER 0 ISOLATION FAILED: " + "; ".join(isolation["problems"]), file=sys.stderr)
        status = 1
    references = {}
    for name, metrics in ACCEPTANCE_REFERENCES.items():
        if name in summary:
            reference = SCENARIOS[name].reference
            references[name] = {metric: {"measured": summary[name][metric], "audit": reference[metric], "within_3_points": abs(summary[name][metric] - reference[metric]) <= 3}
                                for metric in metrics}
            references[name]["audit_n"] = reference["n"]
    output["audit_references"] = references
    if args.record:
        problem = ("the meeting workers measured other wire prompts than the probe made before the meetings"
                   if wire.get("sha256") != probe["sha256"] else record_run_problem(summary, list(failed_chaos)))
        if problem:
            print("Refusing to record: " + problem, file=sys.stderr)
            status = 1
        elif status == 0:
            profiles = {size: {name: gated(summarize(rows[name][:size])) for name in names} for size in PROFILES}
            store_record(baseline, profiles, wire, recorded_on=datetime.now(timezone.utc).date().isoformat(), code_under_test=args.code_under_test.strip())
            args.baseline.write_text(json.dumps(baseline, indent=1) + "\n", encoding="utf-8")
            print(f"Recorded profiles {', '.join(map(str, PROFILES))} for {len(names)} scenarios and the wire prompts {wire['sha256'][:12]} into {args.baseline}.")
        output["passed"] = status == 0
    elif args.check:
        problem = calibration_problem(baseline)
        prompts = prompt_problem(baseline, wire)
        deviations = compare(summary, baseline, samples) if names else []
        output["gate"] = {"profile": samples if names else None, "deviations": deviations, "calibration_problem": problem, "prompt_problem": prompts,
                          "prompt_changes": prompt_changes(baseline, wire) if prompts else [], "chaos_failures": failed_chaos}
        if (problem or prompts) and names:
            # What a reviewed recalibration entry for this change would record; its reason is left for the author.
            output["gate"]["recalibration_draft"] = recalibration_draft(baseline, summary, samples, persona_digest=output["persona_calibration_sha256"], wire=wire,
                                                                        date=datetime.now(timezone.utc).date().isoformat())
        for item in deviations:
            print(f"GATE {item['verdict'].upper()}: {item['scenario']} {item['metric']} measured {item['measured']} vs recorded {item['recorded']} (band ±{item['tolerance']})")
        for name in names:
            recorded = baseline["profiles"][str(samples)].get(name, {}).get("crash_pct")
            if summary[name]["crash_pct"] and summary[name]["crash_pct"] != recorded:
                print(f"GATE CRASHED: {name}: {summary[name]['crashed_or_unsettled']} of {summary[name]['n']} meetings crashed or never settled "
                      f"(recorded crash_pct {recorded}); {summary[name].get('crashes', {})}", file=sys.stderr)
        if problem:
            print("GATE CALIBRATION: " + problem, file=sys.stderr)
        if prompts:
            print("GATE PROMPTS: " + prompts, file=sys.stderr)
            for line in output["gate"]["prompt_changes"]:
                print("   " + line, file=sys.stderr)
        if (problem or prompts) and names:
            print("   A reviewed recalibration entry for this change is drafted in " + (f"{args.output} (gate.recalibration_draft)" if args.output else "the --output file")
                  + "; it needs a reason (README.md, 'Recalibration').", file=sys.stderr)
        for name, problems in failed_chaos.items():
            print(f"CHAOS FAILED: {name}: " + "; ".join(problems), file=sys.stderr)
        if deviations or problem or prompts or failed_chaos or isolation["problems"]:
            status = 1
            regressed = sum(item["verdict"] == "regressed" for item in deviations)
            print(f"TIER 0 GATE FAILED: {len(deviations)} deviation(s), {regressed} regression(s)"
                  + (", the wire prompts changed" if prompts else "") + (", the calibration changed" if problem else "")
                  + (f", {len(failed_chaos)} chaos scenario(s) failed" if failed_chaos else "")
                  + (", the isolation checks failed" if isolation["problems"] else "")
                  + ". An intended outcome change re-records baseline.json (python -m backend.tests.tier0 --record --code-under-test TEXT) and its reviewer checks the direction; "
                  "an intended prompt or calibration change needs a reviewed recalibration (README.md).", file=sys.stderr)
        else:
            outcomes = f"{len(names)} outcome scenarios x {samples} meetings inside the recorded bands ({len(GATED)} gated metrics each), " if names else ""
            print(f"TIER 0 GATE PASSED: {outcomes}wire prompts {frozen(baseline)['wire'][:12]} unchanged, {len(chaos_names)} chaos scenario(s) passed.")
        output["passed"] = status == 0
    print(f"Tier 0: {len(names)} scenarios x {samples} meetings and {len(chaos_names)} chaos scenario(s) in {elapsed}s on {isolation['worker_processes']} worker processes"
          + (f" with sabotage {args.sabotage}" if args.sabotage else "") + (" with ROUND_ROBIN_REAL_MODEL_V0" if flagged else "") + ".")
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(output, indent=1, default=str) + "\n", encoding="utf-8")
    return status


if __name__ == "__main__":
    sys.exit(main())
