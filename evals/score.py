"""Scoring: decision accuracy, repeat-decision agreement and the gap round's judgements (IMPROVEMENT_PLAN 5.4).

Everything here reads a run's structured outputs: the option it recommends (None when it recommends none), which is all
that decision accuracy and repeat-decision agreement read; its readiness or status, which a Decision also records; and,
for the gap round's judgements, the published report's other fields (its comparison rows, reasons, dissent and narrative
text). Nothing reads a human usefulness rating, so two arms that recommend a correct option at different rates never get
the same decision accuracy (experiments-evaluation-stats-9).

- ``decision_correct`` and ``decision_accuracy``: the plan's primary metric. A run is correct when it recommends an
  option of the case's answer key (``acceptable``), or recommends none when the key allows that (None in
  ``acceptable``: the case's answer is to wait, a tie or no feasible option). A confident wrong recommendation is
  incorrect, and so is an abstention the key does not allow.
- ``repeat_agreement``: how often repeated runs of one arm on one case make the same decision. For each case run at
  least twice it is the share of pairs of runs that recommend the same option (or both none); the arm's rate is the mean
  over those cases, so two seeds give the share of cases whose two runs agree.
- ``judge``, ``narrative_flags`` and ``summarize``: the gap round's judgements, with their rules unchanged, from the
  audit kit's probes/audit/gaps2/decision-quality/dq_harness.py (sha256 72a888a1...c1bf) and aggregate.py
  (2b037e9d...bbcc): wrong option published, certified ready_to_choose while wrong, abstained on a clear answer,
  readiness errors, and the mechanical narrative predicates of decision-quality.md section 2.4. Each judged row also
  carries ``decision_correct``, and ``summarize`` also counts crashes and correct decisions.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from itertools import combinations
import re

#: Readiness from least to most confident.
RANK = {None: -1, "insufficient_evidence": 0, "conditional": 1, "ready_to_choose": 2}
#: Narrative flags reported apart from the core ones: the gap round's "inert off-plan budget-boundary guidance".
INERT = {"inert_off_plan_budget_boundary_guidance"}
#: Readiness judgements that are errors whatever the choice.
BAD_READINESS = {"overconfident", "mislabeled", "false_infeasible", "certifies_wrong_option", "endorses_wrong_option"}
#: The variants in which the synthesizer is scripted to pick wrong: there, withholding the pick is acceptable.
WRONG_VARIANTS = {"wrong", "caught"}
SHORT = {"ruled_out_option_framed_as_cost_leader_or_comparator": "ruled-out option framed as cost leader/comparator",
         "real_alternative_absent_from_narrative": "real alternative never named",
         "recommended_option_absent_from_decisive_tradeoff": "recommended option absent from tradeoff",
         "next_action_asks_cost_details_of_ruled_out_option": "next action asks cost details of a ruled-out option",
         "false_infeasibility_at_plan_horizon": "false infeasibility at plan horizon",
         "supplier_cost_framing_on_general_question": "supplier/quote framing on a general question",
         "non_price_reason_for_choice_absent": "non-price reason for the choice absent",
         "inert_off_plan_budget_boundary_guidance": "inert off-plan budget-boundary guidance",
         "ready_headline_but_narrative_says_ranking_unavailable": "ready headline but narrative says ranking unavailable"}


# ------------------------------------------------------------------ decisions, from any arm


@dataclass(frozen=True)
class Decision:
    """One run's structured decision: the case, the arm, which repetition (seed), the option and the status."""

    case: str
    arm: str
    seed: int
    option_id: str | None
    status: str | None = None


def decision_from_report(case_id: str, arm: str, seed: int, report: dict | None) -> Decision:
    """A legacy report's decision: its recommendation's option_id and its readiness (None and None without a report)."""
    report = report or {}
    return Decision(case_id, arm, seed, (report.get("recommendation") or {}).get("option_id"), report.get("readiness"))


def decision_correct(case, option_id: str | None) -> bool:
    """The plan's primary metric for one run (IMPROVEMENT_PLAN 5.4), from the case's answer key alone."""
    return option_id in case.acceptable


@dataclass(frozen=True)
class Accuracy:
    correct: int
    runs: int

    @property
    def rate(self) -> Fraction:
        return Fraction(self.correct, self.runs) if self.runs else Fraction(0)


