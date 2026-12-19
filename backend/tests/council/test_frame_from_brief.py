"""frame_from_brief (domain/frame.py; rd-3 acceptance 3): the 40 golden briefs convert, each typed limit yields exactly one
criterion, and each mapping rule holds on briefs built for it."""

from __future__ import annotations

from copy import deepcopy
from datetime import date
from decimal import Decimal
import re

from hypothesis import HealthCheck, given, settings, strategies as st
import pytest

from evals.golden.cases import cases
from round_robin.deliberation.quotes import NUMBERS_MISSING, VERIFIED, verify
from round_robin.domain.frame import BASELINE_LABEL, DEADLINE_IDS, MAX_FACT, Budget, Deadline, Fact, Frame, InvalidFrame, LeadTime, frame_from_brief
from round_robin.orchestration.controller import resolved_brief
from round_robin.schemas.briefs import DraftBrief, deadline_requirement_description

from backend.tests.council.council_support import HOSTILE, SIZED, TYPED, not_plain

GOLDEN = cases(date(2026, 12, 18))
#: The IDs of a manual requirement that restates the deadline: the workspace editor's (frontend/app/live-workspace.tsx) and
#: the one orchestration/controller.py resolved_brief adds, with or without the suffix it adds to an ID in use.
RESTATING_IDS = re.compile(r"requirement_deadline|requirement_server_deadline(?:_[1-9][0-9]*)?")


def line(option: str, kind: str, amount: str | None, **changes) -> dict:
    frequency = "monthly" if kind in ("recurring", "maintenance") else "once"
    value = {"id": f"cost_{option}_{kind}", "label": f"{kind} cost", "kind": kind, "amount": amount, "currency": "USD", "quantity": "1",
             "frequency": frequency, "status": "included", "unknown_reason": None if amount is not None else "Amount not supplied",
             "source_ref": f"quote_{option}", "unit": "item"}
    return {**value, **changes}


def offer(identity: str, label: str, role: str = "candidate", **changes) -> dict:
    lines = [line(identity, kind, "100") for kind in ("upfront", "recurring", "installation", "maintenance", "tax_delivery")]
    return {"id": identity, "label": label, "role": role, "provenance": "user_supplied", "cost_components": lines, "consequences": [], **changes}


def requirement(identity: str, description: str, metric: str = "manual", operator: str = "manual", threshold: str | None = None) -> dict:
    return {"id": identity, "description": description, "origin": "user_supplied", "metric": metric, "operator": operator, "threshold": threshold}


def brief(**changes) -> dict:
    value = {"schema_version": "1.0", "revision": 1, "title": "Replace the label system", "question": "Which label system should we adopt?",
             "background": "", "goal": "Print repeatable labels.", "currency": "USD", "budget": None, "deadline": None, "timezone": "America/Phoenix",
             "location": "", "horizon_months": 12, "options": [offer("candidate_a", "LabelPro 300"), offer("candidate_b", "TagMaster")],
             "hard_requirements": [], "preferences": [], "user_facts": [], "selected_attachment_ids": [], "public_research_terms": []}
    return {**value, **changes}


def convert(value: dict) -> Frame:
    return frame_from_brief(DraftBrief.model_validate(value))


def limits(frame: Frame, kind: type) -> list:
    return [item for item in frame.criteria if isinstance(item.limit, kind)]


# --- The golden briefs ------------------------------------------------------------------------------------------------


def expected_criteria(value: dict) -> list[tuple[str, bool, object]]:
    """The criteria the module's rules give for a brief, as (label, must-have, limit), worked out from its JSON."""
    requirements = value["hard_requirements"]
    caps = [value["budget"]] * (value["budget"] is not None) + [item["threshold"] for item in requirements
                                                                 if item["metric"] == "total_cost" and item["operator"] == "lte"]
    rows = [(f"Total cost at most {min(caps, key=Decimal)} {value['currency']}", True, Budget(min(caps, key=Decimal), value["currency"]))] if caps else []
    deadline = date.fromisoformat(value["deadline"]) if value["deadline"] else None
    if deadline:
        rows.append((f"Complete by {value['deadline']}", True, Deadline(deadline)))
    for item in requirements:
        restated = deadline and item["metric"] == "manual" and (RESTATING_IDS.fullmatch(item["id"]) is not None
                                                                 or item["description"] == deadline_requirement_description(deadline))
        if item["metric"] == "total_cost" or restated:
            continue
        rows.append((item["description"], True, LeadTime(int(item["threshold"])) if item["metric"] == "lead_time_days" else None))
    rows.extend((item["description"], False, None) for item in sorted(value["preferences"], key=lambda item: item["rank"]))
    return rows


