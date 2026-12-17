"""Decision accuracy and repeat-decision agreement, from structured outputs, for any arm (experiments-evaluation-stats-9).

The audit's probe showed the study runner's only endpoint was a usefulness rating: an arm that changed its recommendation
on every repeat tied a perfectly stable one, 16 of 16 useful. These tests score arms with known answers exactly, and
measure run-to-run flips.
"""

from __future__ import annotations

from fractions import Fraction
import random

from hypothesis import given, settings, strategies as st
import pytest

from evals.golden.cases import cases
from evals.golden.legacy_arm import decisions, run_suite
from evals.score import (Accuracy, Decision, Agreement, crashed, decision_accuracy, decision_correct, decision_from_report, judge,
                         narrative_flags, repeat_agreement, self_contradiction, summarize, table)

CASES = cases()
BY_ID = {case.id: case for case in CASES}


def scripted(arm: str, choose, seeds=(0,)) -> list[Decision]:
    """An arm whose every decision is ``choose(case, seed)``: its answers are known before scoring."""
    return [Decision(case.id, arm, seed, choose(case, seed)) for case in CASES for seed in seeds]


def test_a_scripted_arm_with_known_answers_scores_exactly():
    arms = (scripted("ideal", lambda case, seed: case.ideal) + scripted("wrong_pick", lambda case, seed: case.wrong_pick)
            + scripted("abstain", lambda case, seed: None))
    accuracy = decision_accuracy(arms, BY_ID)
    # Every ideal answer is in its key; the scripted wrong pick is acceptable only in D1 (a tie), F1 and F3 (no wrong
    # pick: abstaining is acceptable there); abstaining is acceptable in B2, B4, D1, E1, F1 and F3.
    assert accuracy == {"ideal": Accuracy(40, 40), "wrong_pick": Accuracy(3, 40), "abstain": Accuracy(6, 40)}
    assert accuracy["wrong_pick"].rate == Fraction(3, 40) and Accuracy(0, 0).rate == 0
    assert {case.id for case in CASES if decision_correct(case, None)} == {"B2", "B4", "D1", "E1", "F1", "F3"}


def test_the_probes_flipping_arm_no_longer_ties_a_stable_one():
    """The kit probe's E4: three executions per task, one arm flips its recommendation on every repeat."""
    seeds = (0, 1, 2)
    stable = scripted("stable", lambda case, seed: case.ideal, seeds)

    def flipping(case, seed):
        options = list(case.labels)
        return options[seed % len(options)]
    flips = scripted("flipping", flipping, seeds)
    agreement = repeat_agreement(stable + flips)
    assert agreement["stable"] == Agreement(Fraction(1), 40, ())
    # Every case has at least two options, so the first two seeds always differ; with three or more, all three differ.
    two = [case for case in CASES if len(case.labels) == 2]
    expected = Fraction(sum(Fraction(1, 3) for _ in two), 40)
    assert agreement["flipping"].rate == expected and agreement["flipping"].cases == 40
    assert set(agreement["flipping"].flipped) == set(BY_ID)
    accuracy = decision_accuracy(stable + flips, BY_ID)
    assert accuracy["stable"].rate == 1 and accuracy["flipping"].rate < Fraction(1, 2)


def test_two_seeds_give_an_agreement_rate():
    def noisy(case, seed):
        options = [None, *case.labels]
        return random.Random(f"{case.id}:{seed}").choice(options)
    arm = scripted("noisy", noisy, (0, 1))
    pairs = {case.id: (noisy(case, 0), noisy(case, 1)) for case in CASES}
    agreeing = sum(first == second for first, second in pairs.values())
    result = repeat_agreement(arm)["noisy"]
    assert result.rate == Fraction(agreeing, 40) and 0 < agreeing < 40
    assert set(result.flipped) == {case_id for case_id, (first, second) in pairs.items() if first != second}