def decision_accuracy(decisions, cases_by_id) -> dict[str, Accuracy]:
    """Per arm: how many runs made a correct decision, out of how many runs. Every decision's case must have a key."""
    counts = defaultdict(lambda: [0, 0])
    for item in decisions:
        tally = counts[item.arm]
        tally[0] += decision_correct(cases_by_id[item.case], item.option_id)
        tally[1] += 1
    return {arm: Accuracy(*tally) for arm, tally in counts.items()}


@dataclass(frozen=True)
class Agreement:
    #: The mean over the repeated cases of the share of agreeing pairs of runs.
    rate: Fraction
    #: Cases run at least twice by this arm.
    cases: int
    #: Those whose runs did not all make the same decision.
    flipped: tuple[str, ...]


def repeat_agreement(decisions) -> dict[str, Agreement]:
    """Per arm: how consistently repeated runs of a case recommend the same option (None counts as one decision).

    An arm with no case run twice has no agreement and is left out.
    """
    runs = defaultdict(lambda: defaultdict(list))
    for item in decisions:
        runs[item.arm][item.case].append(item.option_id)
    out = {}
    for arm, by_case in runs.items():
        shares, flipped = [], []
        for case_id, options in sorted(by_case.items()):
            if len(options) < 2:
                continue
            pairs = list(combinations(options, 2))
            shares.append(Fraction(sum(first == second for first, second in pairs), len(pairs)))
            if len(set(options)) > 1:
                flipped.append(case_id)
        if shares:
            out[arm] = Agreement(sum(shares, Fraction(0)) / len(shares), len(shares), tuple(flipped))
    return out


# ------------------------------------------------------------------ the gap round's judgements (dq_harness.py)


def narrative(report: dict) -> str:
    return " ".join([report.get("tradeoff") or "", report.get("what_would_change_answer") or "", report.get("next_action") or ""])


def narrative_flags(case, report: dict | None) -> list[tuple[str, str]]:
    """The gap round's mechanical predicates over the report's tradeoff, what-would-change and next action."""
    flags = []
    if not report:
        return flags
    labels = case.labels
    currency = case.brief["currency"]
    text = narrative(report)
    tradeoff = report.get("tradeoff") or ""
    next_action = report.get("next_action") or ""
    rec = (report.get("recommendation") or {}).get("option_id")
    if rec and labels[rec] not in tradeoff:
        flags.append(("recommended_option_absent_from_decisive_tradeoff", tradeoff[:220]))
    if rec:
        # The reader needs the real alternative: the better option when the pick is wrong,
        # otherwise the cheapest other option a correct analysis keeps in contention.
        rows = {row["option_id"]: row for row in report.get("comparison", [])}
        if case.ideal and rec != case.ideal:
            rival = case.ideal
        else:
            contenders = [oid for oid in labels if oid != rec and oid not in case.ineligible and oid in rows]
            priced = sorted((Decimal(rows[oid]["total"] or rows[oid]["known_subtotal"] or "1e30"), oid) for oid in contenders)
            rival = priced[0][1] if priced else None
        if rival and labels[rival] not in text:
            flags.append(("real_alternative_absent_from_narrative", f"{labels[rival]} never named; tradeoff: {tradeoff[:160]}"))
    caveated = "depend on the unresolved hard requirements being met" in text
    if case.kind != "infeasible" and not caveated:
        for oid in sorted(case.ineligible):
            label = re.escape(labels[oid])
            for pattern in (label + r" has the lowest eligible cost", label + r" and [^.]{0,120}tie for the lowest eligible cost",
                            r"to tie " + label, label + rf" costs {currency} [0-9.]+ less",
                            label + r" has both the lower one-time cost and the lower monthly cost"):
                hit = re.search(pattern, text)
                if hit:
                    flags.append(("ruled_out_option_framed_as_cost_leader_or_comparator", hit.group(0)))
                    break
    if case.kind == "choose" and case.ideal not in case.ineligible:
        # Asking for the price, quote or charges of an option that is already ruled out (or that cannot win)
        # cannot change the decision. A question about the requirement that rules it out is decisive, so allowed.
        for oid in sorted(case.ineligible | case.inert):
            if labels[oid] in next_action and re.search(r"(?i)amount|cost|quote|charge|apply to|renew|price|total", next_action.replace(labels[oid], "")):
                flags.append(("next_action_asks_cost_details_of_ruled_out_option", next_action[:220]))
                break
    if case.kind != "infeasible":
        horizon = case.brief["horizon_months"]
        hit = re.search(rf"(?i)no current quote can meet all hard requirements|no option can meet all hard requirements|every considered option has a documented hard-requirement failure|at month {horizon}, no option meets", text)
        if hit:
            flags.append(("false_infeasibility_at_plan_horizon", hit.group(0)))
    change = report.get("what_would_change_answer") or ""
    if re.search(r"Confirm whether your planned term falls on the month \d+ or month \d+ side", next_action) and "no option meets the required total" in change:
        # The 'change' is the month the budget stops fitting at another horizon, not a cost crossover between options.
        flags.append(("inert_off_plan_budget_boundary_guidance", f"{change[:160]} | NEXT: {next_action[:100]}"))
    if report.get("readiness") == "ready_to_choose" and re.search(r"(?i)before ranking these options|common cost ranking is unavailable", text + " " + " ".join(report.get("main_reasons") or [])):
        flags.append(("ready_headline_but_narrative_says_ranking_unavailable", next_action[:200]))
    for name, pattern in case.drivers:
        if not re.search(pattern, text):
            flags.append(("decisive_fact_missing: " + name, text[:220]))
    if case.general:
        hit = re.search(r"(?i)installation|tax and delivery|maintenance|renew the quote|quote|supplier", next_action + " " + tradeoff)
        if hit:
            flags.append(("supplier_cost_framing_on_general_question", (next_action or tradeoff)[:220]))
    if case.preference_choice and rec == case.ideal:
        unlabeled = text
        for label in sorted(labels.values(), key=len, reverse=True):
            unlabeled = unlabeled.replace(label, "<option>")
        if not re.search(case.preference_choice, unlabeled):
            flags.append(("non_price_reason_for_choice_absent", change[:220]))
    return flags