@pytest.mark.parametrize("case", GOLDEN, ids=[case.id for case in GOLDEN])
def test_each_golden_brief_converts(case):
    frame = convert(case.brief)
    options = case.brief["options"]
    assert frame.kind == "choose_one" and frame.question == case.brief["question"] and frame.timezone == case.brief["timezone"]
    assert frame.currency == case.brief["currency"] and frame.horizon_months == case.brief["horizon_months"]
    assert [item.label for item in frame.options[:len(options)]] == [item["label"] for item in options]
    assert [item.id for item in frame.options] == [f"O{index}" for index in range(1, len(frame.options) + 1)]
    quo = [index for index, item in enumerate(options, 1) if item["role"] == "status_quo"]
    assert frame.baseline == (f"O{quo[0]}" if quo else f"O{len(options) + 1}")
    assert len(frame.options) == len(options) + (not quo)
    if not quo:
        assert frame.option(frame.baseline).label == BASELINE_LABEL and not frame.option(frame.baseline).priced
    validated = DraftBrief.model_validate(case.brief)
    for index, item in enumerate(validated.options, 1):
        option = frame.option(f"O{index}")
        assert (option.cost_lines, option.tax_rates, option.exchange_rates) == (tuple(item.cost_components), tuple(item.tax_rates), tuple(item.exchange_rates))
    assert [(item.label, item.must_have, item.limit) for item in frame.criteria] == expected_criteria(case.brief)
    assert [item.rank for item in frame.criteria] == list(range(1, len(frame.criteria) + 1))
    facts = [item.text for item in frame.facts]
    assert {item.origin for item in frame.facts} <= {"owner"} and {item.party for item in frame.facts} <= {"owner"}
    assert facts[0] == f"The owner's goal: {case.brief['goal']}" and set(case.brief["user_facts"]) <= set(facts)
    assert {f"O{index} {item['label']}: {text}" for index, item in enumerate(options, 1) for text in item["consequences"]} <= set(facts)


@pytest.mark.parametrize("case", GOLDEN, ids=[case.id for case in GOLDEN])
def test_each_typed_limit_of_a_golden_brief_yields_exactly_one_criterion(case):
    """A budget (the brief's budget field and its total-cost requirement), a deadline (the brief's deadline field and its
    restating requirement) and each lead-time requirement each give exactly one criterion of its kind."""
    frame = convert(case.brief)
    value = case.brief
    budgets = value["budget"] is not None or any(item["metric"] == "total_cost" for item in value["hard_requirements"])
    leads = [item for item in value["hard_requirements"] if item["metric"] == "lead_time_days"]
    assert len(limits(frame, Budget)) == budgets and len(limits(frame, Deadline)) == (value["deadline"] is not None)
    assert [item.limit.days for item in limits(frame, LeadTime)] == [int(item["threshold"]) for item in leads]
    if value["deadline"] is not None:
        assert not any(item.label.startswith(f"Complete by {value['deadline']};") for item in frame.criteria)


def test_the_golden_briefs_cover_each_kind_of_limit_and_option_list():
    frames = {case.id: convert(case.brief) for case in GOLDEN}
    assert len(frames) == 40
    assert any(limits(frame, Budget) for frame in frames.values()) and any(limits(frame, Deadline) for frame in frames.values())
    assert any(limits(frame, LeadTime) for frame in frames.values()) and any(not frame.criteria for frame in frames.values())
    assert any(frame.option(frame.baseline).label == BASELINE_LABEL for frame in frames.values())
    assert any(frame.option(frame.baseline).label != BASELINE_LABEL for frame in frames.values())
    assert any(not item.must_have for frame in frames.values() for item in frame.criteria)