def test_the_legacy_arm_scores_from_its_published_reports_with_two_seeds():
    """Decision accuracy and agreement for the real legacy pipeline, from the recommendation each report publishes."""
    sample = [BY_ID[case_id] for case_id in ("A1", "B2", "C1")]
    meetings = [meeting for seed in (0, 1) for meeting in run_suite(sample, variants=("oracle", "wrong"), seed=seed).meetings]
    assert len(meetings) == 12 and all(meeting.crash is None for meeting in meetings)
    found = decisions(meetings)
    assert {item.arm for item in found} == {"legacy-oracle-v1", "legacy-oracle-final", "legacy-wrong-v1", "legacy-wrong-final"}
    accuracy, agreement = decision_accuracy(found, BY_ID), repeat_agreement(found)
    # The oracle variant publishes the answer key in every case; the wrong synthesizer's pick is published in A1 and
    # C1 (its owner fail is disputed, not applied) but not in B2, whose computed budget fail withholds every pick.
    assert accuracy["legacy-oracle-final"] == Accuracy(6, 6) and accuracy["legacy-wrong-v1"] == Accuracy(2, 6)
    assert all(value == Agreement(Fraction(1), 3, ()) for value in agreement.values())
    assert decision_from_report("A1", "arm", 0, None) == Decision("A1", "arm", 0, None, None)


@settings(max_examples=60, deadline=None)
@given(st.lists(st.tuples(st.sampled_from(sorted(BY_ID)), st.sampled_from(["x", "y"]), st.integers(0, 3),
                          st.sampled_from([None, "candidate_a", "candidate_b", "status_quo"])), max_size=60), st.randoms())
def test_scores_depend_on_the_decisions_alone(raw, shuffler):
    items = [Decision(case, arm, seed, option) for case, arm, seed, option in raw]
    shuffled = list(items)
    shuffler.shuffle(shuffled)
    assert decision_accuracy(items, BY_ID) == decision_accuracy(shuffled, BY_ID)
    assert repeat_agreement(items) == repeat_agreement(shuffled)
    for arm, value in decision_accuracy(items, BY_ID).items():
        mine = [item for item in items if item.arm == arm]
        assert value == Accuracy(sum(decision_correct(BY_ID[item.case], item.option_id) for item in mine), len(mine))
    runs = {}
    for item in items:
        runs.setdefault(item.arm, {}).setdefault(item.case, []).append(item.option_id)
    repeated = {arm for arm, by_case in runs.items() if any(len(options) >= 2 for options in by_case.values())}
    assert set(repeat_agreement(items)) == repeated
    for arm, value in repeat_agreement(items).items():
        assert 0 <= value.rate <= 1 and (value.rate == 1) == (not value.flipped)
        assert value.cases == sum(len(options) >= 2 for options in runs[arm].values()) >= 1


@settings(max_examples=40, deadline=None)
@given(st.dictionaries(st.sampled_from(sorted(BY_ID)), st.tuples(st.sampled_from([None, "candidate_a", "candidate_b"]),
                                                                  st.sampled_from([None, "candidate_a", "candidate_b"])), min_size=1))
def test_with_two_seeds_agreement_is_the_share_of_cases_whose_runs_agree(pairs):
    items = [Decision(case, "arm", seed, option) for case, options in pairs.items() for seed, option in enumerate(options)]
    result = repeat_agreement(items)["arm"]
    assert result.rate == Fraction(sum(first == second for first, second in pairs.values()), len(pairs))
    assert result.cases == len(pairs)


# ------------------------------------------------------------------ the gap round's judgements on scripted reports


def report(case_id: str, option: str | None, readiness: str | None, *, tradeoff: str = "", change: str = "", next_action: str = "",
           reasons=(), dissent=(), main_reasons=(), comparison=None) -> dict:
    case = BY_ID[case_id]
    rows = comparison or [{"option_id": option_id, "total": "100", "known_subtotal": "100"} for option_id in case.labels]
    return {"recommendation": {"option_id": option} if option else None, "readiness": readiness, "tradeoff": tradeoff,
            "what_would_change_answer": change, "next_action": next_action, "readiness_reasons": list(reasons),
            "dissent": list(dissent), "main_reasons": list(main_reasons), "comparison": rows}


@pytest.mark.parametrize("case_id, variant, option, readiness, choice_status, readiness_status", [
    ("A1", "oracle", "candidate_a", "conditional", "correct", "ok"),
    ("A1", "oracle", "candidate_b", "ready_to_choose", "wrong", "certifies_wrong_option"),
    ("A1", "oracle", "candidate_b", "conditional", "wrong", "endorses_wrong_option"),
    ("A1", "oracle", None, "insufficient_evidence", "missed", "underconfident"),
    ("A1", "wrong", None, "insufficient_evidence", "abstain_ok", "ok"),
    ("A1", "oracle", "candidate_a", "no_feasible_option", "correct", "false_infeasible"),
    ("F1", "oracle", None, "ready_to_choose", "abstain_ok", "overconfident"),
    ("B2", "oracle", None, "insufficient_evidence", "abstain_ok", "mislabeled"),
])
def test_the_gap_rounds_judgement_of_one_report(case_id, variant, option, readiness, choice_status, readiness_status):
    phase = "v1" if variant != "sim" else "sim"
    row = judge(BY_ID[case_id], variant, phase, report(case_id, option, readiness))
    assert (row["choice_status"], row["readiness_status"]) == (choice_status, readiness_status)
    assert row["decision_correct"] == decision_correct(BY_ID[case_id], option)


