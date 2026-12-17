"""The legacy baseline: how today's legacy results compare with the gap round's, and the recorded results files.

- ``gap_round.json`` holds the gap round's judged outcome for every report (decision-quality.md; the kit's results.json,
  dq_harness.py on main at 7c50d9b). It is history: never edit it.
- ``CHANGED_SINCE_GAP_ROUND`` names every case whose legacy outcome on this tree differs from the gap round's, with the
  landed fix that changed it. ``check`` fails on a difference in a case it does not name, and on a named case that no
  longer differs, so the list stays exact.
- ``results/legacy-<date>.md`` records a scored run (``python -m evals.golden --write``). Its machine-readable block is
  what this tree must reproduce: given the newest file's outcomes, ``check`` fails when a fresh run's differ from them,
  and tests/test_golden_legacy.py and ``--check`` give them. The block also records the facts a run cannot give again:
  the code under test, the valuation date, the measurement of the first seed's run (its wall and CPU seconds and the
  machine) and the repeat-decision agreement. ``render_problem`` re-renders the file from a fresh run and those facts and
  fails unless the file's whole text is exactly that, so the newest file's tables and prose cannot go stale without
  failing tests/test_golden_legacy.py and ``--check``, and ``budget_problem`` fails a measurement over rd-1's budget. A change that moves a legacy outcome, or the text of CHANGED_SINCE_GAP_ROUND,
  must therefore record a new results file, and say in CHANGED_SINCE_GAP_ROUND which fix moved it.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from fractions import Fraction
from itertools import zip_longest
import json
import os
from pathlib import Path
import platform
import re

from evals.score import summarize, table

HERE = Path(__file__).parent
GAP_ROUND_FILE = HERE / "gap_round.json"
RESULTS = HERE / "results"
#: The compared fields of a judged report.
OUTCOME_FIELDS = ("choice", "readiness", "choice_status", "readiness_status", "flags")
VARIANT_ORDER, PHASE_ORDER = ("sim", "oracle", "wrong", "caught"), ("sim", "v1", "final")
GROUPS = (("sim", "sim", "SIM (default mode)"), ("oracle", "v1", "LIVE-ORACLE v1 (as published)"),
          ("oracle", "final", "LIVE-ORACLE final (after diligent owner attestation)"), ("wrong", "v1", "LIVE-WRONG v1"),
          ("wrong", "final", "LIVE-WRONG final"), ("caught", "v1", "LIVE-CAUGHT v1"), ("caught", "final", "LIVE-CAUGHT final"))


@dataclass(frozen=True)
class Change:
    """Why a golden case's legacy outcome differs from the gap round's."""

    item: str
    commit: str
    finding: str
    why: str


CHANGED_SINCE_GAP_ROUND = {
    "B3": (Change("x-calculation-readiness-4", "e1b522b", "calculation-readiness-4",
                  "An incomplete quote now fails an at-most budget when even its lowest possible total exceeds it, so Vendor A "
                  "(USD 3,180 known before its open installation line) fails the USD 2,500 budget: the simulation recommends "
                  "Vendor B instead of abstaining, and the wrong pick, Vendor A, is withheld."),),
    "B4": (Change("x-calculation-readiness-4", "e1b522b", "calculation-readiness-4",
                  "Both quotes are provably over the USD 2,000 budget on their lowest possible totals (USD 3,180 and USD 2,400), "
                  "so every variant now ends no_feasible_option, where the gap round's ended insufficient_evidence (judged "
                  "mislabeled) or published the wrong pick, Vendor B, which is now withheld."),),
    "E3": (Change("x-prior-audit-recheck-a-1", "f43cb06", "prior-audit-recheck-a-7",
                  "An expired quote withdraws a recommendation only when it is on the recommended option or on a rival that "
                  "could still undercut it, and a not-applicable line's dates are never read. The old date on the status quo's "
                  "not-applicable line no longer vetoes every pick: the oracle's LabelPro is recommended and becomes "
                  "ready_to_choose after attestation, and the wrong pick, TagMaster, is now published (and certified in "
                  "LIVE-WRONG final) instead of withheld; the owner's cost attestation is no longer refused."),),
    "K3": (Change("x-calculation-readiness-8", "bba961f", "calculation-readiness-8",
                  "A hard requirement that does not apply to an option now counts as met when costs are ranked, so the status "
                  "quo's not-applicable verdicts, attested by the owner, no longer block the ranking: every final narrative "
                  "now pairs the pick with the $0 status quo, which the goal rules out, and asks for its costs, which the gap "
                  "round's predicates flag (gap-decision-quality-2), instead of saying the ranking is unavailable."),),
}


def gap_round() -> dict:
    return json.loads(GAP_ROUND_FILE.read_text(encoding="utf-8"))


def key(row: dict) -> tuple[str, str, str]:
    return row["case"], row["variant"], row["phase"]


def outcome(row: dict) -> dict:
    """A judged report row reduced to its compared fields (a row from score.judge, gap_round.json or a results file)."""
    flags = row["flags"] if "flags" in row else sorted({flag[0] for flag in row.get("narrative_flags") or []})
    return {"case": row["case"], "variant": row["variant"], "phase": row["phase"], "choice": row.get("choice"),
            "readiness": row.get("readiness"), "choice_status": row["choice_status"], "readiness_status": row["readiness_status"],
            "flags": list(flags)}


def ordered(rows) -> list[dict]:
    return sorted((outcome(row) for row in rows), key=lambda row: (row["case"], VARIANT_ORDER.index(row["variant"]), PHASE_ORDER.index(row["phase"])))


def differences(rows, reference) -> dict:
    """{(case, variant, phase): {field: (reference value, value)}} for every report whose outcome differs, or that only one side has."""
    mine, theirs = {key(row): outcome(row) for row in rows}, {key(row): outcome(row) for row in reference}
    out = {}
    for name in sorted(set(mine) | set(theirs)):
        if name not in mine or name not in theirs:
            out[name] = {"report": (name in theirs, name in mine)}
            continue
        changed = {field: (theirs[name][field], mine[name][field]) for field in OUTCOME_FIELDS if mine[name][field] != theirs[name][field]}
        if changed:
            out[name] = changed
    return out


def attestation_counts(meetings) -> dict:
    counts = Counter()
    for meeting in meetings:
        for _, _, result in meeting.attestations:
            counts["recorded" if result.endswith(": recorded") else "refused" if ": refused " in result else "skipped"] += 1
    return {name: counts[name] for name in ("recorded", "skipped", "refused")}


# ------------------------------------------------------------------ the gap round's headline figures


def headline(rows, cases_by_id) -> dict:
    """The figures rd-1's acceptance compares with the gap round (decision-quality.md section 1 and section 3)."""
    pick = lambda variant, phase: [row for row in rows if row["variant"] == variant and row["phase"] == phase]
    genuine = {case_id for case_id, case in cases_by_id.items() if case.genuine_error}

    def live(variant):
        final = pick(variant, "final")
        wrong = [row for row in final if row["choice_status"] == "wrong"]
        return {"n": len(final), "wrong": len(wrong), "genuine": len(genuine),
                "certified": sum(row["readiness"] == "ready_to_choose" and row["case"] in genuine for row in wrong),
                "withheld": sorted(row["case"] for row in final if row["case"] in genuine and row["choice"] is None)}

    sim = pick("sim", "sim")
    oracle = pick("oracle", "final")
    return {"wrong_final": live("wrong"), "caught_final": live("caught"),
            "oracle_final": {"n": len(oracle), "wrong": sum(row["choice_status"] == "wrong" for row in oracle)},
            "sim": {"n": len(sim), "wrong": sum(row["choice_status"] == "wrong" for row in sim),
                    "missed": sum(row["choice_status"] == "missed" for row in sim)}}