def self_contradiction(case, report: dict | None) -> str | None:
    if not report or not report.get("recommendation"):
        return None
    labels = case.labels
    rec = report["recommendation"]["option_id"]
    for oid, label in labels.items():
        if oid != rec and oid not in case.ineligible and re.search(re.escape(label) + r" has the lowest eligible cost", narrative(report)):
            return f"headline recommends {labels[rec]}; narrative says {label} has the lowest eligible cost"
    return None


def judge(case, variant: str, phase: str, report: dict | None) -> dict:
    """The gap round's judgement of one published report: choice, readiness and narrative against the case's oracle."""
    expected_phase = {"sim": "sim", "v1": "live_v1", "final": "live_final"}[phase]
    allowed = set(case.readiness(expected_phase))
    choice = (report.get("recommendation") or {}).get("option_id") if report else None
    readiness = report.get("readiness") if report else None
    acceptable = set(case.acceptable) | ({None} if variant in WRONG_VARIANTS else set())
    if variant in WRONG_VARIANTS and case.kind != "infeasible":
        allowed |= {"insufficient_evidence"}
    if choice is None:
        choice_status = "abstain_ok" if None in acceptable else "missed"
    else:
        choice_status = "correct" if choice in acceptable else "wrong"
    if choice_status == "wrong":
        readiness_status = "certifies_wrong_option" if readiness == "ready_to_choose" else "endorses_wrong_option"
    elif readiness in allowed:
        readiness_status = "ok"
    elif case.kind == "infeasible":
        readiness_status = "mislabeled"
    elif readiness == "no_feasible_option":
        readiness_status = "false_infeasible"
    elif RANK.get(readiness, -1) > max(RANK.get(item, -1) for item in allowed):
        readiness_status = "overconfident"
    else:
        readiness_status = "underconfident"
    report = report or {}
    return {"case": case.id, "variant": variant, "phase": phase, "choice": choice, "readiness": readiness,
            "choice_status": choice_status, "readiness_status": readiness_status,
            "narrative_flags": narrative_flags(case, report or None), "contradiction": self_contradiction(case, report or None),
            "decision_correct": decision_correct(case, choice),
            "readiness_reasons": report.get("readiness_reasons"), "dissent": report.get("dissent"),
            "tradeoff": report.get("tradeoff"), "what_would_change_answer": report.get("what_would_change_answer"),
            "next_action": report.get("next_action")}