def test_a_resolved_brief_gives_the_same_frame_as_the_brief_it_resolves():
    """The requirements that orchestration/controller.py resolved_brief adds for a brief's budget and deadline add no
    criterion: each golden brief and a brief with a budget and a deadline give the same Frame as their resolved briefs."""
    for case in GOLDEN:
        resolved, added = resolved_brief(case.brief)
        assert convert(resolved) == convert(case.brief), case.id
    resolved, added = resolved_brief(brief(budget="900", deadline="2027-03-01"))
    assert added == ["requirement_server_budget", "requirement_server_deadline"]
    assert convert(resolved) == convert(brief(budget="900", deadline="2027-03-01"))
    assert [item.label for item in convert(resolved).criteria] == ["Total cost at most 900 USD", "Complete by 2027-03-01"]


# --- Each rule ----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("budget, thresholds, expected", [
    ("2500", [], "2500"), (None, ["3000"], "3000"), ("2500", ["3000"], "2500"), ("2500", ["2400.50"], "2400.50"), (None, ["10", "9.999999"], "9.999999"),
    ("0", ["5"], "0"),
])
def test_the_budget_is_the_least_of_the_budget_and_the_at_most_cost_requirements(budget, thresholds, expected):
    value = brief(budget=budget, hard_requirements=[requirement(f"requirement_cost_{index}", f"Cost cap {index}", "total_cost", "lte", threshold)
                                                    for index, threshold in enumerate(thresholds)])
    frame = convert(value)
    assert [(item.id, item.limit) for item in limits(frame, Budget)] == [("K1", Budget(expected, "USD"))]
    assert frame.budget.label == f"Total cost at most {expected} USD" and frame.budget.must_have and len(frame.criteria) == 1


@pytest.mark.parametrize("identity, description", [
    ("requirement_deadline", "Complete by 2027-03-01; obtain a committed supplier schedule"),
    ("requirement_server_deadline", deadline_requirement_description("2027-03-01")),
    ("requirement_server_deadline_1", "Complete by then"),
    ("requirement_owner_deadline", deadline_requirement_description(date(2027, 3, 1))),
    # A known limit (ADR 0025): the requirement is folded whatever date its text names, so this text's 2027-04-01 is lost.
    ("requirement_deadline", "Complete by 2027-04-01; obtain a committed supplier schedule"),
])
def test_a_manual_requirement_that_restates_the_deadline_is_not_a_criterion_of_its_own(identity, description):
    frame = convert(brief(deadline="2027-03-01", hard_requirements=[requirement(identity, description), requirement("requirement_open", "Stay open")]))
    assert [(item.label, item.limit) for item in frame.criteria] == [("Complete by 2027-03-01", Deadline(date(2027, 3, 1))), ("Stay open", None)]
    assert DEADLINE_IDS == ("requirement_deadline", "requirement_server_deadline")


@pytest.mark.parametrize("identity, folded", [
    ("requirement_server_deadline_2", True), ("requirement_server_deadline_10", True), ("requirement_server_deadline_permit", False),
    ("requirement_server_deadline_0", False), ("requirement_server_deadline_01", False), ("requirement_deadline_1", False),
])
def test_only_the_documented_deadline_ids_are_folded(identity, folded):
    """resolved_brief's suffixes are "_1", "_2" and so on; another manual requirement whose ID only begins like a deadline
    ID, and whose text is its own, is a must-have of its own."""
    frame = convert(brief(deadline="2027-03-01", hard_requirements=[requirement(identity, "Obtain the building permit")]))
    assert [item.label for item in frame.criteria] == ["Complete by 2027-03-01", *([] if folded else ["Obtain the building permit"])]


def test_without_a_deadline_a_deadline_requirement_is_an_ordinary_must_have():
    frame = convert(brief(hard_requirements=[requirement("requirement_deadline", "Complete by 2027-03-01; obtain a committed supplier schedule")]))
    assert [(item.label, item.must_have, item.limit) for item in frame.criteria] == [
        ("Complete by 2027-03-01; obtain a committed supplier schedule", True, None)]
    assert frame.deadline is None