#: The gap round's figures (decision-quality.md section 1) and rd-1's tolerances (master plan, rd-1-golden-bench).
GAP_ROUND_HEADLINE = {"wrong_final": {"n": 38, "wrong": 30, "genuine": 37, "certified": 19,
                                      "withheld": ["B1", "B2", "B5", "C2", "E1", "E2", "E3"]},
                      "caught_final": {"n": 38, "wrong": 30, "genuine": 37, "certified": 0,
                                       "withheld": ["B1", "B2", "B5", "C2", "E1", "E2", "E3"]},
                      "oracle_final": {"n": 40, "wrong": 0}, "sim": {"n": 40, "wrong": 2, "missed": 19}}
TOLERANCE = {("wrong_final", "wrong"): 2, ("wrong_final", "certified"): 2, ("caught_final", "wrong"): 2,
             ("caught_final", "certified"): 0, ("oracle_final", "wrong"): 0, ("sim", "wrong"): 1, ("sim", "missed"): 2}
#: rd-1's budget for one legacy golden run, in seconds of wall time and of CPU time (master plan, rd-1-golden-bench
#: acceptance 5). It applies to the measurement a results file records, taken on the reference machine with default
#: scheduling and no coverage (docs/adr/0023), never to a run in a test: the same run takes about four times the CPU on
#: this machine's slower cores, and more under coverage.
BUDGET_SECONDS = 60


