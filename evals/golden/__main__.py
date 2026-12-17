"""Run the golden briefs through the legacy arm and score them.

    uv run python -m evals.golden                       # the full suite, printed
    uv run python -m evals.golden --check               # exit 1 unless it passes rd-1's acceptance and renders the newest results file
    uv run python -m evals.golden --write --seeds 2 --code-under-test "main at abc1234"   # record results/legacy-<date>.md
    uv run python -m evals.golden --cases A1,B3 --variants oracle --seeds 2     # a partial run, printed only

--check runs the full suite once per seed and checks every seed's run against rd-1's acceptance and the newest results
file's outcomes; it also re-renders that file from the first run and the facts its block records, and fails unless the
file's text is exactly that. Exit status: 0 passed, 1 a meeting crashed or --check failed, 2 usage error. Offline: no
provider is called.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

# `uv run` does not install this project (pyproject.toml: [tool.uv] package = false), so `python -m evals.golden` finds
# evals through the working directory but not round_robin, which lives in backend/src. Put both on the path, as
# backend/tests/tier0/__main__.py does.
ROOT = Path(__file__).resolve().parents[2]
for _path in (ROOT / "backend" / "src", ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from evals.golden import baseline  # noqa: E402
from evals.golden.cases import cases, local_today  # noqa: E402
from evals.golden.legacy_arm import VARIANTS, decisions, run_suite  # noqa: E402
from evals.score import repeat_agreement, summarize, table  # noqa: E402


def _list(text: str) -> list[str]:
    return [item.strip() for item in text.split(",") if item.strip()]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals.golden", description=__doc__.split("\n\n")[0])
    parser.add_argument("--cases", type=_list, help="comma-separated case IDs (a partial run is never written)")
    parser.add_argument("--variants", type=_list, help=f"comma-separated variants among {', '.join(VARIANTS)}")
    parser.add_argument("--seeds", type=int, default=1, help="repeat the suite with seeds 0..N-1 and report repeat-decision agreement")
    parser.add_argument("--check", action="store_true", help="fail unless every seed's run passes rd-1's acceptance and reproduces the newest results file")
    parser.add_argument("--write", action="store_true", help="write results/legacy-<date>.md (full suite only)")
    parser.add_argument("--code-under-test", help="what was measured, for --write (for example 'main at abc1234')")
    args = parser.parse_args(argv)
    today = local_today()
    selected = cases(today)
    known = {case.id for case in selected}
    if args.cases and set(args.cases) - known:
        parser.error(f"unknown cases: {', '.join(sorted(set(args.cases) - known))}")
    if args.variants and set(args.variants) - set(VARIANTS):
        parser.error(f"unknown variants: {', '.join(sorted(set(args.variants) - set(VARIANTS)))}")
    if args.seeds < 1:
        parser.error("--seeds must be at least 1")
    full = not args.cases and not args.variants
    if (args.write or args.check) and not full:
        parser.error("--write and --check need the full suite: drop --cases and --variants")
    if args.write and not args.code_under_test:
        parser.error("--write needs --code-under-test")
    if args.cases:
        selected = [case for case in selected if case.id in set(args.cases)]
    by_id = {case.id: case for case in selected}
    runs = [run_suite(selected, variants=args.variants, seed=seed) for seed in range(args.seeds)]
    first = runs[0]
    meetings = [meeting for run in runs for meeting in run.meetings]
    print(f"{len(first.meetings)} meetings per seed, {args.seeds} seed(s), {len(first.rows)} judged reports per seed, "
          f"{sum(run.seconds for run in runs):.1f} s ({sum(run.cpu_seconds for run in runs):.1f} s of CPU); "
          f"the first seed's run took {first.seconds:.1f} s ({first.cpu_seconds:.1f} s of CPU)")
    groups = [summarize([row for row in first.rows if row["variant"] == variant and row["phase"] == phase], by_id, label)
              for variant, phase, label in baseline.GROUPS]
    print(table([group for group in groups if group["n"]]))
    agreement = repeat_agreement(decisions(meetings)) if args.seeds > 1 else None
    for arm, value in sorted((agreement or {}).items()):
        print(f"repeat-decision agreement {arm}: {float(value.rate):.3f} over {value.cases} cases; flipped: {', '.join(value.flipped) or 'none'}")
    crashes = [meeting for meeting in meetings if meeting.crash is not None]
    for meeting in crashes:
        print(f"CRASH {meeting.case}/{meeting.variant} seed {meeting.seed}: {meeting.crash}", file=sys.stderr)
    status = 1 if crashes else 0
    if args.check:
        newest = baseline.newest_results()
        recorded = baseline.read_results(newest)["rows"] if newest else None
        problems = []
        for seed, run in enumerate(runs):
            prefix = f"seed {seed}: " if args.seeds > 1 else ""
            problems += [prefix + problem for problem in baseline.check(run.rows, by_id, recorded=recorded)]
        if newest is None:
            problems.append("no results file is recorded yet: run with --write")
        else:
            rendered = baseline.render_problem(first, by_id, newest)
            if rendered:
                problems.append(rendered)
        for problem in problems:
            print(f"CHECK FAILED: {problem}", file=sys.stderr)
        print("CHECK PASSED" if not problems else "CHECK FAILED")
        status = status or (1 if problems else 0)
    if args.write:
        measurement = baseline.measure(first, seeds=args.seeds)
        over = baseline.budget_problem(measurement)
        if over:
            # A busy machine is slower, so this only warns; evals/tests fails while such a file is the newest one.
            print(f"warning: {over}; record it again on an idle machine", file=sys.stderr)
        path = baseline.RESULTS / f"legacy-{today.isoformat()}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(baseline.render(first, by_id, valuation_date=today.isoformat(), code_under_test=args.code_under_test,
                                        measurement=measurement, agreement=baseline.agreement_record(agreement)), encoding="utf-8")
        print(f"wrote {path}")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