@pytest.mark.parametrize("threshold, days", [("14", 14), ("14.000000", 14), ("0", 0), ("3650", 3650)])
def test_a_lead_time_at_most_a_whole_number_of_days_is_a_typed_limit(threshold, days):
    frame = convert(brief(hard_requirements=[requirement("requirement_lead", "Delivered within two weeks", "lead_time_days", "lte", threshold)]))
    assert [(item.label, item.must_have, item.limit) for item in frame.criteria] == [("Delivered within two weeks", True, LeadTime(days))]


@pytest.mark.parametrize("metric, operator, threshold", [("lead_time_days", "lte", "14.5"), ("lead_time_days", "lte", "3651"), ("lead_time_days", "gte", "7"),
                                                         ("lead_time_days", "eq", "7"), ("total_cost", "gte", "1000"), ("total_cost", "eq", "1000")])
def test_a_requirement_the_frame_has_no_limit_for_is_refused(metric, operator, threshold):
    with pytest.raises(InvalidFrame, match="Hard requirement requirement_x has no Frame limit"):
        convert(brief(hard_requirements=[requirement("requirement_x", "Numeric", metric, operator, threshold)]))


def test_the_criteria_rank_the_budget_the_deadline_the_requirements_then_the_preferences_by_rank():
    value = brief(budget="2500", deadline="2027-03-01",
                  hard_requirements=[requirement("requirement_a", "First"), requirement("requirement_deadline", "Complete by 2027-03-01; x"),
                                     requirement("requirement_lead", "Lead", "lead_time_days", "lte", "10"), requirement("requirement_b", "Second")],
                  preferences=[{"id": "preference_c", "description": "Third preference", "rank": 7, "origin": "user_supplied"},
                               {"id": "preference_a", "description": "First preference", "rank": 1, "origin": "user_supplied"},
                               {"id": "preference_b", "description": "Second preference", "rank": 3, "origin": "user_supplied"}])
    frame = convert(value)
    assert [(item.id, item.rank, item.label, item.must_have) for item in frame.criteria] == [
        ("K1", 1, "Total cost at most 2500 USD", True), ("K2", 2, "Complete by 2027-03-01", True), ("K3", 3, "First", True), ("K4", 4, "Lead", True),
        ("K5", 5, "Second", True), ("K6", 6, "First preference", False), ("K7", 7, "Second preference", False), ("K8", 8, "Third preference", False)]


def test_more_than_12_criteria_is_refused_and_12_build():
    preferences = [{"id": f"preference_{index}", "description": f"Preference {index}", "rank": index, "origin": "user_supplied"} for index in range(1, 11)]
    assert len(convert(brief(budget="10", deadline="2027-01-01", preferences=preferences)).criteria) == 12
    with pytest.raises(InvalidFrame, match="The brief gives 13 criteria"):
        convert(brief(budget="10", deadline="2027-01-01", preferences=preferences, hard_requirements=[requirement("requirement_x", "Open")]))


def test_the_status_quo_is_the_baseline_where_it_stands_and_a_brief_without_one_gets_the_baseline_last():
    frame = convert(brief(options=[offer("candidate_a", "A"), offer("status_quo", "Keep", "status_quo"), offer("candidate_b", "B")]))
    assert [(item.id, item.label, item.role) for item in frame.options] == [("O1", "A", "candidate"), ("O2", "Keep", "baseline"), ("O3", "B", "candidate")]
    frame = convert(brief(options=[offer("candidate_a", "A")]))
    assert [(item.id, item.label, item.role, item.priced) for item in frame.options] == [("O1", "A", "candidate", True), ("O2", BASELINE_LABEL, "baseline", False)]
    with pytest.raises(InvalidFrame, match="from 2 to 8 options"):
        convert(brief(options=[]))
    with pytest.raises(InvalidFrame, match="from 2 to 8 options"):
        convert(brief(options=[offer("status_quo", "Keep", "status_quo")]))