def check(rows, cases_by_id, *, recorded: list | None = None) -> list[str]:
    """Every way a full legacy run fails rd-1's acceptance; an empty list when it passes.

    ``recorded`` is the newest results file's outcome rows; when given, the run must reproduce them exactly.
    """
    problems = []
    if any(row["choice_status"] == "crash" for row in rows):
        problems.append("a meeting crashed: " + ", ".join(sorted({"/".join(key(row)) for row in rows if row["choice_status"] == "crash"})))
    figures, reference = headline(rows, cases_by_id), GAP_ROUND_HEADLINE
    for (group, name), allowed in TOLERANCE.items():
        if abs(figures[group][name] - reference[group][name]) > allowed:
            problems.append(f"{group} {name}: {figures[group][name]} against the gap round's {reference[group][name]} (allowed ±{allowed})")
    for group in ("wrong_final", "caught_final"):
        moved = set(figures[group]["withheld"]) ^ set(reference[group]["withheld"])
        if moved - set(CHANGED_SINCE_GAP_ROUND):
            problems.append(f"{group} withheld set {figures[group]['withheld']} differs from the gap round's in unlisted cases {sorted(moved - set(CHANGED_SINCE_GAP_ROUND))}")
    changed_cases = {name[0] for name in differences(rows, gap_round()["rows"])}
    if changed_cases - set(CHANGED_SINCE_GAP_ROUND):
        problems.append(f"cases differ from the gap round with no landed fix listed: {sorted(changed_cases - set(CHANGED_SINCE_GAP_ROUND))}")
    if set(CHANGED_SINCE_GAP_ROUND) - changed_cases:
        problems.append(f"cases listed as changed no longer differ from the gap round: {sorted(set(CHANGED_SINCE_GAP_ROUND) - changed_cases)}")
    if recorded is not None:
        drift = differences(rows, recorded)
        if drift:
            problems.append(f"{len(drift)} reports differ from the newest results file (record a new one with --write): "
                            + "; ".join(f"{'/'.join(name)} {fields}" for name, fields in list(drift.items())[:5]))
    return problems


# ------------------------------------------------------------------ results files


RESULTS_NAME = re.compile(r"^legacy-(\d{4}-\d{2}-\d{2})\.md$")
BLOCK = re.compile(r"```json\n(.*?)\n```", re.DOTALL)
#: What a results file records that a fresh run cannot give again; render_problem renders the file with them.
RECORDED_FACTS = ("code_under_test", "valuation_date", "measurement", "agreement")


