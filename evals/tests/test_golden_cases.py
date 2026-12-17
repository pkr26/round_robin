"""The golden briefs and their answer keys: an exact port of the gap round's, plus passages where a truth is unstated."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from evals.golden.cases import KIT_FIELDS, KIT_TODAY, Case, cases, digest, local_today
from round_robin.schemas.briefs import DraftBrief

#: sha256 of the kit's own cases() (probes/audit/gaps2/decision-quality/golden_cases.py, sha256 051e3171...80df) in
#: canonical form at its valuation date, computed with evals.golden.cases.digest on 2026-12-17 from the kit file itself.
KIT_DIGEST = "9ecd066c7710d7764b3ab39f03d3ea6a6e985bb50cb92d989711d3e3cbb04f2e"
GROUPS = {"A": 6, "B": 5, "C": 3, "D": 2, "E": 3, "F": 3, "G": 3, "H": 4, "I": 3, "J": 4, "K": 4}
TRUTH_VALUES = {"pass", "fail", "not_applicable", "unknown"}


def test_the_port_reproduces_the_kits_forty_cases_exactly():
    ported = cases(KIT_TODAY)
    assert [case.id for case in ported][:3] == ["A1", "A2", "A3"]
    assert digest(ported) == KIT_DIGEST
    assert set(KIT_FIELDS) < {name for name in Case.__dataclass_fields__}


def test_the_groups_and_identities_match_the_gap_round():
    ported = cases(KIT_TODAY)
    assert len(ported) == 40 and len({case.id for case in ported}) == 40
    assert {group: sum(case.id[0] == group for case in ported) for group in GROUPS} == GROUPS
    assert sum(not case.ui for case in ported) == 5 and {case.id for case in ported if not case.ui} == {"E1", "E2", "E3", "I2", "K1"}


def test_every_answer_key_is_consistent_with_its_brief():
    for case in cases():
        brief = DraftBrief.model_validate(case.brief)
        options = {option.id for option in brief.options}
        keys = {requirement.id for requirement in brief.hard_requirements} | {"deadline"}
        assert case.ideal in case.acceptable, case.id
        assert case.acceptable <= options | {None} and case.ineligible <= options and case.inert <= options, case.id
        assert case.wrong_pick is None or case.wrong_pick in options, case.id
        assert case.ideal not in case.ineligible, case.id
        assert all(option in options and requirement in keys and value in TRUTH_VALUES
                   for (option, requirement), value in case.truth.items()), case.id
        assert case.kind in {"choose", "abstain", "tie", "infeasible"}, case.id
        assert (None in case.acceptable) == (case.kind != "choose"), case.id
    assert sum(case.genuine_error for case in cases()) == 37
    assert {case.id for case in cases() if not case.genuine_error} == {"D1", "F1", "F3"}


def test_a_passage_backs_every_must_have_truth_the_brief_does_not_state():
    """Rule of the port: a passage for every option with a definite truth that is neither stated nor deliberately unknown."""
    needing_passages = set()
    for case in cases():
        assert case.stated <= set(case.truth), case.id
        needed = {option for (option, requirement), value in case.truth.items()
                  if value != "unknown" and (option, requirement) not in case.stated
                  and case.oracle_claims.get((option, requirement)) != "unknown"}
        assert set(case.passages) == needed, case.id
        for option, text in case.passages.items():
            assert option in case.labels and 20 <= len(text) <= 300 and "{" not in text and text.strip() == text, (case.id, option)
        needing_passages |= {(case.id, option) for option in needed}
    assert needing_passages == {("A2", "candidate_a"), ("A2", "candidate_b"), ("C1", "candidate_b"),
                                ("E3", "candidate_a"), ("E3", "candidate_b"), ("E3", "status_quo")}


def test_a_deliberately_unknown_truth_gets_no_passage():
    by_id = {case.id: case for case in cases()}
    assert by_id["C2"].passages == {} and by_id["C2"].oracle_claims[("candidate_b", "requirement_square")] == "unknown"
    assert "status_quo" not in by_id["K3"].passages and by_id["K3"].oracle_claims[("status_quo", "deadline")] == "unknown"


@pytest.mark.parametrize("today", [KIT_TODAY, date(2027, 6, 30), date(2031, 2, 28)])
def test_dates_follow_the_day_the_cases_are_built(today):
    by_id = {case.id: case for case in cases(today)}
    lines = lambda case_id, option: by_id[case_id].brief["options"][option]["cost_components"]
    assert {line["quote_valid_until"] for line in lines("E1", 0)} == {(today - timedelta(days=20)).isoformat()}
    assert {line["quote_valid_until"] for line in lines("E1", 1)} == {(today + timedelta(days=30)).isoformat()}
    assert by_id["I3"].brief["deadline"] == by_id["K3"].brief["deadline"] == (today + timedelta(days=47)).isoformat()
    installation = next(line for line in lines("E3", 2) if line["kind"] == "installation")
    assert installation["status"] == "not_applicable" and installation["quote_valid_until"] == (today - timedelta(days=20)).isoformat()


def test_by_default_the_cases_are_built_for_today_in_the_briefs_time_zone():
    today = local_today()
    assert digest(cases()) in {digest(cases(today)), digest(cases(local_today()))}
    assert abs(today - date.today()) <= timedelta(days=1)


def test_readiness_expectations_follow_the_kind_and_phase():
    by_id = {case.id: case for case in cases()}
    assert by_id["B2"].readiness("live_final") == {"no_feasible_option"}
    assert by_id["F1"].readiness("sim") == {"insufficient_evidence", "conditional"}
    assert by_id["D1"].readiness("live_final") == {"insufficient_evidence", "conditional", "ready_to_choose"}
    assert by_id["D1"].readiness("live_v1") == {"insufficient_evidence", "conditional"}
    assert by_id["A1"].readiness("live_final") == {"ready_to_choose"} and by_id["A1"].readiness("live_v1") == {"conditional"}
    assert by_id["J1"].readiness("live_final") == {"conditional"}
    assert by_id["A1"].labels == {"candidate_a": "LabelPro 300 printer", "candidate_b": "TagMaster subscription", "status_quo": "Keep handwritten labels"}