def test_each_option_keeps_its_quote_tax_and_exchange_rate_lines():
    euro = line("candidate_a", "other", "50", currency="EUR", id="cost_a_euro", label="Imported part")
    value = brief(options=[offer("candidate_a", "A", tax_rates=[{"id": "tax_a", "label": "Sales tax", "percent": "8.25", "applies_to": ["cost_candidate_a_upfront"],
                                                                "rate_date": "2026-12-01", "source_ref": "quote_candidate_a"}],
                                 exchange_rates=[{"id": "rate_a", "label": "EUR to USD", "from_currency": "EUR", "to_currency": "USD", "rate": "1.1",
                                                  "rate_date": "2026-12-01", "source_ref": "rate_page"}]),
                           offer("candidate_b", "B")])
    value["options"][0]["cost_components"].append(euro)
    validated = DraftBrief.model_validate(value)
    frame = frame_from_brief(validated)
    option = frame.option("O1")
    assert option.cost_lines == tuple(validated.options[0].cost_components) and option.tax_rates == tuple(validated.options[0].tax_rates)
    assert option.exchange_rates == tuple(validated.options[0].exchange_rates) and option.priced


def test_the_question_is_the_title_when_the_question_is_blank():
    assert convert(brief(question="  ")).question == "Replace the label system"
    with pytest.raises(InvalidFrame, match="The question must be nonblank"):
        convert(brief(question="", title=" "))


def test_the_facts_are_the_goal_location_and_background_then_user_facts_then_consequences():
    """At the brief's limits, the goal and the background are one fact each, of 4,018 and 12,012 characters."""
    options = [offer("candidate_a", "LabelPro", consequences=["Needs a new shelf.", "  "]), offer("status_quo", "Keep", "status_quo", consequences=["Fails the goal."])]
    value = brief(goal="g" * 4000, location="Phoenix", background="b" * 12000, user_facts=["We open in March.", " "], options=options)
    texts = [item.text for item in convert(value).facts]
    assert texts == ["The owner's goal: " + "g" * 4000, "Location or site context: Phoenix", "Background: " + "b" * 12000, "We open in March.",
                     "O1 LabelPro: Needs a new shelf.", "O2 Keep: Fails the goal."]
    assert [len(text) for text in texts[:3]] == [4018, 33, 12_012]
    assert [item.id for item in convert(value).facts] == [f"F{index}" for index in range(1, len(texts) + 1)]
    assert convert(brief(goal=" ", user_facts=[])).facts == ()


def test_a_blank_field_is_left_out_and_a_field_is_kept_whole():
    assert [item.text for item in convert(brief(goal="x" + " " * 3999, user_facts=[])).facts] == ["The owner's goal: x" + " " * 3999]
    assert [item.text for item in convert(brief(goal=" ", location="\n", background="\t ", user_facts=[])).facts] == []


@pytest.mark.parametrize("head, tail, claim, whole", [
    ("The fee is USD 1,6", "00.00 a year, payable in advance.", "the fee is USD 1.6", "the fee is USD 1,600.00"),
    ("installation takes two", " hundred days from the order.", "installation takes two days", "installation takes two hundred days"),
])
def test_no_fact_cuts_a_numeral_or_a_number_phrase(head, tail, claim, whole):
    """A background whose 2,000th character, with its prefix, falls inside "USD 1,600.00" or "two hundred days" is one fact,
    so a quote that ends where a cut at 2,000 characters would end ("... USD 1,6", "... takes two") supports neither the
    part it shows nor the whole number."""
    background = "w" * (2000 - len("Background: ") - len(head) - 1) + " " + head + tail
    facts = [item.text for item in convert(brief(background=background)).facts if item.text.startswith("Background: ")]
    assert facts == ["Background: " + background] and ("Background: " + background)[:2000].endswith(head)
    assert verify(head, facts[0], claim) == verify(head, facts[0], whole) == NUMBERS_MISSING
    assert verify(head + tail, facts[0], whole) == VERIFIED