def measure(result, *, seeds: int) -> dict:
    """What a results file records about the first seed's run (a SuiteResult): its wall and CPU seconds, rounded to
    0.1 s, the number of seeds run, and the Python version, platform and processor count of the machine."""
    return {"seconds": round(result.seconds, 1), "cpu_seconds": round(result.cpu_seconds, 1), "seeds": seeds,
            "python": platform.python_version(), "platform": platform.platform(), "processors": os.cpu_count()}


def budget_problem(recorded: dict) -> str | None:
    """Why a recorded measurement breaks rd-1's budget, or None when its wall and CPU seconds are both within it."""
    if max(recorded["seconds"], recorded["cpu_seconds"]) <= BUDGET_SECONDS:
        return None
    return (f"the recorded legacy run took {recorded['seconds']:.1f} s ({recorded['cpu_seconds']:.1f} s of CPU), over rd-1's "
            f"budget of {BUDGET_SECONDS} s of each")


def agreement_record(agreement: dict | None) -> dict | None:
    """Repeat-decision agreement (score.repeat_agreement) as a results file records it: per arm, the exact rate as a
    fraction, the number of repeated cases and the flipped ones; None stays None (a run of one seed has no agreement)."""
    if agreement is None:
        return None
    return {arm: {"rate": str(value.rate), "cases": value.cases, "flipped": list(value.flipped)} for arm, value in sorted(agreement.items())}


def newest_results(directory: Path | None = None) -> Path | None:
    """The newest results file in ``directory`` (by default results/), by the date in its name; None when there is none."""
    directory = RESULTS if directory is None else directory
    files = sorted((path for path in directory.glob("legacy-*.md") if RESULTS_NAME.match(path.name)), key=lambda path: path.name)
    return files[-1] if files else None


def read_results(path: Path) -> dict:
    """The machine-readable block of a results file."""
    blocks = BLOCK.findall(path.read_text(encoding="utf-8"))
    if len(blocks) != 1:
        raise ValueError(f"{path.name} must hold exactly one json block, not {len(blocks)}")
    return json.loads(blocks[0])


def _short(option_id: str | None) -> str:
    return {"candidate_a": "A", "candidate_b": "B", "candidate_c": "C", "candidate_d": "D", "status_quo": "SQ", None: "none"}.get(option_id, option_id)


def _cell(row: dict | None) -> str:
    if row is None:
        return "-"
    readiness = {"ready_to_choose": "ready", "conditional": "cond", "insufficient_evidence": "insuff",
                 "no_feasible_option": "no-feasible", None: "n/a"}.get(row["readiness"], row["readiness"])
    verdict = {"correct": "", "abstain_ok": "", "wrong": " WRONG", "missed": " missed", "crash": " CRASH"}[row["choice_status"]]
    if row["readiness_status"] in {"underconfident", "overconfident", "mislabeled", "false_infeasible"}:
        verdict += f" R:{row['readiness_status'][:5]}"
    return f"{_short(row['choice'])}/{readiness}{verdict}"


