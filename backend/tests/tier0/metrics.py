"""Meeting-level metrics for one scenario (the lens harness's summary plus decision quality)."""
from __future__ import annotations

from collections import Counter
import statistics

#: The metrics --check compares with baseline.json, and the direction that is better.
GATED = {
    "full_completed_pct": "higher",
    "with_recommendation_pct": "higher",
    "failed_pct": "lower",
    "intake_unavailable_pct": "lower",
    "crash_pct": "lower",
    "correct_pick_pct": "higher",
    "wrong_pick_pct": "lower",
    "missed_pct": "lower",
    "proposal_correct_pct": "higher",
    "correction_pct": "neutral",
    "over_footprint_first_attempt_pct": "neutral",
    "full_coverage_first_attempt_pct": "neutral",
    "mean_calls": "lower",
    "mean_repairs": "lower",
    "mean_identical_body_retries": "lower",
}
#: No tolerance: meetings are deterministic, so a crashed or unsettled meeting, or an identical-body retry, is never noise.
EXACT = frozenset({"crash_pct", "mean_identical_body_retries"})
#: Decision quality against the answer key: at most one meeting (or 1 point) of tolerance.
DECISION = frozenset({"correct_pick_pct", "wrong_pick_pct", "missed_pct", "proposal_correct_pct"})
LEGACY_FOOTPRINT = 8_000


def _pct(count, total):
    return round(100.0 * count / total, 2) if total else None


def summarize(rows: list[dict]) -> dict:
    n = len(rows)
    status = Counter(row["status"] for row in rows)
    choice = Counter(row["choice"] for row in rows)
    proposals = sum(len(row.get("proposal_picks", [])) for row in rows)
    first = [value for row in rows for value in row.get("first_footprints", [])]
    first_proposals = sum(row.get("first_proposals", 0) for row in rows)
    kept = [(stage, cells, required) for row in rows for stage, cells, required in row.get("kept_cells", []) if required]
    dropped = Counter()
    for row in rows:
        for fit in row.get("fit", []):
            for key, value in fit.items():
                if value and not key.endswith("_before"):
                    dropped[key] += 1
    active = sorted(row.get("active_seconds", 0.0) for row in rows)
    # A harness crash is an exception that escaped product code or the harness; an unsettled meeting never reached a final state.
    crashed = status["harness_crash"] + sum(1 for row in rows if row["status"] != "harness_crash" and not row.get("settled", True))
    metrics = {
        "n": n,
        "full_completed_pct": _pct(status["completed"], n),
        "with_recommendation_pct": _pct(sum(row.get("recommendation") is not None for row in rows), n),
        "failed_pct": _pct(status["failed"], n),
        "intake_unavailable_pct": _pct(sum(row.get("stop_reason") == "intake_unavailable" for row in rows), n),
        "crash_pct": _pct(crashed, n),
        "correct_pick_pct": _pct(choice["correct"], n),
        "wrong_pick_pct": _pct(choice["wrong"], n),
        "missed_pct": _pct(choice["missed"], n),
        # The share of first-round proposals whose own pick is correct: one adviser's answer, not a strong single-provider baseline (Tier 2).
        "proposal_correct_pct": _pct(sum(row.get("single_correct", 0) for row in rows), proposals),
        "correction_pct": _pct(sum(row.get("stage_iteration", 0) >= 1 for row in rows), n),
        "over_footprint_first_attempt_pct": _pct(sum(value > LEGACY_FOOTPRINT for value in first), len(first)),
        "full_coverage_first_attempt_pct": _pct(sum(row.get("full_coverage_first", 0) for row in rows), first_proposals),
        "mean_calls": round(statistics.mean(row.get("calls", 0) for row in rows), 3) if rows else None,
        "mean_repairs": round(statistics.mean(row.get("repair_calls", 0) for row in rows), 3) if rows else None,
        "mean_identical_body_retries": round(statistics.mean(row.get("identical_body_retries", 0) for row in rows), 3) if rows else None,
        # Reported, not gated.
        "identical_body_retries": sum(row.get("identical_body_retries", 0) for row in rows),
        "identical_body_retries_after": dict(sum((Counter(row.get("identical_body_after", {})) for row in rows), Counter())),
        "crashed_or_unsettled": crashed,
        "unpinned_instructions": sorted({key for row in rows for key in row.get("unpinned_instructions", [])}),
        "median_first_footprint": int(statistics.median(first)) if first else None,
        "coverage_retained_pct": round(100.0 * statistics.mean(cells / required for _, cells, required in kept), 1) if kept else None,
        "status": dict(status.most_common()),
        "choices": dict(choice.most_common()),
        "stop_reasons": dict(Counter(row.get("stop_reason") for row in rows).most_common(8)),
        "step_failures": dict(Counter(code for row in rows for code, count in row.get("failures", {}).items() for _ in range(count)).most_common(10)),
        "retry_reasons": dict(Counter(code for row in rows for code, count in row.get("retries", {}).items() for _ in range(count)).most_common(10)),
        "http_outcomes": dict(Counter(event for row in rows for event, count in row.get("events", {}).items() for _ in range(count)).most_common()),
        "readiness": dict(Counter(str(row.get("readiness")) for row in rows).most_common()),
        "content_dropped_to_fit": dict(dropped),
        "active_seconds_p50": active[n // 2] if rows else None,
        "active_seconds_p95": active[min(n - 1, int(n * 0.95))] if rows else None,
        "unresolved_issues_at_end": dict(sorted(Counter(min(row.get("unresolved", 0), 3) for row in rows).items())),
        # Why each wrong pick was published (harness.WRONG_PICK_CAUSES), and saved audits that are negative but name no defect.
        "wrong_pick_causes": dict(Counter(row["wrong_pick_cause"] for row in rows if row.get("wrong_pick_cause")).most_common()),
        "negative_audits_without_defect": sum(1 for row in rows for _round, status, passed, defects in row.get("audits", [])
                                              if status == "succeeded" and passed is not True and not defects),
        "mean_settled_cost_usd": round(statistics.mean(float(row.get("cost_usd", "0")) for row in rows), 4) if rows else None,
        "directives_seen": sorted({name for row in rows for name in row.get("directives", [])}),
    }
    crashes = [row.get("crash") for row in rows if row.get("crash")]
    if crashes:
        metrics["crashes"] = dict(Counter(crashes).most_common(5))
    return metrics


def gated(metrics: dict) -> dict:
    return {name: metrics.get(name) for name in GATED}