def test_the_longest_fact_is_the_longest_field_frame_from_brief_writes_as_one():
    """MAX_FACT is the background's limit in the brief's schema after "Background: ", and no other fact of a brief at its
    limits is longer; a Fact takes MAX_FACT characters and refuses one more."""
    limits = DraftBrief.model_json_schema()["properties"]
    assert MAX_FACT == len("Background: ") + limits["background"]["maxLength"] == 12_012
    labels, text = "l" * 500, "c" * 500
    options = [*(offer(f"option_{index}", labels, consequences=[text] * 10) for index in range(4)),
               offer("status_quo", labels, "status_quo", consequences=[text] * 10)]
    value = brief(goal="g" * limits["goal"]["maxLength"], location="p" * limits["location"]["maxLength"], background="b" * 12000,
                  user_facts=["u" * 500] * 30, options=options)
    lengths = [len(item.text) for item in convert(value).facts]
    assert max(lengths) == MAX_FACT and lengths.count(MAX_FACT) == 1
    assert len(Fact("F1", "x" * MAX_FACT, "owner").text) == MAX_FACT
    with pytest.raises(InvalidFrame, match=f"F1's text must be .*at most {MAX_FACT} characters"):
        Fact("F1", "x" * (MAX_FACT + 1), "owner")


def test_quote_lines_without_a_horizon_are_refused():
    with pytest.raises(InvalidFrame, match="horizon"):
        convert(brief(horizon_months=None))


# --- A brief that was not validated, or changed after it was -------------------------------------------------------------


def test_only_a_draft_brief_converts():
    for value in (brief(), None, "brief", [brief()]):
        with pytest.raises(InvalidFrame, match="frame_from_brief\\(\\) takes a DraftBrief"):
            frame_from_brief(value)


@pytest.mark.parametrize("field, value", [("budget", "abc"), ("budget", 5), ("options", [{"id": "x"}]), ("horizon_months", "12"), ("timezone", "Mars/Base"),
                                          ("hard_requirements", "none"), ("preferences", [1]), ("user_facts", [None]), ("deadline", "2027-02-30"),
                                          ("currency", "usd"), ("question", None), ("title", "")])
def test_a_brief_changed_after_validation_is_validated_again(field, value):
    valid = DraftBrief.model_validate(brief())
    setattr(valid, field, value)
    with pytest.raises(InvalidFrame, match="The brief is not a valid DraftBrief"):
        frame_from_brief(valid)


def test_a_brief_built_without_validation_is_validated_again():
    with pytest.raises(InvalidFrame, match="The brief is not a valid DraftBrief"):
        frame_from_brief(DraftBrief.model_construct(**{**brief(), "budget": "-5"}))
    with pytest.raises(InvalidFrame, match="The brief is not a valid DraftBrief"):
        frame_from_brief(DraftBrief.model_construct())
    assert frame_from_brief(DraftBrief.model_construct(**DraftBrief.model_validate(brief()).__dict__)) == convert(brief())


class WiderBrief(DraftBrief):
    """A subclass of DraftBrief with a field the brief does not have."""

    extra_field: str = "x"


def test_a_subclass_with_more_fields_is_refused():
    with pytest.raises(InvalidFrame, match="The brief is not a valid DraftBrief"):
        frame_from_brief(WiderBrief.model_validate(brief()))


BRIEF_FIELDS = sorted(DraftBrief.model_fields)
VALID = DraftBrief.model_validate(brief())


@pytest.mark.parametrize("value", [*SIZED.values(), *TYPED.values()], ids=[*SIZED, *TYPED])
@pytest.mark.parametrize("field", BRIEF_FIELDS)
def test_a_sized_or_typed_value_in_any_brief_field_is_refused_or_converted(field, value):
    """A brief built without validation, with each SIZED and TYPED value in each of its fields, is refused with InvalidFrame or
    converts to a Frame that holds only plain values."""
    try:
        frame = frame_from_brief(DraftBrief.model_construct(**{**VALID.__dict__, field: value}))
    except InvalidFrame:
        return
    assert not_plain(frame) == []