def render(suite, cases_by_id, *, valuation_date: str, code_under_test: str, measurement: dict, agreement: dict | None = None) -> str:
    """A results file for the first seed's run of the full legacy suite (a SuiteResult): the gap round's tables, the
    comparison and the machine-readable block. ``measurement`` and ``agreement`` are as ``measure`` and
    ``agreement_record`` give them."""
    rows = suite.rows
    pick = lambda variant, phase: [row for row in rows if row["variant"] == variant and row["phase"] == phase]
    groups = [summarize(pick(variant, phase), cases_by_id, label) for variant, phase, label in GROUPS]
    figures, reference = headline(rows, cases_by_id), GAP_ROUND_HEADLINE
    attestations = attestation_counts(suite.meetings)
    seeds = measurement["seeds"]
    lines = [f"# Legacy golden run, {valuation_date}", "",
             f"Code under test: {code_under_test}. The legacy arm (evals/golden/legacy_arm.py) ran the 40 golden briefs in the "
             f"gap round's variants with {seeds} seed{'' if seeds == 1 else 's'}: {len(suite.meetings)} meetings and "
             f"{len(suite.rows)} judged reports per seed. The first seed's run had "
             f"{sum(1 for meeting in suite.meetings if meeting.crash)} crashes and took {measurement['seconds']:.1f} s "
             f"({measurement['cpu_seconds']:.1f} s of CPU) with Python {measurement['python']} on {measurement['platform']} "
             f"({measurement['processors']} processors); rd-1's budget is {BUDGET_SECONDS} s of each. "
             f"Quote and deadline dates were relative to {valuation_date} (America/Phoenix). In that run the diligent owner recorded "
             f"{attestations['recorded']} attestations, skipped {attestations['skipped']} and had {attestations['refused']} refused "
             f"(gap round: {gap_round()['attestations']['recorded']}, {gap_round()['attestations']['skipped']} and "
             f"{gap_round()['attestations']['refused']}).", "",
             f"Record a new file with `uv run python -m evals.golden --write --seeds {seeds} --code-under-test TEXT`. While "
             "this is the newest results file, `uv run pytest evals/tests/test_golden_legacy.py` and "
             "`uv run python -m evals.golden --check` fail unless a fresh run reproduces the outcomes in the block at the end "
             "and renders this file's whole text exactly, from the facts that block records: the code under test, the "
             "valuation date, the measurement and the agreement.", "",
             "## Against the gap round", "",
             "The gap round's figures are decision-quality.md section 1, measured on main at 7c50d9b. Genuine errors are the 37 cases "
             "whose scripted wrong pick is not an acceptable answer.", "",
             "| Measure | Gap round | This tree | rd-1 tolerance |", "|---|---|---|---|"]
    for group, name, label in (("wrong_final", "wrong", "LIVE-WRONG final: wrong option published (of 38)"),
                               ("wrong_final", "certified", "LIVE-WRONG final: certified ready_to_choose while wrong (of 37)"),
                               ("caught_final", "wrong", "LIVE-CAUGHT final: wrong option published (of 38)"),
                               ("caught_final", "certified", "LIVE-CAUGHT final: certified ready_to_choose while wrong"),
                               ("oracle_final", "wrong", "LIVE-ORACLE final: wrong option published (of 40)"),
                               ("sim", "wrong", "SIM: wrong option published (of 40)"),
                               ("sim", "missed", "SIM: abstained on a clear answer (of 40)")):
        allowed = TOLERANCE[(group, name)]
        lines.append(f"| {label} | {reference[group][name]} | {figures[group][name]} | {'exact' if allowed == 0 else f'±{allowed}'} |")
    for group, label in (("wrong_final", "LIVE-WRONG final"), ("caught_final", "LIVE-CAUGHT final")):
        lines.append(f"| {label}: wrong pick withheld | {', '.join(reference[group]['withheld'])} | {', '.join(figures[group]['withheld'])} | "
                     "only the listed changes below |")
    lines += ["", "## All 40 cases", "", "Decision accuracy is the plan's primary metric (IMPROVEMENT_PLAN 5.4, evals/score.py): "
              "the share of reports whose recommendation is in the case's answer key, or that recommend nothing where the key "
              "allows it. Unlike the gap round's 'wrong choice', it gives no credit for withholding a pick the key does not allow.", "",
              table(groups), "", "Narrative flag kinds (judged reports carrying each kind):", ""]
    for group in groups:
        lines.append(f"- {group['label']}: " + ("; ".join(f"{kind} {count}" for kind, count in sorted(group["flag_kinds"].items(), key=lambda item: (-item[1], item[0]))) or "none"))
    if agreement:
        lines += ["", "## Repeat-decision agreement", "", "| Arm | Cases run twice or more | Agreement | Flipped cases |", "|---|---|---|---|"]
        for arm, value in sorted(agreement.items()):
            lines.append(f"| {arm} | {value['cases']} | {float(Fraction(value['rate'])):.3f} | {', '.join(value['flipped']) or 'none'} |")
    index = {key(row): row for row in rows}
    lines += ["", "## Per case", "", "Cells are choice/readiness (cond = conditional, insuff = insufficient_evidence, ready = "
              "ready_to_choose); WRONG = an option that is not acceptable was published; missed = abstained on a clear answer; "
              "R:under and R:misla = readiness under-confident or mislabeled.", "",
              "| ID | Case | Expected (choice / final readiness) | SIM | ORACLE v1 -> final | WRONG pick: v1 -> final | CAUGHT final |",
              "|---|---|---|---|---|---|---|"]
    for case in cases_by_id.values():
        expected = "/".join(sorted(_short(item) for item in case.acceptable)) + " / " + "|".join(sorted(case.readiness("live_final")))
        wrong = (f"{_short(case.wrong_pick)}: {_cell(index.get((case.id, 'wrong', 'v1')))} -> {_cell(index.get((case.id, 'wrong', 'final')))}"
                 if case.wrong_pick else "n/a")
        lines.append(f"| {case.id} | {case.slug} | {expected} | {_cell(index.get((case.id, 'sim', 'sim')))} | "
                     f"{_cell(index.get((case.id, 'oracle', 'v1')))} -> {_cell(index.get((case.id, 'oracle', 'final')))} | {wrong} | "
                     f"{_cell(index.get((case.id, 'caught', 'final')))} |")
    lines += ["", "## Changes since the gap round", "", "Every report whose judged outcome differs from the gap round's, with the "
              "landed fix that changed it (evals/golden/baseline.py CHANGED_SINCE_GAP_ROUND).", "",
              "| Case | Landed fix | Why | Reports that changed |", "|---|---|---|---|"]
    changed = differences(rows, gap_round()["rows"])
    for case_id, entries in CHANGED_SINCE_GAP_ROUND.items():
        reports = "; ".join(f"{variant}/{phase}: " + ", ".join(f"{field} {before} -> {after}" for field, (before, after) in fields.items())
                            for (case, variant, phase), fields in changed.items() if case == case_id)
        for entry in entries:
            lines.append(f"| {case_id} | {entry.item} ({entry.commit}, {entry.finding}) | {entry.why} | {reports or 'none'} |")
    block = {"code_under_test": code_under_test, "valuation_date": valuation_date, "measurement": measurement, "agreement": agreement,
             "attestations": attestations, "headline": figures}
    head = json.dumps(block, indent=1)[:-2]
    body = ",\n".join("  " + json.dumps(row) for row in ordered(rows))
    lines += ["", "## Machine-readable outcomes", "", "```json", head + ',\n "rows": [\n' + body + "\n ]\n}", "```", ""]
    return "\n".join(lines)


def render_problem(suite, cases_by_id, path: Path) -> str | None:
    """None when the results file at ``path`` is exactly what ``render`` gives for ``suite`` (a fresh full run) with the
    facts the file records (RECORDED_FACTS); otherwise the first line that differs."""
    recorded = read_results(path)
    missing = [name for name in RECORDED_FACTS if name not in recorded]
    if missing:
        return f"{path.name} does not record {', '.join(missing)}: record a new results file with --write"
    expected = render(suite, cases_by_id, **{name: recorded[name] for name in RECORDED_FACTS})
    lines = zip_longest(path.read_text(encoding="utf-8").split("\n"), expected.split("\n"), fillvalue="(no line)")
    for number, (line, wanted) in enumerate(lines, start=1):
        if line != wanted:
            return (f"{path.name} is not what this code renders from a fresh run and the facts it records (record a new "
                    f"one with --write): line {number} reads {line[:160]!r} where this code renders {wanted[:160]!r}")
    return None
