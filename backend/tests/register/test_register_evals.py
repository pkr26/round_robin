"""Register checks closed by DecisionBench, the evals/ package (IMPROVEMENT_PLAN section 5).

Class (b) findings about how the product's decisions are measured close here, on the new path's acceptance. The study
runner in experiments/ keeps its own defects, unpatched, until decision D5 retires it (REGISTER.md, "Superseded findings
and their legacy checks"). The full acceptance suites are in evals/tests, which scripts/verify.py and CI's Tier 0 job run.
"""

from __future__ import annotations

from fractions import Fraction

from audit_register import assert_corrected, finding
from evals.golden.cases import cases
from evals.golden.legacy_arm import decisions, run_suite
from evals.score import Agreement, Decision, decision_accuracy, repeat_agreement


@finding("experiments-evaluation-stats-9")
def test_decisions_are_scored_for_accuracy_and_repeat_agreement_against_answer_keys():
    """The audit's probe (E4) ran an arm that recommended a different option on each of a task's three executions: it
    scored 16 of 16 useful, tied a perfectly stable baseline on every task, and no summary named agreement, because the
    only endpoint was a usefulness rating and no task held an expected decision. DecisionBench scores the decision
    itself, from structured outputs, against each golden brief's answer key, and measures run-to-run flips."""
    golden = cases()
    by_id = {case.id: case for case in golden}
    seeds = (0, 1, 2)
    # The probe's two arms over all 40 golden briefs: one stable, one that flips its recommendation on every repeat.
    stable = [Decision(case.id, "stable", seed, case.ideal) for case in golden for seed in seeds]
    flipping = [Decision(case.id, "flipping", seed, list(case.labels)[seed % len(case.labels)]) for case in golden for seed in seeds]
    # The real legacy pipeline, run twice, with a right and a wrong synthesizer: its published reports' decisions.
    sample = [by_id["A1"], by_id["C1"], by_id["B2"]]
    meetings = [meeting for seed in (0, 1) for meeting in run_suite(sample, variants=("oracle", "wrong"), seed=seed).meetings]
    assert len(meetings) == 12 and all(meeting.crash is None for meeting in meetings)
    legacy = decisions(meetings)
    accuracy = decision_accuracy(stable + flipping + legacy, by_id)
    agreement = repeat_agreement(stable + flipping + legacy)

    assert_corrected(len(golden) == 40 and all(case.acceptable and case.ideal in case.acceptable for case in golden),
                     "a task carries no expected decision to score a recommendation against")
    assert_corrected(accuracy["stable"].rate == 1 and accuracy["flipping"].rate < 1,
                     f"decision accuracy does not separate the stable arm ({accuracy['stable'].rate}) from the flipping one "
                     f"({accuracy['flipping'].rate})")
    # 26 golden briefs have two options, where the flipping arm's three runs agree on one pair of three; the other 14 agree on none.
    assert_corrected(agreement["stable"] == Agreement(Fraction(1), 40, ())
                     and agreement["flipping"].rate == Fraction(26, 120) and set(agreement["flipping"].flipped) == set(by_id),
                     f"repeat-decision agreement does not measure run-to-run flips: {agreement['stable']}, {agreement['flipping']}")
    assert_corrected(accuracy["legacy-oracle-final"].rate == 1 and accuracy["legacy-wrong-final"].rate == Fraction(1, 3)
                     and all(value.rate == 1 and value.cases == 3 for arm, value in agreement.items() if arm.startswith("legacy-")),
                     f"the legacy pipeline's published decisions are not scored: {accuracy}, {agreement}")