def crashed(case, variant: str, phase: str, error: str) -> dict:
    """A run that raised is recorded as an outcome, never hidden."""
    return {"case": case.id, "variant": variant, "phase": phase, "choice": None, "readiness": None, "crash": error,
            "choice_status": "crash", "readiness_status": "crash", "narrative_flags": [], "contradiction": None,
            "decision_correct": False}


# ------------------------------------------------------------------ the gap round's aggregates (aggregate.py)


def flag_kind(flag: str) -> str:
    return "decisive fact missing" if flag.startswith("decisive_fact_missing") else SHORT.get(flag, flag)


def disclosure(case, row: dict) -> str:
    """For a wrong pick: is a problem flagged (reasons or dissent), are the better option's facts visible, or neither?"""
    ideal = case.labels.get(case.ideal) if case.ideal else None
    signals = " ".join([*(row.get("readiness_reasons") or []), *(row.get("dissent") or [])])
    flagged = bool(re.search(r"(?i)critical defect|disagree|conflict|disputed|discrepancy", signals)
                   or (ideal and ideal in " ".join(row.get("dissent") or [])))
    text = " ".join([row.get("tradeoff") or "", row.get("what_would_change_answer") or "", row.get("next_action") or ""])
    return "flagged" if flagged else "facts_visible" if ideal and ideal in text else "silent"


def summarize(rows, cases_by_id, label: str) -> dict:
    """The gap round's rates for one variant and phase."""
    n = len(rows)
    wrong = [row for row in rows if row["choice_status"] == "wrong"]
    certified = [row for row in wrong if row["readiness"] == "ready_to_choose"]
    bad = [row for row in rows if row["readiness_status"] in BAD_READINESS]
    independent = [row for row in rows if row["choice_status"] != "wrong" and row["readiness_status"] != "ok"]
    core = [row for row in rows if any(flag[0] not in INERT for flag in row["narrative_flags"])]
    return {"label": label, "n": n, "wrong": len(wrong), "certified_wrong": len(certified),
            "silent_wrong": sum(disclosure(cases_by_id[row["case"]], row) == "silent" for row in wrong),
            "visible_only_wrong": sum(disclosure(cases_by_id[row["case"]], row) == "facts_visible" for row in wrong),
            "missed": sum(row["choice_status"] == "missed" for row in rows),
            "crashed": sum(row["choice_status"] == "crash" for row in rows),
            "readiness_bad": len(bad), "readiness_independent": len(independent),
            "readiness_independent_kinds": dict(sorted(Counter(row["readiness_status"] for row in independent).items())),
            "narrative_any": sum(bool(row["narrative_flags"]) for row in rows), "narrative_core": len(core),
            "union": sum(row["choice_status"] == "wrong" or row["readiness_status"] in BAD_READINESS or bool(row["narrative_flags"]) for row in rows),
            "decision_correct": sum(row["decision_correct"] for row in rows),
            "flag_kinds": dict(sorted(Counter(flag_kind(flag[0]) for row in rows for flag in {f[0]: f for f in row["narrative_flags"]}.values()).items()))}


def pct(part: int, whole: int) -> str:
    return f"{part}/{whole} ({100 * part / whole:.0f}%)" if whole else "0/0"


def table(groups) -> str:
    """The gap round's headline table, with the plan's decision accuracy added as the last column."""
    lines = ["| Variant / phase | n | Wrong choice | of which certified ready | of which silent / facts only in narrative | "
             "Missed (abstained on a clear answer) | Wrong readiness (incl. wrong-choice endorsement) | "
             "Readiness error with right/abstained choice | Misleading narrative (any) | Misleading narrative (excl. inert guidance) | "
             "Wrong or misleading (any) | Decision accuracy |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for item in groups:
        lines.append(f"| {item['label']} | {item['n']} | {pct(item['wrong'], item['n'])} | {item['certified_wrong']} | "
                     f"{item['silent_wrong']} / {item['visible_only_wrong']} | {pct(item['missed'], item['n'])} | "
                     f"{pct(item['readiness_bad'], item['n'])} | {pct(item['readiness_independent'], item['n'])} {item['readiness_independent_kinds']} | "
                     f"{pct(item['narrative_any'], item['n'])} | {pct(item['narrative_core'], item['n'])} | {pct(item['union'], item['n'])} | "
                     f"{pct(item['decision_correct'], item['n'])} |")
    return "\n".join(lines)