@settings(max_examples=800, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow])
@given(st.lists(st.sampled_from(BRIEF_FIELDS), min_size=1, max_size=2, unique=True), st.lists(HOSTILE, min_size=2, max_size=2))
def test_a_brief_with_hostile_values_is_refused_or_converted(fields, values):
    """A brief built without validation, with HOSTILE values in one or two fields, is refused with InvalidFrame or converts
    to a Frame that holds only plain values."""
    value = {**DraftBrief.model_validate(brief()).__dict__, **dict(zip(fields, values))}
    try:
        frame = frame_from_brief(DraftBrief.model_construct(**value))
    except InvalidFrame:
        return
    assert not_plain(frame) == []


# --- Random briefs ----------------------------------------------------------------------------------------------------


@st.composite
def briefs(draw) -> dict:
    """Valid briefs: random options; a budget or none; a deadline or none; hard requirements of each metric with each
    operator the schema allows it, some under IDs that restate the deadline or begin like them; and preferences."""
    options = [offer(f"option_{index}", f"Option {index}") for index in range(draw(st.integers(0, 4)))]
    if draw(st.booleans()):
        options.insert(draw(st.integers(0, len(options))), offer("status_quo", "Keep", "status_quo"))
    count = len(options)
    metrics = st.sampled_from([("manual", "manual", None), ("manual", "manual", None), ("manual", "lte", "5"), ("manual", "gte", "5"), ("manual", "eq", "5"),
                               ("total_cost", "lte", "2500"), ("total_cost", "lte", "1999.5"), ("total_cost", "gte", "100"), ("total_cost", "eq", "100"),
                               ("lead_time_days", "lte", "14"), ("lead_time_days", "lte", "7.5"), ("lead_time_days", "gte", "3"),
                               ("lead_time_days", "eq", "7")])
    requirements = []
    for index, (metric, operator, threshold) in enumerate(draw(st.lists(metrics, max_size=8))):
        identity = draw(st.sampled_from((f"requirement_{index}", "requirement_deadline", "requirement_deadline_1", "requirement_server_deadline",
                                         f"requirement_server_deadline_{index}", f"requirement_server_deadline_{index + 1}",
                                         "requirement_server_deadline_permit")))
        if identity not in {item["id"] for item in requirements}:
            requirements.append(requirement(identity, f"Requirement {index}", metric, operator, threshold))
    ranks = draw(st.lists(st.integers(1, 10), max_size=6, unique=True))
    preferences = [{"id": f"preference_{rank}", "description": f"Preference {rank}", "rank": rank, "origin": "user_supplied"} for rank in ranks]
    deadline = draw(st.sampled_from((None, "2027-03-01")))
    return brief(options=options, budget=draw(st.sampled_from((None, "3000", "1500"))), deadline=deadline, hard_requirements=requirements,
                 preferences=preferences, horizon_months=draw(st.sampled_from((12, None))) if count else 12)


def refusal(value: dict) -> str | None:
    """Why the module's rules refuse a brief from briefs(), worked out from its JSON; None when they accept it."""
    for item in value["hard_requirements"]:
        if item["metric"] == "total_cost" and item["operator"] != "lte" or item["metric"] == "lead_time_days" and (item["operator"] != "lte" or "." in item["threshold"]):
            return "has no Frame limit"
    rows = expected_criteria(value)
    if len(rows) > 12:
        return "criteria"
    options = len(value["options"]) + (not any(item["role"] == "status_quo" for item in value["options"]))
    if options < 2:
        return "from 2 to 8 options"
    priced = bool(value["options"]) or any(isinstance(limit, Budget) for _, _, limit in rows)
    if priced and value["horizon_months"] is None:
        return "horizon"
    return None


@settings(max_examples=1500, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much])
@given(briefs())
def test_a_random_brief_converts_by_the_rules_or_is_refused_for_a_documented_reason(value):
    why = refusal(value)
    if why is not None:
        with pytest.raises(InvalidFrame, match=why):
            convert(value)
        return
    frame = convert(value)
    assert [(item.label, item.must_have, item.limit) for item in frame.criteria] == expected_criteria(value)
    assert len(limits(frame, Budget)) <= 1 and len(limits(frame, Deadline)) == (value["deadline"] is not None)
    assert sum(item.role == "baseline" for item in frame.options) == 1 and not_plain(frame) == []
    assert deepcopy(value) == value