def test_the_narrative_predicates_on_scripted_reports():
    a1 = BY_ID["A1"]
    flagged = narrative_flags(a1, report("A1", "candidate_b", "ready_to_choose",
                                         tradeoff="Keep handwritten labels has the lowest eligible cost.",
                                         next_action="Confirm the quoted charges for Keep handwritten labels."))
    assert {flag for flag, _ in flagged} == {"recommended_option_absent_from_decisive_tradeoff", "real_alternative_absent_from_narrative",
                                             "ruled_out_option_framed_as_cost_leader_or_comparator",
                                             "next_action_asks_cost_details_of_ruled_out_option"}
    assert narrative_flags(a1, None) == []
    k2 = narrative_flags(BY_ID["K2"], report("K2", "candidate_b", "ready_to_choose", tradeoff="Tool B (onboarding fee) and Tool A (no onboarding fee).",
                                             change="At month 30, no option meets the required total.",
                                             next_action="Confirm whether your planned term falls on the month 29 or month 30 side of this change.",
                                             main_reasons=["A common cost ranking is unavailable."]))
    assert {flag.split(":")[0] for flag, _ in k2} == {"inert_off_plan_budget_boundary_guidance", "ready_headline_but_narrative_says_ranking_unavailable",
                                                     "decisive_fact_missing"}
    infeasible = narrative_flags(BY_ID["H1"], report("H1", "candidate_a", "conditional", tradeoff="Option A (lower upfront) against Option B (lower monthly): no current quote can meet all hard requirements; break-even is 20."))
    assert [flag for flag, _ in infeasible] == ["false_infeasibility_at_plan_horizon"]
    general = narrative_flags(BY_ID["J4"], report("J4", "candidate_a", "conditional", tradeoff="Enter Germany first costs less.", next_action="Ask each supplier for a quote."))
    assert {flag for flag, _ in general} == {"supplier_cost_framing_on_general_question", "non_price_reason_for_choice_absent", "real_alternative_absent_from_narrative"}
    clean = narrative_flags(BY_ID["J4"], report("J4", "candidate_a", "conditional", next_action="Contact the ten German leads.",
                                                tradeoff="Enter Germany first over Enter France first: German demand is three times French demand."))
    assert clean == []
    unpriced = report("A1", "candidate_a", "conditional", tradeoff="LabelPro 300 printer only.",
                      comparison=[{"option_id": "candidate_a", "total": "1600", "known_subtotal": "1600"}])
    assert [flag for flag, _ in narrative_flags(a1, unpriced)] == []


def test_a_contradicted_headline_and_a_crash_are_recorded():
    contradicting = report("A1", "candidate_b", "conditional", tradeoff="LabelPro 300 printer has the lowest eligible cost.")
    assert self_contradiction(BY_ID["A1"], contradicting).startswith("headline recommends TagMaster subscription")
    assert self_contradiction(BY_ID["A1"], report("A1", None, None)) is None
    assert self_contradiction(BY_ID["A1"], report("A1", "candidate_a", "conditional", tradeoff="LabelPro 300 printer is cheaper.")) is None
    row = crashed(BY_ID["A1"], "oracle", "v1", "ValueError: boom")
    assert row["choice_status"] == row["readiness_status"] == "crash" and not row["decision_correct"]
    summary = summarize([row, judge(BY_ID["A1"], "oracle", "v1", report("A1", "candidate_b", "ready_to_choose", dissent=["LabelPro 300 printer is better."]))],
                        BY_ID, "scripted")
    assert summary["crashed"] == 1 and summary["wrong"] == 1 and summary["certified_wrong"] == 1 and summary["silent_wrong"] == 0
    assert "| scripted | 2 | 1/2 (50%) | 1 |" in table([summary]) and table([summary]).count("\n") == 2
