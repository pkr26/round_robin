"""prior-audit-recheck-a-1 and -7: a decision holds only while its dated inputs do, and an expired quote withdraws a
recommendation only where it can change it (IMPROVEMENT_PLAN 7.3 #17, 7.5 Phase 1, 7.6 T6; docs/adr/0018).

The rules live in the readiness core, reports/readiness.py, as pure functions over plain values; build_report only calls
them, and hands them only a recommendation that has survived the hard-requirement veto. Each lapse is one reason in one of
three groups: a withdrawal (an expired quote that withdrew the recommendation), a condition (a lapse that bears on the
decision) or a note (an expired quote that cannot change the result). Withdrawals lead the reasons, then the outcome
sentence, then the conditions and the other conditions of a choice, and the notes come last. A reason speaks of "the
recommendation of X" only while X stands, or when that reason withdraws X.

This module tests the core with plain values first, then checks with an AST walk that build_report keeps no expiry or
deadline logic of its own and applies the veto before the core. It publishes reports through the real build_report (the
plan's acceptance (2) to (4), and the review's cases of a pick that already fails a hard requirement), and tests each input
that build_report computes for the core: the accepted owner attestations' valid-through dates; the exclusions, which rest
only on verdicts whose sources are current (a synthesis or audit verdict citing an expired quote counts for nothing); and
cost_reach, called directly and through build_report, which gives the recommended option's total or highest possible total
(none while an open charge could raise it, its current lines' total while only a rebate is open) and each option's lowest
possible total; the bounds and the sources a verdict may rest on are taken on the valuation date, not the day the run
started; and the run's start day and the valuation date are the days the brief's timezone counts. It drives the API (the
quote date's round trip into a run, and the run view of a ready report whose validity has passed), checks that an
attestation never expires on a not-applicable line, renders the exports' validity note, and closes with six Hypothesis
properties: the freshness result's reasons appear exactly when its validity has passed and fall in the right group with the
right wording; the core's sources agree with the set arithmetic build_report used before; an expired date on a
not-applicable line never changes a published report; the core's expiry agrees with the calculator's; no published reason
describes a recommendation the report does not make; and, against an oracle that never calls cost_reach or the core, an
expiry withdraws exactly the recommendations it could change.
"""

from __future__ import annotations

import ast
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import inspect
from io import BytesIO
import json
import re
import textwrap
from zoneinfo import ZoneInfo

from hypothesis import event, given, settings, strategies as st
from pydantic import ValidationError
from pypdf import PdfReader
import pytest
from sqlalchemy import select

from backend.tests.register.register_support import (api_client, attest_all, factory, golden_brief, golden_option,  # noqa: F401 - factory is a fixture
                                                     panel_script, publish_stub, run_live, run_simulated, verdict)
from backend.tests.test_api import application, client, command, create, preflight  # noqa: F401 - application and client are fixtures
from backend.tests.test_orchestration import drain
from round_robin.database.models import EvidenceRecord, ReportVersion, Run
from round_robin.orchestration import reporting
from round_robin.reports import readiness
from round_robin.reports.exports import render_saved_report, valuation_note
from round_robin.reports.readiness import (QUOTE_FRESHNESS_DAYS, CurrentSources, Freshness, QuoteLine, assess_freshness, attested_dates,
                                           current_sources, deadline_passed, derive_readiness, expired, expired_sources, freshness_policy,
                                           lapsed_conditions, line_valid_through, quote_lines)
from round_robin.research.calculator import cost_bounds, lifecycle_total, open_costs
from round_robin.research.discussion import assessment_expiry, expired_quote_refs
from round_robin.schemas.briefs import CostComponent, DraftBrief, Option, deadline_requirement_description
from round_robin.schemas.reports import EssentialDependency, OptionComparison, ReviewCoverage
from round_robin.schemas.runtime import RuntimeDecisionReport

VALUED = date(2026, 11, 29)
ENTERED = date(2026, 11, 1)
FOUR_INCH = "requirement_labels"
UNDEFENDED = "No defensible preferred option with a feasibility basis has been established."
INFEASIBLE = ("Every considered option fails a hard requirement within its stated evidence or supplied-input scope; this is not independent "
              "supplier certification.")
UNAVAILABLE = "No valid synthesis exists; recommendation and readiness are unavailable."


def quote(option_id="option_a", label="Upfront", *, status="included", until=None, dated=None, option_label=None, source=None) -> QuoteLine:
    return QuoteLine(option_id, option_label or option_id.replace("_", " ").title(), label, source or f"quote_{option_id}", status, until, dated)


# --- the core, with plain values ---------------------------------------------------------------------------------------

def test_a_line_holds_through_its_valid_through_date_or_its_freshness_window():
    assert QUOTE_FRESHNESS_DAYS == 30
    assert line_valid_through(quote(until=date(2026, 12, 5), dated=date(2026, 1, 1)), recorded_on=ENTERED) == date(2026, 12, 5)
    assert line_valid_through(quote(dated=date(2026, 11, 20)), recorded_on=ENTERED) == date(2026, 12, 20)
    assert line_valid_through(quote(), recorded_on=ENTERED) == date(2026, 12, 1)
    # Without its run's start day, an undated line's window starts on the valuation date.
    assert assess_freshness(valuation_date=VALUED, lines=[quote()]).valid_through == VALUED + timedelta(days=30)


@pytest.mark.parametrize(("offset", "passed"), [(-1, False), (0, False), (1, True)])
def test_a_deadline_holds_through_its_own_day(offset, passed):
    assert deadline_passed(date(2026, 12, 10), date(2026, 12, 10) + timedelta(days=offset)) is passed
    assert deadline_passed(None, VALUED) is False


def test_quote_lines_read_the_saved_brief_and_expired_sources_skip_not_applicable_lines():
    brief = {"options": [{"id": "option_a", "label": "Amber", "cost_components": [
        {"label": "Upfront", "source_ref": "quote_a", "status": "included", "quote_valid_until": "2026-11-01"},
        {"label": "Support", "source_ref": "quote_support", "status": "not_applicable", "quote_valid_until": "2026-11-01", "quote_date": "2026-10-01"},
        {"label": "Install", "source_ref": "quote_install", "quote_valid_until": None}]}]}
    lines = quote_lines(brief)
    assert lines == [QuoteLine("option_a", "Amber", "Upfront", "quote_a", "included", date(2026, 11, 1), None),
                     QuoteLine("option_a", "Amber", "Support", "quote_support", "not_applicable", date(2026, 11, 1), date(2026, 10, 1)),
                     QuoteLine("option_a", "Amber", "Install", "quote_install", "included", None, None)]
    assert [expired(line, VALUED) for line in lines] == [True, False, False]
    assert expired_sources(lines, VALUED) == {"quote_a"} == expired_quote_refs(brief, VALUED)
    assert expired(lines[0], date(2026, 11, 1)) is False


def test_a_verdict_rests_only_on_sources_that_no_expired_quote_cites():
    lines = [quote(until=date(2026, 11, 1), source="quote_a"), quote("option_b", source="quote_b"),
             quote("option_b", "Support", status="not_applicable", until=date(2026, 1, 1), source="quote_support")]
    sources = current_sources({"quote_a": {}, "quote_b": {}, "quote_support": {}, "spec_b": {}}, lines, VALUED)
    assert sources == CurrentSources(frozenset({"quote_b", "quote_support", "spec_b"}), frozenset({"quote_a"}))
    assert sources.admits(["quote_b", "spec_b", "calc_b"]) and sources.admits([])
    assert not sources.admits(["spec_b", "quote_a"])


def test_the_accepted_attestations_give_their_valid_through_dates():
    receipts = [{"valid_until": "2026-12-01"}, {"valid_until": None}, {"result": "pass"}, {"valid_until": date(2027, 1, 2)}]
    assert attested_dates(receipts) == [date(2026, 12, 1), date(2027, 1, 2)]
    assert attested_dates([]) == []


@pytest.mark.parametrize(("version", "current"), [(None, False), ("legacy_v1", False), ("comparable_cost_choices_v2", False),
                                                  ("comparable_cost_choices_v4", False), ("comparable_cost_choices_v5", True),
                                                  ("comparable_cost_choices_v12", True), ("comparable_cost_choices_v5x", False)])
def test_only_reports_published_under_these_rules_carry_their_validity(version, current):
    assert freshness_policy(version) is current
    assert freshness_policy(reporting.ALGORITHM_POLICY_VERSION) is True


def test_the_decision_holds_through_its_earliest_applicable_date_and_a_lapse_is_named():
    lines = [quote(until=date(2026, 12, 20)), quote("option_b", dated=date(2026, 11, 15)),
             quote("option_b", "Support", status="not_applicable", until=date(2026, 1, 1))]
    current = assess_freshness(valuation_date=VALUED, recorded_on=ENTERED, lines=lines, attested_through=[date(2026, 12, 31)],
                               deadline=date(2026, 12, 24))
    # The not-applicable line's date is never read: the earliest date is option B's window, which ends on 2026-12-15.
    assert current == Freshness(date(2026, 12, 15))
    stale = assess_freshness(valuation_date=date(2026, 12, 16), recorded_on=ENTERED, lines=lines, deadline=date(2026, 12, 24))
    assert stale.valid_through == date(2026, 12, 15) and not stale.withdraw and stale.withdrawals == stale.notes == ()
    assert stale.conditions == ("Option B: the quote for Upfront is past its 30-day freshness window, which ended on 2026-12-15, before this "
                                "valuation date, 2026-12-16: it is dated 2026-11-15. Confirm its prices are still current, or enter a dated quote.",)
    undated = assess_freshness(valuation_date=date(2027, 11, 29), recorded_on=ENTERED, lines=[quote(), quote(label="Monthly")],
                               deadline=date(2026, 12, 24))
    assert undated.valid_through == date(2026, 12, 1)
    assert undated.reasons == undated.conditions == (
        "Deadline passed: the decision deadline, 2026-12-24, is before this valuation date, 2027-11-29. Confirm a new deadline, or that "
        "the choice can still be completed in time, in a follow-up.",
        "Option A: the quote for Upfront and Monthly is past its 30-day freshness window, which ended on 2026-12-01, before this valuation "
        "date, 2027-11-29: it has no quote date, so its window started on 2026-11-01, when this run started. Confirm its prices are still "
        "current, or enter a dated quote.")
    assert assess_freshness(valuation_date=VALUED, recorded_on=ENTERED) == Freshness(None)


def test_the_conditions_follow_their_documented_order():
    """Freshness.conditions: the passed deadline, each expired quote that bears on a decision with no recommendation, each
    quote past its freshness window, then each lapsed attestation, whatever order the lines come in."""
    result = assess_freshness(valuation_date=VALUED, recorded_on=date(2026, 10, 1), deadline=date(2026, 11, 20),
                              lines=[quote("option_a", "Upfront"), quote("option_b", "Monthly", until=date(2026, 11, 1))],
                              attested_through=[date(2026, 11, 25)])
    assert result.valid_through == date(2026, 10, 31) and result.withdrawals == result.notes == ()
    assert result.conditions == (
        "Deadline passed: the decision deadline, 2026-11-20, is before this valuation date, 2026-11-29. Confirm a new deadline, or that "
        "the choice can still be completed in time, in a follow-up.",
        "Option B: the quote for Monthly expired on 2026-11-01, before this valuation date, 2026-11-29, so those amounts count as unknown.",
        "Option A: the quote for Upfront is past its 30-day freshness window, which ended on 2026-10-31, before this valuation date, "
        "2026-11-29: it has no quote date, so its window started on 2026-10-01, when this run started. Confirm its prices are still "
        "current, or enter a dated quote.",
        "An owner attestation was valid through 2026-11-25, before this valuation date, 2026-11-29.")


def test_freshness_lists_withdrawals_then_conditions_then_notes():
    result = Freshness(VALUED, withdrawals=("W",), conditions=("C1", "C2"), notes=("N",))
    assert result.reasons == ("W", "C1", "C2", "N") and result.withdraw
    assert not Freshness(VALUED, conditions=("C1",), notes=("N",)).withdraw


def expiry_case(option_id, **choice):
    lines = [quote("option_a", option_label="Amber"), quote("option_b", option_label="Cobalt"),
             quote(option_id, "Monthly", until=date(2026, 11, 1), option_label={"option_a": "Amber", "option_b": "Cobalt"}[option_id])]
    return assess_freshness(valuation_date=VALUED, recorded_on=VALUED, lines=lines, chosen_label="Amber", currency="USD", **choice)


@pytest.mark.parametrize(("option_id", "choice", "group", "effect"), [
    ("option_a", {"chosen": "option_a"}, "withdrawals", "; the recommendation of Amber is withdrawn until a current quote is entered."),
    ("option_b", {"chosen": "option_a", "excluded": {"option_b"}, "chosen_high": Decimal("1600"), "lowest": {"option_b": None}}, "notes",
     "; this does not change the recommendation of Amber, because Cobalt already fails a hard requirement."),
    ("option_b", {"chosen": "option_a", "chosen_high": Decimal("1600"), "lowest": {"option_b": Decimal("1400")}}, "withdrawals",
     "; a current quote could still make Cobalt cheaper than Amber (its lowest possible total, USD 1400, is below Amber's USD 1600), "
     "so the recommendation of Amber is withdrawn until a current quote is entered."),
    ("option_b", {"chosen": "option_a", "chosen_high": Decimal("1600"), "lowest": {"option_b": None}}, "withdrawals",
     "; a current quote could still make Cobalt cheaper than Amber (its lowest possible total is unknown), so the recommendation of "
     "Amber is withdrawn until a current quote is entered."),
    ("option_b", {"chosen": "option_a", "chosen_high": None, "lowest": {"option_b": Decimal("1700")}}, "withdrawals",
     "; a current quote could still make Cobalt cheaper than Amber (Amber's own total has no upper limit), so the recommendation of "
     "Amber is withdrawn until a current quote is entered."),
    ("option_b", {"chosen": "option_a", "chosen_high": Decimal("1600"), "lowest": {"option_b": Decimal("1600")}}, "notes",
     "; even Cobalt's lowest possible total, USD 1600, is not below Amber's USD 1600, so a current quote cannot undercut the "
     "recommendation of Amber."),
    ("option_b", {}, "conditions", "."),
    ("option_b", {"excluded": {"option_b"}}, "notes", "."),
    # A pick that a supported result already fails is no recommendation: its own expiry is a note, worded plainly.
    ("option_a", {"chosen": "option_a", "excluded": {"option_a"}, "chosen_high": Decimal("1600")}, "notes", "."),
    ("option_b", {"chosen": "option_a", "excluded": {"option_a"}, "chosen_high": Decimal("1600"), "lowest": {"option_b": Decimal("1400")}},
     "conditions", "."),
], ids=["chosen", "excluded-rival", "rival-could-undercut", "rival-without-lower-limit", "chosen-without-upper-limit", "rival-cannot-undercut",
        "no-recommendation", "no-recommendation-excluded-option", "excluded-pick", "rival-of-an-excluded-pick"])
def test_an_expired_quote_withdraws_the_recommendation_only_where_it_can_change_it(option_id, choice, group, effect):
    result = expiry_case(option_id, **choice)
    label = "Amber" if option_id == "option_a" else "Cobalt"
    reason = f"{label}: the quote for Monthly expired on 2026-11-01, before this valuation date, 2026-11-29, so those amounts count as unknown{effect}"
    assert {name: getattr(result, name) for name in ("withdrawals", "conditions", "notes")} == {
        name: (reason,) if name == group else () for name in ("withdrawals", "conditions", "notes")}
    assert result.withdraw is (group == "withdrawals") and result.reasons == (reason,)
    assert result.valid_through == date(2026, 11, 1)


def test_a_quote_past_its_freshness_window_never_withdraws_a_recommendation():
    result = assess_freshness(valuation_date=date(2027, 1, 1), recorded_on=ENTERED, lines=[quote(), quote("option_b")], chosen="option_a",
                              chosen_high=Decimal("1"), lowest={"option_b": Decimal("0")}, excluded={"option_b"})
    assert not result.withdraw and len(result.conditions) == 2 and result.notes == ()


def test_once_one_expiry_withdraws_the_recommendation_no_other_reason_speaks_of_it():
    long = "L" * 300
    lines = [quote("option_a", f"{long} {index}", until=date(2026, 11, index + 1), option_label=long) for index in range(30)]
    lines += [quote("option_b", "Monthly"), quote("option_c", "Monthly", until=date(2026, 11, 2)),
              quote("option_d", "Monthly", until=date(2026, 11, 3))]
    result = assess_freshness(valuation_date=VALUED, recorded_on=date(2026, 10, 1), lines=lines, chosen="option_a", chosen_label=long,
                              deadline=date(2026, 11, 3), lowest={"option_c": Decimal("5")}, chosen_high=Decimal("1"), excluded={"option_d"})
    assert result.withdraw and len(result.withdrawals) == 1
    assert result.withdrawals[0].startswith("L" * 79 + "…: the quote for ") and "and 25 more lines expired on 2026-11-01" in result.withdrawals[0]
    assert result.withdrawals[0].endswith(f"the recommendation of {'L' * 79}… is withdrawn until a current quote is entered.")
    assert result.conditions[0].startswith("Deadline passed: the decision deadline, 2026-11-03")
    assert result.conditions[1].startswith("Option B: the quote for Monthly is past its 30-day freshness window, which ended on 2026-10-31")
    # Option C, which cannot undercut it, and the excluded option D are notes, and say nothing of a withdrawn recommendation.
    assert result.notes == ("Option C: the quote for Monthly expired on 2026-11-02, before this valuation date, 2026-11-29, so those amounts count "
                            "as unknown.",
                            "Option D: the quote for Monthly expired on 2026-11-03, before this valuation date, 2026-11-29, so those amounts count "
                            "as unknown.")
    assert len(result.reasons) == 5 and max(map(len, result.reasons)) < 1000


def test_a_lapsed_attestation_is_named_and_a_published_report_lapses_exactly_when_its_validity_has_passed():
    result = assess_freshness(valuation_date=VALUED, recorded_on=VALUED, attested_through=[date(2026, 11, 28), date(2026, 11, 29)])
    assert result == Freshness(date(2026, 11, 28), conditions=("An owner attestation was valid through 2026-11-28, before this valuation date, 2026-11-29.",))
    assert lapsed_conditions(VALUED, date(2026, 11, 28)) == ("The report's dated inputs held through 2026-11-28, before its valuation date, 2026-11-29.",)
    assert lapsed_conditions(VALUED, VALUED) == lapsed_conditions(VALUED, None) == lapsed_conditions(None, VALUED) == ()


def ready_inputs():
    comparison = [OptionComparison(option_id="option_a", label="Amber", role="candidate", total="1600.00", known_subtotal="1600.00", currency="USD",
                                   horizon_months=12, calculation_id="calc_a", caveat="Entered costs.",
                                   constraint_results=[{"requirement_id": "requirement_one", "result": "pass", "reason": "Checked.", "basis_refs": ["calc_a"],
                                                        "method": "human"}])]
    dependencies = [EssentialDependency(id="dependency_a", description="Costs", status="supported", accepted_scoped_support=True, reference_ids=["calc_a"],
                                        origin="user_supplied")]
    coverage = ReviewCoverage(proposal_providers=["openai", "google"], synthesizer="openai", auditor="anthropic", synthesis_valid=True, audit_succeeded=True)
    return {"comparison": comparison, "dependencies": dependencies, "coverage": coverage, "required_requirement_ids": {"requirement_one"}}


def test_derive_readiness_places_each_group_and_any_lapse_keeps_a_choice_from_being_ready():
    groups = {"withdrawal_reasons": ("W",), "freshness_reasons": ("C",), "freshness_notes": ("N",)}
    assert derive_readiness(selected_option_id="option_a", **ready_inputs())[0] == "ready_to_choose"
    for name, value in groups.items():
        assert derive_readiness(selected_option_id="option_a", **{name: value}, **ready_inputs()) == ("conditional", list(value))
    # A choice: the withdrawals, the lapses, the other conditions, then the notes.
    inputs = ready_inputs()
    inputs["coverage"].unresolved_critical_defect = True
    assert derive_readiness(selected_option_id="option_a", **groups, **inputs) == (
        "conditional", ["W", "C", "The audit retains an unresolved critical defect.", "N"])
    # No defensible choice: the withdrawals that removed it lead, then the outcome.
    assert derive_readiness(selected_option_id=None, **groups, **ready_inputs()) == ("insufficient_evidence", ["W", UNDEFENDED, "C", "N"])
    assert derive_readiness(selected_option_id=None, freshness_reasons=("C",), freshness_notes=("N",), **ready_inputs()) == (
        "insufficient_evidence", [UNDEFENDED, "C", "N"])
    inputs = ready_inputs()
    inputs["coverage"].synthesis_valid = False
    assert derive_readiness(selected_option_id="option_a", **groups, **inputs) == (None, [UNAVAILABLE, "W", "C", "N"])
    inputs = ready_inputs()
    inputs["comparison"][0].constraint_results[0].result = "fail"
    assert derive_readiness(selected_option_id="option_a", **groups, **inputs) == ("no_feasible_option", [INFEASIBLE, "W", "C", "N"])


# --- the rules live only in the core, and see only a recommendation that stands -----------------------------------------

#: The words of a rule over dates: a function that branches on, compares, orders or looks up one of them decides something
#: about freshness itself.
FRESHNESS_TERMS = ("quote_valid_until", "quote_date", "deadline", "valid_until", "valid_through", "expir", "as_of", "valuation", "today",
                   "stale", "lapse", "fresh", "recorded_on")
#: The functions defined in the readiness core. A name assigned from one of them holds a result the core computed (such as
#: build_report's ``freshness`` or ``sources``), so reading it decides nothing new. Imported names (date, Decimal) are not
#: among them.
CORE_FUNCTIONS = frozenset(name for name, value in inspect.getmembers(readiness, inspect.isfunction) if value.__module__ == readiness.__name__)


def _terms(node, exempt) -> set[str]:
    found = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Attribute) and isinstance(child.value, ast.Name) and child.value.id in exempt:
            continue
        name = (child.id if isinstance(child, ast.Name) else child.attr if isinstance(child, ast.Attribute)
                else child.value if isinstance(child, ast.Constant) and isinstance(child.value, str) else None)
        if name and any(term in name.lower() for term in FRESHNESS_TERMS) and not (isinstance(child, ast.Name) and child.id in exempt):
            found.add(name)
    return found


def freshness_logic(source: str) -> list[str]:
    """Each place where a function decides something about dates itself instead of asking the readiness core: a freshness
    term in a branch's test (if, conditional expression, while, assert, boolean operator or comprehension filter), in a
    comparison, in a min, max or sorted call, or in a subscript's key."""
    function = ast.parse(textwrap.dedent(source)).body[0]
    exempt = {target.id for node in ast.walk(function) if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
              and isinstance(node.value.func, ast.Name) and node.value.func.id in CORE_FUNCTIONS
              for target in node.targets if isinstance(target, ast.Name)}
    problems = []
    for node in ast.walk(function):
        if isinstance(node, (ast.If, ast.IfExp, ast.While, ast.Assert)):
            tests = [node.test]
        elif isinstance(node, ast.comprehension):
            tests = list(node.ifs)
        elif isinstance(node, (ast.BoolOp, ast.Compare)) or (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                                                             and node.func.id in {"min", "max", "sorted"}):
            tests = [node]
        elif isinstance(node, ast.Subscript):
            tests = [node.slice]
        else:
            tests = []
        for test in tests:
            if found := _terms(test, exempt):
                problems.append(f"line {test.lineno}: {sorted(found)} in {ast.unparse(test)[:100]}")
    return problems


def veto_then_core(source: str) -> list[str]:
    """build_report's order: the hard-requirement veto comes before the freshness call, which receives the choice that
    survived it, and after that call only ``if freshness.withdraw:`` may drop the choice."""
    function = ast.parse(textwrap.dedent(source)).body[0]
    calls = [index for index, statement in enumerate(function.body) if isinstance(statement, ast.Assign)
             and isinstance(statement.value, ast.Call) and getattr(statement.value.func, "id", None) == "assess_freshness"]
    if len(calls) != 1:
        return [f"build_report calls assess_freshness {len(calls)} times at its top level"]
    call = function.body[calls[0]]
    parents = {child: parent for parent in ast.walk(function) for child in ast.iter_child_nodes(parent)}
    drops = [node for node in ast.walk(function) if isinstance(node, ast.Assign) and ast.unparse(node) == "chosen = None"]
    vetoes = [node for node in drops if isinstance(parents[node], ast.If) and "selected is None" in ast.unparse(parents[node].test)]
    problems = []
    if len(vetoes) != 1 or vetoes[0].lineno > call.lineno or ast.unparse(parents[vetoes[0]].test) != (
            'selected is None or any((result[\'result\'] == \'fail\' for result in selected[\'constraint_results\']))'):
        problems.append("the hard-requirement veto, and nothing else, must drop the choice before assess_freshness")
    if {keyword.arg: ast.unparse(keyword.value) for keyword in call.value.keywords}.get("chosen") != "chosen":
        problems.append("assess_freshness must receive the choice that stands")
    later = [ast.unparse(parents[node].test) if isinstance(parents[node], ast.If) else "<no branch>" for node in drops if node.lineno > call.lineno]
    if later != ["freshness.withdraw"]:
        problems.append(f"after assess_freshness, only `if freshness.withdraw:` may drop the choice, not {later}")
    return problems


def test_build_report_keeps_no_expiry_or_deadline_logic_of_its_own():
    """build_report compares, orders and branches on no date: it hands the brief's quote lines, the deadline and the
    attestations' dates to the core and passes the result's three groups to derive_readiness (plan acceptance (5))."""
    source = inspect.getsource(reporting.build_report)
    assert {"assess_freshness", "attested_dates", "current_sources", "derive_readiness", "quote_lines", "lapsed_conditions"} <= CORE_FUNCTIONS
    assert "date" not in CORE_FUNCTIONS and "Decimal" not in CORE_FUNCTIONS
    assert freshness_logic(source) == []
    function = ast.parse(textwrap.dedent(source)).body[0]
    calls = {node.func.id: node for node in ast.walk(function) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
    assert {"assess_freshness", "attested_dates", "current_sources", "derive_readiness", "quote_lines"} <= calls.keys()
    assert not {"expired_quote_refs", "evidence_expiries"} & {node.id for node in ast.walk(function) if isinstance(node, ast.Name)}
    keywords = {keyword.arg: ast.unparse(keyword.value) for keyword in calls["derive_readiness"].keywords}
    assert {key: keywords[key] for key in ("withdrawal_reasons", "freshness_reasons", "freshness_notes")} == {
        "withdrawal_reasons": "freshness.withdrawals", "freshness_reasons": "freshness.conditions", "freshness_notes": "freshness.notes"}
    assert {keyword.arg for keyword in calls["assess_freshness"].keywords} >= {"valuation_date", "recorded_on", "deadline", "lines",
                                                                              "attested_through", "chosen", "excluded"}


def test_build_report_vetoes_a_failing_pick_before_the_freshness_rules_see_it():
    assert veto_then_core(inspect.getsource(reporting.build_report)) == []


#: The rules put back into build_report, each of which the checks must find.
FRESHNESS_MUTANTS = {
    "blanket veto": ("    if freshness.withdraw:\n", "    if expired_quote_refs(saved_brief, as_of) or freshness.withdraw:\n"),
    "deadline branch": ("    if freshness.withdraw:\n", "    if brief.deadline and as_of > brief.deadline or freshness.withdraw:\n"),
    "earliest date": ("    if freshness.withdraw:\n",
                      "    earliest = min(line.valid_until for line in lines if line.valid_until)\n    if freshness.withdraw:\n"),
    "attestation dates": ("attested_through=attested_dates(accepted_assessments)",
                          "attested_through=[receipt['valid_until'] for receipt in accepted_assessments if receipt['valid_until']]"),
    "verdict currency": ('if checked and not sources.admits(checked.get("basis_refs", [])):',
                         'if checked and set(checked.get("basis_refs", [])) & expired_quote_refs(saved_brief, as_of):'),
}


@pytest.mark.parametrize("mutant", sorted(FRESHNESS_MUTANTS))
def test_the_check_finds_each_freshness_rule_put_back_into_build_report(mutant):
    source = inspect.getsource(reporting.build_report)
    old, new = FRESHNESS_MUTANTS[mutant]
    assert source.count(old) == 1
    assert freshness_logic(source.replace(old, new)), mutant


def test_the_order_check_finds_round_1_s_order_and_a_second_drop():
    source = inspect.getsource(reporting.build_report)
    veto = ('    if selected is None or any(result["result"] == "fail" for result in selected["constraint_results"]):\n'
            '        chosen = None\n')
    withdraw = "    if freshness.withdraw:\n        chosen = None\n"
    assert source.count(veto) == source.count(withdraw) == 1
    # Round 1's order: one combined veto after the freshness call, which then sees the synthesis's raw pick.
    combined = source.replace(veto, "").replace(withdraw, '    if freshness.withdraw or selected is None or any(result["result"] == "fail" '
                                                         'for result in selected["constraint_results"]):\n        chosen = None\n')
    assert veto_then_core(combined)
    assert veto_then_core(source.replace(withdraw, withdraw + "    if insights['failed_option_ids']:\n        chosen = None\n"))
    assert veto_then_core(source.replace("chosen=chosen, chosen_label=", "chosen=selected and selected['option_id'], chosen_label="))
    assert veto_then_core(source.replace("    freshness = assess_freshness(", "    stale = None\n    freshness = assess_freshness(", 1)) == []
    assert veto_then_core("def build_report():\n    pass\n") == ["build_report calls assess_freshness 0 times at its top level"]


def test_the_publication_check_uses_the_report_s_own_validity():
    source = inspect.getsource(RuntimeDecisionReport._decision_rules)
    assert "freshness_reasons=lapsed_conditions(self.valuation_date, self.evidence_valid_through)" in source


# --- reports through the real build_report ------------------------------------------------------------------------------

def noon(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, 19, 0, tzinfo=timezone.utc)


def labels_brief(*, cobalt=("1600", "20"), deadline: str | None = None, budget: str | None = None, dune=None) -> dict:
    """At 12 months Amber totals USD 1600 and Cobalt USD 1840 unless ``cobalt`` sets its upfront and monthly amounts; with
    ``dune``, a third option Dune with those amounts. Every option must print 4-inch labels, and with ``budget`` cost at
    most that."""
    options = [golden_option("candidate_a", "Amber", upfront="1000", monthly="50"),
               golden_option("candidate_b", "Cobalt", upfront=cobalt[0], monthly=cobalt[1])]
    if dune:
        options.append(golden_option("candidate_c", "Dune", upfront=dune[0], monthly=dune[1]))
    brief = golden_brief("Replace the label printer", "Which printer should we buy?", "Print shipping labels in-house.", options,
                         horizon=12, budget=budget, requirements=[(FOUR_INCH, "Prints 4-inch labels")]).model_dump(mode="json")
    if deadline:
        # The dated requirement as the server adds it to a resolved brief (orchestration/controller.py resolved_brief).
        brief["deadline"] = deadline
        brief["hard_requirements"].append({"id": "requirement_server_deadline", "description": deadline_requirement_description(deadline),
                                           "origin": "user_supplied", "metric": "manual", "operator": "manual", "threshold": None})
    return brief


def lines_of(brief: dict, option_id: str, *, kinds=None) -> list[dict]:
    return [line for line in next(option for option in brief["options"] if option["id"] == option_id)["cost_components"]
            if kinds is None or line["kind"] in kinds]


def expire(brief: dict, option_id: str, *, kinds=None, until: str = "2026-11-01") -> dict:
    for line in lines_of(brief, option_id, kinds=kinds):
        line["quote_valid_until"] = until
    return brief


SPECS = {"candidate_a": "spec_amber", "candidate_b": "spec_cobalt", "candidate_c": "spec_dune"}


def publish(brief: dict, *, cobalt: str = "pass", published: date = VALUED, entered: date = VALUED, simulated: bool = False,
            attested_until: date | None = None) -> dict:
    """Amber and its rivals with their spec-sheet verdicts on 4-inch labels (Amber passes, each rival gives ``cobalt``); the
    owner attested every quote and Amber's manual requirements when the run started, each attestation valid through
    ``attested_until`` (no date by default); the synthesis and the audit pick Amber. The run starts on ``entered`` and the
    report is published on ``published``, each at noon in Phoenix unless it is given as an exact instant."""
    options = [option["id"] for option in brief["options"]]
    manual = [requirement["id"] for requirement in brief["hard_requirements"] if requirement["metric"] == "manual"]
    verdicts = [verdict("candidate_a", identity, "pass", "spec_amber") for identity in manual]
    verdicts += [verdict(option_id, FOUR_INCH, cobalt, SPECS[option_id]) for option_id in options if option_id != "candidate_a"]
    receipts = {("option_costs", option_id, None): "supported" for option_id in options}
    receipts.update({("requirement", "candidate_a", identity): "pass" for identity in manual})
    return publish_stub(brief, chosen="candidate_a", verdicts=verdicts, attest=receipts, extra_evidence=tuple(SPECS[option_id] for option_id in options),
                        created_at=entered if isinstance(entered, datetime) else noon(entered),
                        published_at=published if isinstance(published, datetime) else noon(published), simulated=simulated,
                        attest_valid_until=attested_until)


def markdown(report: dict) -> str:
    return render_saved_report(report, "markdown", title="Replace the label printer", sources=[])[0].decode().replace("\\", "")


def pdf(report: dict) -> str:
    content = render_saved_report(report, "pdf", title="Replace the label printer", sources=[])[0]
    return " ".join(" ".join(page.extract_text() for page in PdfReader(BytesIO(content)).pages).split())


VALIDITY = ("It is the earliest of its quotes' valid-through dates, the last day of the 30-day freshness window of any quote without one, its "
            "owner attestations' valid-through dates and its deadline; recheck them after this date.")


def test_a_ready_report_on_undated_quotes_holds_for_its_freshness_window():
    """Acceptance (2): rebuilt after the window, or a year later, the report is conditional and names the stale quotes."""
    ready = publish(labels_brief())
    assert ready["readiness"] == "ready_to_choose" and ready["evidence_valid_through"] == "2026-12-29"
    assert ready["algorithm_policy_version"] == reporting.ALGORITHM_POLICY_VERSION == "comparable_cost_choices_v5"
    assert f"Valid through: 2026-12-29. {VALIDITY}" in markdown(ready)
    assert publish(labels_brief(), published=date(2026, 12, 29))["readiness"] == "ready_to_choose"
    for later in (date(2026, 12, 30), date(2027, 11, 29)):
        report = publish(labels_brief(), published=later)
        assert report["readiness"] == "conditional" and report["recommendation"]["option_id"] == "candidate_a"
        stale = [reason for reason in report["readiness_reasons"] if "freshness window" in reason]
        assert [reason.split(":")[0] for reason in stale] == ["Amber", "Cobalt"]
        assert all(f"which ended on 2026-12-29, before this valuation date, {later}: it has no quote date, so its window started on "
                   "2026-11-29, when this run started. Confirm its prices are still current, or enter a dated quote." in reason for reason in stale)
        assert report["recommendation"]["conditions"][:2] == stale and report["largest_uncertainty"] == stale[0]
        assert stale[0] in markdown(report)


def test_a_dated_quote_holds_from_its_own_date_and_its_valid_through_date_wins():
    brief = labels_brief()
    for line in lines_of(brief, "candidate_a"):
        line["quote_date"] = "2026-11-10"
    for line in lines_of(brief, "candidate_b"):
        line.update(quote_date="2026-11-10", quote_valid_until="2027-03-01")
    assert publish(brief)["evidence_valid_through"] == "2026-12-10"
    report = publish(brief, published=date(2026, 12, 11))
    assert report["readiness"] == "conditional" and report["evidence_valid_through"] == "2026-12-10"
    assert [reason for reason in report["readiness_reasons"] if "freshness window" in reason] == [
        "Amber: the quote for upfront cost, Monthly recurring cost, installation cost and 2 more lines is past its 30-day freshness window, "
        "which ended on 2026-12-10, before this valuation date, 2026-12-11: it is dated 2026-11-10. Confirm its prices are still current, "
        "or enter a dated quote."]


def test_an_owner_attestation_s_valid_through_date_bounds_the_report_s_validity():
    """The undated quotes' window ends on 2026-12-29. Owner attestations valid through 2026-12-10 end the report's validity
    first; ones valid through 2027-01-31, or stating no date, leave it at the window's end. Attestations that lapsed on
    2026-11-20, before the valuation date, are not accepted, so their date bounds nothing and no reason names it."""
    for until, valid_through in ((date(2026, 12, 10), "2026-12-10"), (date(2027, 1, 31), "2026-12-29"), (None, "2026-12-29")):
        report = publish(labels_brief(), attested_until=until)
        assert {item["valid_until"] for item in report["evidence_assessments"]} == {until and until.isoformat()}
        assert (report["readiness"], report["evidence_valid_through"]) == ("ready_to_choose", valid_through), until
    lapsed = publish(labels_brief(), attested_until=date(2026, 11, 20))
    assert lapsed["evidence_assessments"] == [] and lapsed["recommendation"]["option_id"] == "candidate_a"
    assert (lapsed["readiness"], lapsed["evidence_valid_through"]) == ("conditional", "2026-12-29")
    assert not any(reason.startswith("An owner attestation was valid through") for reason in lapsed["readiness_reasons"]), lapsed["readiness_reasons"]


def test_the_window_and_the_valuation_date_follow_the_brief_s_timezone():
    """Phoenix is UTC-7. The run starts at 23:30 on 2026-11-29 there (06:30 UTC on 2026-11-30), so the undated quotes'
    window ends on 2026-12-29, its 30th day as Phoenix counts it: a report valued at 23:30 that day is still ready, and one
    valued half an hour later, on 2026-12-30 in Phoenix, names each stale quote with the day its window started."""
    started = datetime(2026, 11, 30, 6, 30, tzinfo=timezone.utc)
    late = publish(labels_brief(), entered=started, published=datetime(2026, 12, 30, 6, 30, tzinfo=timezone.utc))
    assert (late["valuation_date"], late["readiness"], late["evidence_valid_through"]) == ("2026-12-29", "ready_to_choose", "2026-12-29")
    lapsed = publish(labels_brief(), entered=started, published=datetime(2026, 12, 30, 7, 0, tzinfo=timezone.utc))
    assert (lapsed["valuation_date"], lapsed["readiness"], lapsed["evidence_valid_through"]) == ("2026-12-30", "conditional", "2026-12-29")
    stale = [reason for reason in lapsed["readiness_reasons"] if "freshness window" in reason]
    assert [reason.split(":")[0] for reason in stale] == ["Amber", "Cobalt"]
    assert all("which ended on 2026-12-29, before this valuation date, 2026-12-30: it has no quote date, so its window started on "
               "2026-11-29, when this run started." in reason for reason in stale), stale


@pytest.mark.parametrize(("offset", "readiness_value"), [(-1, "ready_to_choose"), (0, "ready_to_choose"), (1, "conditional")])
def test_a_deadline_is_checked_against_the_valuation_date_in_the_report_and_its_export(offset, readiness_value):
    """Acceptance (3): the valuation date one day before, on and one day after the deadline."""
    valued = date(2026, 12, 10) + timedelta(days=offset)
    report = publish(labels_brief(deadline="2026-12-10"), published=valued)
    passed = (f"Deadline passed: the decision deadline, 2026-12-10, is before this valuation date, {valued}. Confirm a new deadline, or "
              "that the choice can still be completed in time, in a follow-up.")
    assert report["readiness"] == readiness_value and report["evidence_valid_through"] == "2026-12-10"
    assert (report["readiness_reasons"][0] == passed) is (offset > 0)
    text = markdown(report)
    assert (passed in text) is (offset > 0) and f"Valid through: 2026-12-10. {VALIDITY}" in text
    assert ("That deadline passed before this valuation date" in report["tradeoff"]) is (offset > 0)
    assert "The saved 2026-12-10 deadline assessment is pass by owner attestation for Amber" in report["tradeoff"]
    if offset > 0:
        assert report["recommendation"]["conditions"][0] == passed and report["largest_uncertainty"] == passed
        assert report["tradeoff"].endswith(f" That deadline passed before this valuation date, {valued}.")


COBALT_ALL = "Cobalt: the quote for upfront cost, Monthly recurring cost, installation cost and 2 more lines expired on 2026-11-01, before this valuation date, 2026-11-29, so those amounts count as unknown"
COBALT_COST = "Essential dependency remains unverified: All applicable cost components for Cobalt must be supplied and current."


def test_an_expired_quote_on_an_excluded_rival_keeps_the_recommendation_and_is_named_last():
    """Acceptance (4) and the kit probe probe_f1_overreach.py. The note that it changes nothing never leads the report."""
    report = publish(expire(labels_brief(), "candidate_b"), cobalt="fail")
    note = f"{COBALT_ALL}; this does not change the recommendation of Amber, because Cobalt already fails a hard requirement."
    assert report["recommendation"]["option_id"] == "candidate_a" and report["readiness"] == "conditional"
    assert report["readiness_reasons"] == report["recommendation"]["conditions"] == [COBALT_COST, note]
    assert report["largest_uncertainty"] == COBALT_COST
    assert report["evidence_valid_through"] == "2026-11-01"


def publish_verdicts(brief: dict, verdicts, *, audit_verdicts=None, entered: date = VALUED) -> dict:
    """Amber and Cobalt with these synthesis verdicts on 4-inch labels, and the audit's own when given (otherwise the
    same); the owner attested both quotes and Amber's labels, and the synthesis and the audit pick Amber. The run started on
    ``entered`` and the report is valued on VALUED."""
    receipts = {("option_costs", "candidate_a", None): "supported", ("option_costs", "candidate_b", None): "supported",
                ("requirement", "candidate_a", FOUR_INCH): "pass"}
    return publish_stub(brief, chosen="candidate_a", verdicts=verdicts, audit_verdicts=audit_verdicts, attest=receipts,
                        extra_evidence=("spec_amber", "spec_cobalt"), created_at=noon(entered), published_at=noon(VALUED))


def test_a_rival_failure_that_rests_on_its_own_expired_quote_does_not_exclude_it():
    """An exclusion rests only on current sources. Cobalt (USD 1400 + 40 a month) fails 4-inch labels on a verdict that
    cites Cobalt's own quote, whose lines all expired: the verdict is dropped, Cobalt is not excluded, and its expiry
    withdraws Amber. The same verdict on Cobalt's current spec sheet excludes Cobalt, so its expiry is a note."""
    brief = expire(labels_brief(cobalt=("1400", "40")), "candidate_b")
    amber = verdict("candidate_a", FOUR_INCH, "pass", "spec_amber")
    own = publish_verdicts(deepcopy(brief), [amber, verdict("candidate_b", FOUR_INCH, "fail", "quote_candidate_b")])
    assert own["comparison"][1]["constraint_results"][0]["result"] == "unknown"
    assert own["decision_insights"]["failed_option_ids"] == []
    assert (own["recommendation"], own["readiness"]) == (None, "insufficient_evidence")
    assert own["readiness_reasons"][:2] == [
        f"{COBALT_ALL}; a current quote could still make Cobalt cheaper than Amber (its lowest possible total, USD 0.00, is below "
        "Amber's USD 1600.00), so the recommendation of Amber is withdrawn until a current quote is entered.", UNDEFENDED]
    spec = publish_verdicts(deepcopy(brief), [amber, verdict("candidate_b", FOUR_INCH, "fail", "spec_cobalt")])
    assert spec["decision_insights"]["failed_option_ids"] == ["candidate_b"]
    assert spec["recommendation"]["option_id"] == "candidate_a"
    assert spec["readiness_reasons"] == [COBALT_COST, f"{COBALT_ALL}; this does not change the recommendation of Amber, because Cobalt "
                                                      "already fails a hard requirement."]


def test_an_audit_verdict_resting_on_an_expired_quote_cannot_undo_a_rival_s_exclusion():
    """The synthesis fails Cobalt (USD 1400 + 40 a month) on its current spec sheet, and Cobalt's monthly quote expired.
    An audit pass that also cites that quote is dropped, so it disputes nothing: Cobalt stays excluded and its expiry is a
    note. The same audit pass on the spec sheet alone disputes the failure, so Cobalt is not excluded and, since it could
    still undercut Amber, its expiry withdraws the recommendation."""
    brief = expire(labels_brief(cobalt=("1400", "40")), "candidate_b", kinds={"recurring"})
    synthesis = [verdict("candidate_a", FOUR_INCH, "pass", "spec_amber"), verdict("candidate_b", FOUR_INCH, "fail", "spec_cobalt")]

    def audited(*references):
        audit = [synthesis[0], {**verdict("candidate_b", FOUR_INCH, "pass", "spec_cobalt"), "basis_refs": list(references)}]
        return publish_verdicts(deepcopy(brief), synthesis, audit_verdicts=audit)

    lapsed = audited("spec_cobalt", "quote_candidate_b")
    cobalt = lapsed["comparison"][1]["constraint_results"][0]
    assert (cobalt["result"], cobalt.get("disputed", False)) == ("fail", False)
    assert lapsed["decision_insights"]["failed_option_ids"] == ["candidate_b"] and lapsed["recommendation"]["option_id"] == "candidate_a"
    assert lapsed["readiness_reasons"][-1] == (
        "Cobalt: the quote for Monthly recurring cost expired on 2026-11-01, before this valuation date, 2026-11-29, so those amounts count "
        "as unknown; this does not change the recommendation of Amber, because Cobalt already fails a hard requirement.")
    current = audited("spec_cobalt")
    cobalt = current["comparison"][1]["constraint_results"][0]
    assert (cobalt["result"], cobalt.get("disputed", False)) == ("unknown", True)
    assert current["decision_insights"]["failed_option_ids"] == [] and current["recommendation"] is None
    assert current["readiness_reasons"][0].endswith(
        "(its lowest possible total, USD 1400.00, is below Amber's USD 1600.00), so the recommendation of Amber is withdrawn until a "
        "current quote is entered.")


def test_the_core_s_inputs_are_taken_on_the_valuation_date_not_the_day_the_run_started():
    """The run started on 2026-11-01 and the report is valued on 2026-11-29; Cobalt (USD 1400 + 40 a month) quoted until
    2026-11-15, current when the run started. On the valuation date Cobalt's lowest possible total leaves out its expired
    monthly price, so it could undercut Amber, which is withdrawn; and a failure of Cobalt's that cites Cobalt's own quote,
    which has expired by then, excludes nothing, so Cobalt's expiry withdraws Amber there too."""
    started = date(2026, 11, 1)
    report = publish(expire(labels_brief(cobalt=("1400", "40")), "candidate_b", kinds={"recurring"}, until="2026-11-15"), entered=started)
    assert (report["recommendation"], report["readiness"], report["evidence_valid_through"]) == (None, "insufficient_evidence", "2026-11-15")
    assert report["readiness_reasons"] == [
        "Cobalt: the quote for Monthly recurring cost expired on 2026-11-15, before this valuation date, 2026-11-29, so those amounts count as "
        "unknown; a current quote could still make Cobalt cheaper than Amber (its lowest possible total, USD 1400.00, is below Amber's "
        "USD 1600.00), so the recommendation of Amber is withdrawn until a current quote is entered.", UNDEFENDED]
    own = publish_verdicts(expire(labels_brief(cobalt=("1400", "40")), "candidate_b", until="2026-11-15"),
                           [verdict("candidate_a", FOUR_INCH, "pass", "spec_amber"), verdict("candidate_b", FOUR_INCH, "fail", "quote_candidate_b")],
                           entered=started)
    assert own["decision_insights"]["failed_option_ids"] == [] and own["recommendation"] is None
    assert own["readiness_reasons"][0] == (
        "Cobalt: the quote for upfront cost, Monthly recurring cost, installation cost and 2 more lines expired on 2026-11-15, before this "
        "valuation date, 2026-11-29, so those amounts count as unknown; a current quote could still make Cobalt cheaper than Amber (its "
        "lowest possible total, USD 0.00, is below Amber's USD 1600.00), so the recommendation of Amber is withdrawn until a current quote "
        "is entered.")


@pytest.mark.parametrize("option_id", ["candidate_a", "candidate_b"])
def test_an_expired_date_on_a_not_applicable_line_changes_nothing(option_id):
    plain = labels_brief()
    lines_of(plain, option_id, kinds={"maintenance"})[0]["status"] = "not_applicable"
    dated = deepcopy(plain)
    lines_of(dated, option_id, kinds={"maintenance"})[0].update(quote_valid_until="2026-11-01", quote_date="2026-01-01")
    first, second = publish(plain, cobalt="fail"), publish(dated, cobalt="fail")
    assert first["readiness"] == "ready_to_choose" and first["evidence_valid_through"] == "2026-12-29"
    assert decided(first) == decided(second)


def decided(report: dict) -> dict:
    """Every field but the owner receipts' target hashes, which bind the exact inputs."""
    return {**report, "evidence_assessments": [{key: value for key, value in item.items() if key != "target_hash"}
                                               for item in report["evidence_assessments"]]}


def test_an_expired_quote_on_the_recommendation_or_a_rival_that_could_undercut_it_withdraws_it_with_a_named_reason():
    report = publish(expire(labels_brief(), "candidate_a", kinds={"upfront"}))
    assert (report["recommendation"], report["readiness"]) == (None, "insufficient_evidence")
    assert report["readiness_reasons"] == [
        "Amber: the quote for upfront cost expired on 2026-11-01, before this valuation date, 2026-11-29, so those amounts count as unknown; "
        "the recommendation of Amber is withdrawn until a current quote is entered.", UNDEFENDED]
    assert report["largest_uncertainty"] == report["readiness_reasons"][0]
    withdrawn = publish(expire(labels_brief(cobalt=("1400", "40")), "candidate_b", kinds={"recurring"}))
    assert withdrawn["recommendation"] is None and withdrawn["readiness_reasons"] == [
        "Cobalt: the quote for Monthly recurring cost expired on 2026-11-01, before this valuation date, 2026-11-29, so those amounts count as "
        "unknown; a current quote could still make Cobalt cheaper than Amber (its lowest possible total, USD 1400.00, is below Amber's "
        "USD 1600.00), so the recommendation of Amber is withdrawn until a current quote is entered.", UNDEFENDED]
    # A rival that costs at least USD 1700 whatever it renews at cannot undercut the USD 1600 Amber: a note, named last.
    kept = publish(expire(labels_brief(cobalt=("1700", "20")), "candidate_b", kinds={"recurring"}))
    note = ("Cobalt: the quote for Monthly recurring cost expired on 2026-11-01, before this valuation date, 2026-11-29, so those amounts "
            "count as unknown; even Cobalt's lowest possible total, USD 1700.00, is not below Amber's USD 1600.00, so a current quote cannot "
            "undercut the recommendation of Amber.")
    assert kept["recommendation"]["option_id"] == "candidate_a" and kept["readiness_reasons"] == [COBALT_COST, note]
    assert kept["largest_uncertainty"] == COBALT_COST
    # An expired discount on the rival leaves its total without a lower limit: it could undercut the recommendation.
    discounted = labels_brief(cobalt=("1700", "20"))
    lines_of(discounted, "candidate_b", kinds={"upfront"})[0].update(kind="discount", amount="100", label="Rebate", quote_valid_until="2026-11-01")
    assert publish(discounted)["readiness_reasons"][0].endswith(
        "(its lowest possible total is unknown), so the recommendation of Amber is withdrawn until a current quote is entered.")


def with_open_rebate(brief: dict, option_id: str) -> dict:
    """Add to the option a loyalty rebate whose amount is not quoted yet: its total is then incomplete, but a rebate can only
    lower it, so its highest possible total is its current lines' total."""
    option = next(option for option in brief["options"] if option["id"] == option_id)
    option["cost_components"].append({**option["cost_components"][0], "id": f"cost_{option_id}_rebate", "label": "Loyalty rebate",
                                      "kind": "discount", "amount": None, "unknown_reason": "Not quoted yet"})
    return brief


def test_cost_reach_gives_the_recommendation_s_highest_and_each_option_s_lowest_possible_total():
    """build_report hands the core cost_reach's values (prior-audit-recheck-a-7): the recommended option's total or, when it
    is incomplete, its highest possible total (None while an open charge could raise it), and each compared option's
    lowest possible total (None while an open rebate could lower it)."""
    def reach(saved, chosen, rows=None):
        brief = DraftBrief.model_validate(saved)
        comparisons = rows if rows is not None else reporting.comparison_data(brief, as_of=VALUED)[0]
        return reporting.cost_reach(brief, comparisons, chosen, VALUED)

    # Cobalt's lowest possible total leaves out its expired monthly price: USD 1400.
    expired_rival = expire(labels_brief(cobalt=("1400", "40")), "candidate_b", kinds={"recurring"})
    assert reach(expired_rival, "candidate_a") == {"chosen_high": Decimal("1600.00"),
                                                   "lowest": {"candidate_a": Decimal("1600.00"), "candidate_b": Decimal("1400.00")}}
    # No recommendation, or one without a comparison row, bounds nothing.
    assert reach(expired_rival, None) == reach(expired_rival, "candidate_z") == {"chosen_high": None, "lowest": {}}
    # Only the options with a comparison row are bounded.
    rows = [{"option_id": "candidate_a", "total": "1600.00"}]
    assert reach(expired_rival, "candidate_a", rows) == {"chosen_high": Decimal("1600.00"), "lowest": {"candidate_a": Decimal("1600.00")}}
    # Without a horizon nothing is bounded, whatever rows it is given.
    assert reach({**expired_rival, "horizon_months": None}, "candidate_a", rows) == {"chosen_high": None, "lowest": {}}
    # An incomplete recommendation: no upper limit while a charge is open, its current lines' total while only a rebate is.
    open_charge = labels_brief()
    lines_of(open_charge, "candidate_a", kinds={"maintenance"})[0].update(amount=None, unknown_reason="Not quoted")
    assert reach(open_charge, "candidate_a") == {"chosen_high": None,
                                                 "lowest": {"candidate_a": Decimal("1600.00"), "candidate_b": Decimal("1840.00")}}
    assert reach(with_open_rebate(labels_brief(cobalt=("1700", "20")), "candidate_a"), "candidate_a") == {
        "chosen_high": Decimal("1600.00"), "lowest": {"candidate_a": None, "candidate_b": Decimal("1940.00")}}


def test_a_rival_expiry_withdraws_a_recommendation_whose_own_total_is_incomplete():
    """Amber (USD 1000 upfront + USD 50 a month) is recommended with its maintenance amount unknown, so its total has no
    upper limit; Cobalt's current lines total USD 1700 and its monthly quote expired. A current quote could still make
    Cobalt cheaper than Amber, so the recommendation is withdrawn: cost_reach compares with Amber's highest possible
    total, not its known subtotal of USD 1600."""
    plain = labels_brief(cobalt=("1700", "20"))
    lines_of(plain, "candidate_a", kinds={"maintenance"})[0].update(amount=None, unknown_reason="Not quoted")
    base = publish(deepcopy(plain))
    assert base["recommendation"]["option_id"] == "candidate_a" and base["comparison"][0]["total"] is None
    report = publish(expire(plain, "candidate_b", kinds={"recurring"}))
    assert report["recommendation"] is None and report["readiness"] == "insufficient_evidence"
    assert report["readiness_reasons"][0].endswith(
        "(Amber's own total has no upper limit), so the recommendation of Amber is withdrawn until a current quote is entered.")


def test_a_rival_that_cannot_undercut_the_highest_possible_total_of_an_incomplete_recommendation_leaves_it_standing():
    """Amber (USD 1600) has a loyalty rebate whose amount is not quoted yet, so its total is incomplete but at most USD 1600.
    Cobalt's monthly quote expired. At USD 1700 upfront even Cobalt's lowest possible total is not below Amber's highest,
    so Amber stands and the expiry is a note, named last; at USD 1400 upfront Cobalt could still undercut Amber, which is
    withdrawn."""
    plain = with_open_rebate(labels_brief(cobalt=("1700", "20")), "candidate_a")
    base = publish(deepcopy(plain))
    assert base["recommendation"]["option_id"] == "candidate_a" and base["comparison"][0]["total"] is None
    report = publish(expire(plain, "candidate_b", kinds={"recurring"}))
    assert report["recommendation"]["option_id"] == "candidate_a", report["readiness_reasons"]
    assert report["readiness_reasons"][-1] == (
        "Cobalt: the quote for Monthly recurring cost expired on 2026-11-01, before this valuation date, 2026-11-29, so those amounts count "
        "as unknown; even Cobalt's lowest possible total, USD 1700.00, is not below Amber's USD 1600.00, so a current quote cannot "
        "undercut the recommendation of Amber.")
    cheaper = publish(expire(with_open_rebate(labels_brief(cobalt=("1400", "40")), "candidate_a"), "candidate_b", kinds={"recurring"}))
    assert (cheaper["recommendation"], cheaper["readiness"]) == (None, "insufficient_evidence")
    assert cheaper["readiness_reasons"][0].endswith(
        "(its lowest possible total, USD 1400.00, is below Amber's USD 1600.00), so the recommendation of Amber is withdrawn until a "
        "current quote is entered.")


# The review's cases: the synthesis picks Amber at USD 1600, which fails a USD 1500 budget, so the hard-requirement veto has
# already removed the pick and no expiry reason may describe a recommendation of Amber.

def test_a_vetoed_pick_is_no_recommendation_to_a_rival_s_expiry():
    """S1: Cobalt (USD 1000 + 20 a month) is under the budget, but its monthly quote expired."""
    report = publish(expire(labels_brief(cobalt=("1000", "20"), budget="1500"), "candidate_b", kinds={"recurring"}))
    assert [result["result"] for result in report["comparison"][0]["constraint_results"]] == ["fail", "pass"]
    assert (report["recommendation"], report["readiness"], report["evidence_valid_through"]) == (None, "insufficient_evidence", "2026-11-01")
    assert report["readiness_reasons"] == [UNDEFENDED, "Cobalt: the quote for Monthly recurring cost expired on 2026-11-01, before this valuation "
                                                       "date, 2026-11-29, so those amounts count as unknown."]
    assert report["largest_uncertainty"] == UNDEFENDED


def test_no_expiry_reason_speaks_of_a_recommendation_when_no_option_is_feasible():
    """S2: both options are over the budget, and Cobalt's monthly quote expired."""
    report = publish(expire(labels_brief(cobalt=("1600", "20"), budget="1500"), "candidate_b", kinds={"recurring"}))
    assert (report["recommendation"], report["readiness"]) == (None, "no_feasible_option")
    assert report["readiness_reasons"] == [INFEASIBLE, "Cobalt: the quote for Monthly recurring cost expired on 2026-11-01, before this valuation "
                                                       "date, 2026-11-29, so those amounts count as unknown."]


def test_the_expiry_of_a_pick_that_already_fails_withdraws_nothing():
    """S3: only Amber's maintenance quote expired; even Amber's lowest possible total is over the budget, and Cobalt passes
    everything. Nothing asks the owner to renew Amber's quote to restore a recommendation."""
    report = publish(expire(labels_brief(cobalt=("1000", "20"), budget="1500"), "candidate_a", kinds={"maintenance"}))
    assert (report["recommendation"], report["readiness"]) == (None, "insufficient_evidence")
    assert report["decision_insights"]["failed_option_ids"] == ["candidate_a"]
    assert report["readiness_reasons"] == [UNDEFENDED, "Amber: the quote for Monthly maintenance cost expired on 2026-11-01, before this valuation "
                                                       "date, 2026-11-29, so those amounts count as unknown."]
    assert not any("withdrawn" in reason for reason in report["readiness_reasons"])


def test_once_the_recommendation_is_withdrawn_no_other_expiry_describes_it():
    """S4: Amber's upfront quote expired, which withdraws it; Cobalt, which fails 4-inch labels, has every line expired."""
    report = publish(expire(expire(labels_brief(budget="2500"), "candidate_a", kinds={"upfront"}), "candidate_b"), cobalt="fail")
    assert (report["recommendation"], report["readiness"]) == (None, "insufficient_evidence")
    assert report["readiness_reasons"] == [
        "Amber: the quote for upfront cost expired on 2026-11-01, before this valuation date, 2026-11-29, so those amounts count as unknown; "
        "the recommendation of Amber is withdrawn until a current quote is entered.", UNDEFENDED, f"{COBALT_ALL}."]


def test_a_rival_that_cannot_undercut_is_named_last_and_plainly_once_another_withdraws_the_recommendation():
    """Three options: Cobalt (at least USD 1400) could undercut Amber's USD 1600, which withdraws it; Dune (at least USD 1700)
    cannot. Both monthly quotes expired."""
    brief = labels_brief(cobalt=("1400", "40"), dune=("1700", "20"))
    report = publish(expire(expire(brief, "candidate_b", kinds={"recurring"}), "candidate_c", kinds={"recurring"}))
    assert (report["recommendation"], report["readiness"]) == (None, "insufficient_evidence")
    assert report["readiness_reasons"] == [
        "Cobalt: the quote for Monthly recurring cost expired on 2026-11-01, before this valuation date, 2026-11-29, so those amounts count as "
        "unknown; a current quote could still make Cobalt cheaper than Amber (its lowest possible total, USD 1400.00, is below Amber's "
        "USD 1600.00), so the recommendation of Amber is withdrawn until a current quote is entered.", UNDEFENDED,
        "Dune: the quote for Monthly recurring cost expired on 2026-11-01, before this valuation date, 2026-11-29, so those amounts count as unknown."]


def test_a_simulated_report_names_the_same_lapses():
    report = publish(labels_brief(deadline="2026-11-20"), simulated=True)
    passed = ("Deadline passed: the decision deadline, 2026-11-20, is before this valuation date, 2026-11-29. Confirm a new deadline, or that "
              "the choice can still be completed in time, in a follow-up.")
    # Cobalt's label requirement is unassessed, so the simulation recommends nothing; the outcome leads, then the lapse.
    assert (report["readiness"], report["recommendation"], report["evidence_valid_through"]) == ("insufficient_evidence", None, "2026-11-20")
    assert report["readiness_reasons"] == [UNDEFENDED, passed]


def test_a_report_without_a_comparison_still_names_its_lapses_and_no_recommendation():
    """Without a comparison the synthesis's pick (Amber) is no recommendation either: Cobalt's expired quote is named
    plainly, never as a withdrawal of Amber."""
    brief = expire(labels_brief(deadline="2026-11-20"), "candidate_b", kinds={"recurring"})
    report = publish_stub(brief, chosen="candidate_a", evidence_prepared=False, status="failed")
    assert (report["comparison"], report["readiness"], report["recommendation"], report["evidence_valid_through"]) == ([], None, None, "2026-11-01")
    assert report["readiness_reasons"] == [
        "A common horizon, faithfully bounded saved evidence, or sufficient confirmed options is unavailable.",
        "Deadline passed: the decision deadline, 2026-11-20, is before this valuation date, 2026-11-29. Confirm a new deadline, or that the "
        "choice can still be completed in time, in a follow-up.",
        "Cobalt: the quote for Monthly recurring cost expired on 2026-11-01, before this valuation date, 2026-11-29, so those amounts count as unknown."]
    assert report["readiness_unavailable_reason"] == report["readiness_reasons"][0]


def test_a_simulated_tie_keeps_naming_its_lapses():
    brief = golden_brief("Replace the label printer", "Which printer should we buy?", "Print shipping labels in-house.",
                         [golden_option("candidate_a", "Amber", upfront="1000", monthly="50"),
                          golden_option("candidate_b", "Cobalt", upfront="1000", monthly="50")], horizon=12).model_dump(mode="json")
    brief["deadline"] = "2026-11-20"
    report = publish_stub(brief, chosen="candidate_a", simulated=True)
    assert report["decision_insights"]["tied_lowest_cost_option_ids"] == ["candidate_a", "candidate_b"]
    assert report["readiness_reasons"] == [
        "Multiple feasible options share the lowest comparable total. The simulation has no basis for choosing between them.",
        "Deadline passed: the decision deadline, 2026-11-20, is before this valuation date, 2026-11-29. Confirm a new deadline, or that the "
        "choice can still be completed in time, in a follow-up."]


def test_a_ready_report_cannot_be_published_past_its_validity():
    report = publish(labels_brief())
    body = {**deepcopy(report), "evidence_valid_through": "2026-11-28"}
    with pytest.raises(ValidationError, match="Ready decisions require evidence current"):
        RuntimeDecisionReport.model_validate(body, context={"publication": True})
    # Read as published: a saved report's own dates are never re-judged on reading (docs/adr/0012).
    assert RuntimeDecisionReport.model_validate(body).readiness == "ready_to_choose"
    conditional = {**deepcopy(publish(labels_brief(), published=date(2027, 11, 29))), "evidence_valid_through": None}
    with pytest.raises(ValidationError, match="Published readiness does not match the authoritative reducer"):
        # Without its lapsed validity, the reducer would have certified it ready.
        RuntimeDecisionReport.model_validate({**conditional, "readiness_reasons": ["x"]}, context={"publication": True})


def test_the_exports_say_where_a_report_s_validity_comes_from_and_keep_an_older_report_s_note():
    """A v5 report's note says what its date is the earliest of; a report published before v5 keeps the note it was
    published with (its date was only its earliest quote or attestation expiry), in Markdown and in the PDF."""
    report = publish(labels_brief())
    assert valuation_note(report) == f"Assessed as of 2026-11-29 (America/Phoenix). Valid through: 2026-12-29. {VALIDITY}"
    assert valuation_note(report) in markdown(report) and valuation_note(report) in pdf(report)
    older = {**report, "algorithm_policy_version": "comparable_cost_choices_v4"}
    note = "Assessed as of 2026-11-29 (America/Phoenix). Earliest evidence expiry: 2026-12-29. Recheck dated evidence after this date."
    assert valuation_note(older) == note and note in markdown(older) and note in pdf(older)
    assert valuation_note({**report, "evidence_valid_through": None}) == "Assessed as of 2026-11-29 (America/Phoenix)."


# --- through the API -------------------------------------------------------------------------------------------------

def test_a_quote_date_round_trips_through_the_draft_and_into_the_run(client, application):
    """Acceptance (1), the API half; frontend/tests/live-workspace.test.tsx covers the editor."""
    meeting = create(client)
    draft = meeting["draft"]
    first = draft["options"][0]["cost_components"][0]
    first.update(quote_date="2026-12-01", quote_valid_until="2026-12-31")
    saved = client.patch(f"/api/meetings/{meeting['id']}/draft", json=command(expected_revision=1, brief=draft))
    assert saved.status_code == 200, saved.text
    read = client.get(f"/api/meetings/{meeting['id']}/draft").json()["brief"]
    assert read["options"][0]["cost_components"][0] == first
    # An undated line keeps no quote_date field, so a brief that dates nothing keeps its saved bytes.
    assert sum("quote_date" in line for option in read["options"] for line in option["cost_components"]) == 1
    inverted = deepcopy(read)
    inverted["options"][0]["cost_components"][0]["quote_valid_until"] = "2026-11-30"
    refused = client.patch(f"/api/meetings/{meeting['id']}/draft", json=command(expected_revision=2, brief=inverted))
    assert refused.status_code == 422 and refused.json()["error"]["code"] == "validation_error"
    meeting = client.get(f"/api/meetings/{meeting['id']}").json()
    started = client.post(f"/api/meetings/{meeting['id']}/runs", json=command(preflight_id=preflight(client, meeting)["id"],
                                                                                expected_draft_revision=meeting["draft_revision"]))
    assert started.status_code == 202, started.text
    drain(application.state.session_factory)
    snapshot = client.get(f"/api/runs/{started.json()['id']}/snapshot").json()
    line = snapshot["brief"]["options"][0]["cost_components"][0]
    assert (line["quote_date"], line["quote_valid_until"]) == ("2026-12-01", "2026-12-31")
    with application.state.session_factory() as session:
        passage = session.get(EvidenceRecord, line["source_ref"]).content["text"]
    assert {"quote_date": "2026-12-01", "quote_valid_until": "2026-12-31"}.items() <= next(
        fact["component"] for fact in json.loads(passage) if fact.get("component", {}).get("id") == line["id"]).items()


@pytest.mark.parametrize("status", ["included", "excluded", "not_applicable"])
def test_inverted_quote_dates_are_refused_only_on_a_line_whose_dates_are_read(status):
    line = {"id": "cost_line", "label": "Support", "kind": "maintenance", "amount": "10", "currency": "USD", "frequency": "monthly", "status": status,
            "source_ref": "quote_line", "quote_date": "2026-12-31", "quote_valid_until": "2026-12-01"}
    if status == "not_applicable":
        assert CostComponent.model_validate(line).quote_date == date(2026, 12, 31)
    else:
        with pytest.raises(ValidationError, match="A quote cannot be valid only until a day before its own date"):
            CostComponent.model_validate(line)


def test_an_attestation_never_expires_on_a_not_applicable_line():
    brief = labels_brief()
    line = lines_of(brief, "candidate_b", kinds={"maintenance"})[0]
    line.update(status="not_applicable", quote_valid_until="2026-01-01")
    assert assessment_expiry(brief, "option_costs", "candidate_b", [], None) is None
    assert assessment_expiry(brief, "requirement", "candidate_a", [line["source_ref"]], "2027-01-01") == "2027-01-01"
    line["status"] = "excluded"
    assert assessment_expiry(brief, "option_costs", "candidate_b", [], None) == "2026-01-01"


def test_the_run_view_stops_certifying_a_ready_report_once_its_freshness_window_has_passed(factory, monkeypatch, tmp_path):
    from round_robin.api import events

    brief = DraftBrief.model_validate(golden_brief("Replace the label printer", "Which printer should we buy?", "Print shipping labels in-house.",
                                                   [golden_option("candidate_a", "Amber", upfront="1000", monthly="50"),
                                                    golden_option("candidate_b", "Cobalt", upfront="1600", monthly="20")], horizon=12))
    meeting = run_live(factory, monkeypatch, panel_script(right="candidate_a", wrong="candidate_a", truth={}), brief=brief, suffix="freshness_view")
    attest_all(factory, tmp_path, meeting.run_id, truth={})
    with factory() as session:
        report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == meeting.run_id).order_by(ReportVersion.version.desc()).limit(1)).content
        created = session.get(Run, meeting.run_id).created_at
    assert report["readiness"] == "ready_to_choose"
    entered = created.replace(tzinfo=timezone.utc).astimezone(ZoneInfo("America/Phoenix")).date()
    assert report["evidence_valid_through"] == (entered + timedelta(days=30)).isoformat()
    # The run view's clock starts at the run's creation, never the wall clock: a run created just before midnight in
    # Phoenix would otherwise see its 30th day as its 31st.
    now = created.replace(tzinfo=timezone.utc)
    with api_client(factory, tmp_path) as client:
        for days, readiness_value in ((0, "ready_to_choose"), (30, "ready_to_choose"), (31, None)):
            monkeypatch.setattr(events, "utcnow", lambda days=days: now + timedelta(days=days))
            assert client.get(f"/api/runs/{meeting.run_id}").json()["readiness"] == readiness_value, days


# --- properties ------------------------------------------------------------------------------------------------------

DAYS = st.integers(min_value=-60, max_value=60).map(lambda offset: VALUED + timedelta(days=offset))
LABELS = {"option_a": "Amber", "option_b": "Cobalt", "option_c": "Dune"}


@st.composite
def plain_lines(draw):
    count = draw(st.integers(min_value=0, max_value=8))
    lines = []
    for index in range(count):
        option_id = draw(st.sampled_from(sorted(LABELS)))
        lines.append(QuoteLine(option_id, LABELS[option_id], f"Line {index}", f"quote_{index % 3}",
                               draw(st.sampled_from(["included", "excluded", "not_applicable"])), draw(st.none() | DAYS), draw(st.none() | DAYS)))
    return lines


def expiry_reasons(reasons, label: str) -> list[str]:
    return [reason for reason in reasons if reason.startswith(f"{label}: the quote for ") and " expired on " in reason]


@settings(max_examples=1500, deadline=None, derandomize=True)
@given(lines=plain_lines(), recorded=DAYS, deadline=st.none() | DAYS, attested=st.lists(DAYS, max_size=2),
       chosen=st.none() | st.sampled_from(["option_a", "option_b"]), excluded=st.sets(st.sampled_from(sorted(LABELS))),
       high=st.none() | st.integers(0, 3000).map(Decimal), lows=st.dictionaries(st.sampled_from(sorted(LABELS)),
                                                                              st.none() | st.integers(0, 3000).map(Decimal)))
def test_the_freshness_rules_hold_for_any_plain_values(lines, recorded, deadline, attested, chosen, excluded, high, lows):
    result = assess_freshness(valuation_date=VALUED, recorded_on=recorded, deadline=deadline, lines=lines, attested_through=attested,
                              chosen=chosen, chosen_label=LABELS.get(chosen), excluded=excluded, chosen_high=high, lowest=lows)
    applicable = [line for line in lines if line.status != "not_applicable"]
    ends = [line_valid_through(line, recorded_on=recorded) for line in applicable] + list(attested) + ([deadline] if deadline else [])
    assert result.valid_through == min(ends, default=None)
    # A reason exactly when the decision's validity has passed, and the published report's own check agrees.
    assert result.reasons == (*result.withdrawals, *result.conditions, *result.notes)
    assert bool(result.reasons) is (result.valid_through is not None and result.valid_through < VALUED)
    assert bool(lapsed_conditions(VALUED, result.valid_through)) is bool(result.reasons)
    # Not-applicable lines are never read.
    assert result == assess_freshness(valuation_date=VALUED, recorded_on=recorded, deadline=deadline, lines=applicable, attested_through=attested,
                                      chosen=chosen, chosen_label=LABELS.get(chosen), excluded=excluded, chosen_high=high, lowest=lows)
    # A pick that a supported result already fails is no recommendation. A withdrawal needs an expired line on the
    # recommendation, or on a rival outside the exclusions that could undercut it.
    standing = None if chosen in excluded else chosen
    lapsed_options = {line.option_id for line in applicable if expired(line, VALUED)}

    def undercuts(option_id):
        return option_id not in excluded and (lows.get(option_id) is None or high is None or lows[option_id] < high)

    withdrawing = {option_id for option_id in lapsed_options if standing and (option_id == standing or undercuts(option_id))}
    assert result.withdraw is bool(withdrawing)
    assert sorted(reason.split(":")[0] for reason in result.withdrawals) == sorted(LABELS[option_id] for option_id in withdrawing)
    noted = {option_id for option_id in lapsed_options - withdrawing if option_id in excluded or standing}
    assert sorted(reason.split(":")[0] for reason in result.notes) == sorted(LABELS[option_id] for option_id in noted)
    for option_id in lapsed_options - withdrawing - noted:
        assert standing is None and option_id not in excluded and len(expiry_reasons(result.conditions, LABELS[option_id])) == 1
    # A reason speaks of the recommendation only while it stands, or when it withdraws it.
    for reason in result.withdrawals:
        assert reason.endswith(f"the recommendation of {LABELS[standing]} is withdrawn until a current quote is entered.")
    for reason in (*result.conditions, *result.notes):
        if standing is None or result.withdraw:
            assert "recommendation" not in reason and (" expired on " not in reason or reason.endswith("so those amounts count as unknown."))
        else:
            assert set(re.findall(r"the recommendation of (\w+)", reason)) <= {LABELS[standing]}
    if standing and not result.withdraw:
        assert all(f"the recommendation of {LABELS[standing]}" in reason for reason in result.notes)
    if deadline_passed(deadline, VALUED):
        assert result.conditions[0].startswith("Deadline passed:")
    event(f"withdraw {result.withdraw}, conditions {min(len(result.conditions), 2)}, notes {min(len(result.notes), 2)}")


@settings(max_examples=300, deadline=None, derandomize=True)
@given(lines=plain_lines(), sources=st.sets(st.sampled_from(["quote_0", "quote_1", "quote_2", "spec_a", "calc_a"])),
       refs=st.lists(st.sampled_from(["quote_0", "quote_1", "quote_2", "spec_a", "calc_a"]), max_size=3))
def test_the_core_s_current_sources_are_the_set_arithmetic_build_report_used(lines, sources, refs):
    """reporting.py kept ``scoped_evidence.keys() - expired_refs`` and dropped an audit verdict whose basis met
    ``expired_refs``, the sources of the applicable saved lines whose valid-through day is before the valuation date;
    current_sources and admits must agree with both, for any saved sources and quote lines."""
    brief = {"options": [{"id": option_id, "label": LABELS[option_id], "cost_components": [
        {"label": line.label, "source_ref": line.source, "status": line.status, "quote_valid_until": line.valid_until and line.valid_until.isoformat()}
        for line in lines if line.option_id == option_id]} for option_id in LABELS]}
    expired_refs = {line["source_ref"] for option in brief["options"] for line in option["cost_components"]
                    if line["status"] != "not_applicable" and line["quote_valid_until"] and line["quote_valid_until"] < VALUED.isoformat()}
    assert expired_quote_refs(brief, VALUED) == expired_refs
    result = current_sources(dict.fromkeys(sources), quote_lines(brief), VALUED)
    assert result.current == sources - expired_refs and result.lapsed == expired_refs
    assert result.admits(refs) is (not expired_refs.intersection(refs))


@settings(max_examples=400, deadline=None, derandomize=True)
@given(status=st.sampled_from(["included", "excluded", "not_applicable"]), until=st.none() | DAYS, amount=st.none() | st.sampled_from(["0", "25"]),
       kind=st.sampled_from(["upfront", "recurring", "maintenance"]))
def test_the_core_s_expiry_agrees_with_the_calculator(status, until, amount, kind):
    """The calculator renews exactly the lines the core counts as expired (research/calculator.py open_costs), and prices
    an included one as unknown (lifecycle_total)."""
    component = CostComponent(id="cost_line", label="Line", kind=kind, amount=amount, currency="USD", status=status, source_ref="quote_line",
                              unknown_reason="Not supplied" if status == "included" and amount is None else None,
                              frequency="monthly" if kind != "upfront" else "once", quote_valid_until=until)
    option = Option(id="option_a", label="Amber", provenance="user_supplied", cost_components=[component])
    core = expired(quote(status=status, until=until), VALUED)
    assert any(entry.expiry is not None for entry in open_costs(option, 12, as_of=VALUED, currency="USD")) is core
    calculation = lifecycle_total(option, 12, "USD", calculation_id="calc_line", as_of=VALUED)
    assert any("quote expired" in reason.lower() for reason in calculation.missing_components) is (core and status == "included")
    event(f"{status}, expired {core}")


@st.composite
def offers_with_not_applicable_dates(draw):
    brief = labels_brief(cobalt=(draw(st.sampled_from(["1400", "1600", "1900"])), draw(st.sampled_from(["0", "20", "60"]))),
                         deadline=draw(st.none() | st.sampled_from(["2026-11-20", "2026-12-31"])))
    for option in brief["options"]:
        for line in option["cost_components"]:
            if line["kind"] != "upfront" and draw(st.booleans()):
                line["status"] = "not_applicable"
            if line["status"] == "included" and draw(st.integers(0, 4)) == 0:
                line["quote_valid_until"] = draw(st.sampled_from(["2026-11-01", "2026-12-31"]))
    dated = deepcopy(brief)
    for option in dated["options"]:
        for line in option["cost_components"]:
            if line["status"] == "not_applicable":
                line["quote_valid_until"] = draw(st.none() | st.sampled_from(["2026-01-01", "2026-11-28", "2027-01-01"]))
                if draw(st.booleans()):
                    line["quote_date"] = "2025-12-01"
    return brief, dated, draw(st.sampled_from(["pass", "fail"]))


@settings(max_examples=150, deadline=None, derandomize=True)
@given(case=offers_with_not_applicable_dates(), later=st.sampled_from([0, 40]))
def test_dates_on_not_applicable_lines_never_change_a_published_report(case, later):
    brief, dated, cobalt = case
    published = VALUED + timedelta(days=later)
    first, second = publish(brief, cobalt=cobalt, published=published), publish(dated, cobalt=cobalt, published=published)
    event(f"{first['readiness']}, recommended {bool(first['recommendation'])}")
    assert decided(first) == decided(second)


OUTCOMES = (UNAVAILABLE, INFEASIBLE, UNDEFENDED, "A common horizon, faithfully bounded saved evidence, or sufficient confirmed options is unavailable.",
            "Multiple feasible options share the lowest comparable total.")
WITHDRAWN = re.compile(r"the recommendation of (\w+) is withdrawn until a current quote is entered\.$")


@st.composite
def generated_reports(draw):
    """Two or three offers, a budget or none, a deadline or none, each rival passing or failing 4-inch labels, any pick
    (which may already fail a hard requirement), expired and not-applicable lines anywhere, simulated or live, now and
    then a run that stopped before its comparison, valued on the day the run started or 40 days later."""
    count = draw(st.sampled_from([2, 3]))
    options = [golden_option(option_id, name, upfront=draw(st.sampled_from(["600", "1000", "1600"])), monthly=draw(st.sampled_from(["0", "20", "50"])))
               for option_id, name in list({"candidate_a": "Amber", "candidate_b": "Cobalt", "candidate_c": "Dune"}.items())[:count]]
    brief = golden_brief("Replace the label printer", "Which printer?", "Print labels.", options, horizon=12,
                         budget=draw(st.sampled_from([None, "1500", "2500"])), requirements=[(FOUR_INCH, "Prints 4-inch labels")]).model_dump(mode="json")
    brief["deadline"] = draw(st.sampled_from([None, "2026-11-20", "2027-06-01"]))
    for option in brief["options"]:
        for line in option["cost_components"]:
            if line["kind"] != "upfront" and draw(st.integers(0, 5)) == 0:
                line["status"] = "not_applicable"
            if draw(st.integers(0, 3)) == 0:
                line["quote_valid_until"] = draw(st.sampled_from(["2026-11-01", "2026-12-31", "2027-06-01"]))
    identities = [option["id"] for option in brief["options"]]
    results = {identity: draw(st.sampled_from(["pass", "pass", "fail"])) for identity in identities}
    chosen = draw(st.sampled_from(identities))
    receipts = {("option_costs", identity, None): "supported" for identity in identities}
    receipts[("requirement", chosen, FOUR_INCH)] = results[chosen]
    # A run that stopped before its comparison has no report for its owner to attest.
    prepared = draw(st.integers(0, 7)) > 0
    return publish_stub(brief, chosen=chosen, verdicts=[verdict(identity, FOUR_INCH, result, SPECS[identity]) for identity, result in results.items()],
                        attest=receipts if prepared else None, extra_evidence=tuple(SPECS[identity] for identity in identities),
                        simulated=draw(st.booleans()), evidence_prepared=prepared, status="completed" if prepared else "failed",
                        created_at=noon(VALUED), published_at=noon(VALUED + timedelta(days=draw(st.sampled_from([0, 0, 40])))))


@settings(max_examples=500, deadline=None, derandomize=True)
@given(report=generated_reports())
def test_no_published_reason_describes_a_recommendation_the_report_does_not_make(report):
    """The review's invariant over whole reports: a reason speaks of "the recommendation of X" only when the report
    recommends X, or when it is the reason that withdrew X, which no failed requirement had already removed; withdrawals
    lead, the notes that an expiry cannot change the result come last, and a report with nothing recommended and nothing
    withdrawn leads with its outcome."""
    reasons = report["readiness_reasons"]
    recommended = (report["recommendation"] or {}).get("option_label")
    rows = {row["label"]: row for row in report["comparison"]}
    labels = {row["option_id"]: row["label"] for row in report["comparison"]}
    failed = {labels[identity] for identity in report["decision_insights"]["failed_option_ids"]}
    withdrawals = [reason for reason in reasons if WITHDRAWN.search(reason)]
    event(f"{report['readiness']}, recommended {bool(recommended)}, withdrawn {bool(withdrawals)}")
    for reason in reasons:
        for name in re.findall(r"the recommendation of (\w+)", reason):
            if recommended:
                assert name == recommended and not WITHDRAWN.search(reason), (reason, recommended)
            else:
                assert WITHDRAWN.search(reason) and WITHDRAWN.search(reason).group(1) == name and name in rows, reason
                assert not any(result["result"] == "fail" for result in rows[name]["constraint_results"]), (reason, rows[name])
    assert reasons[:len(withdrawals)] == withdrawals and report["largest_uncertainty"] == reasons[0]
    if withdrawals:
        assert (recommended, report["readiness"]) == (None, "insufficient_evidence") and reasons[len(withdrawals)] == UNDEFENDED
    elif recommended is None:
        assert reasons[0].startswith(OUTCOMES), reasons
    if report["readiness"] in {None, "no_feasible_option"} or recommended is None:
        assert all("the recommendation of" not in reason for reason in reasons if reason not in withdrawals), reasons
    # The notes, expiries that cannot change the result, come after every other reason. While a recommendation stands, or
    # once one is withdrawn, every other expiry is a note; with neither, an expiry on an option that a supported failure
    # excludes is one.
    expiries = [index for index, reason in enumerate(reasons) if reason not in withdrawals and re.match(r"\w+: the quote for .+ expired on ", reason)]
    notes = [index for index in expiries if recommended or withdrawals or reasons[index].split(":")[0] in failed]
    assert notes == list(range(len(reasons) - len(notes), len(reasons))), reasons
    for index in notes:
        name = reasons[index].split(":")[0]
        assert reasons[index].endswith(
            (f"cannot undercut the recommendation of {recommended}.", f"this does not change the recommendation of {recommended}, because {name} "
             "already fails a hard requirement.") if recommended else "so those amounts count as unknown."), reasons[index]


#: The cost profile of one generated offer: its total complete; a charge open or excluded (no upper limit); a rebate whose
#: amount is not quoted yet (no lower limit, but bounded above); an expired charge or rebate; or a mix of line shapes.
PROFILES = ("complete", "open charge", "excluded charge", "open rebate", "expired charge", "expired rebate", "mixed")
OFFERS = {"candidate_a": "Amber", "candidate_b": "Cobalt", "candidate_c": "Dune"}


@st.composite
def incomplete_offers(draw):
    """Two or three offers, each with one cost profile, a budget or none, and spec-sheet verdicts on 4-inch labels that pass
    or fail. The pick is more often complete or bounded above, a rival more often has an expired line, and the amounts make
    totals meet or cross often (Amber's usual total is USD 1600)."""
    identities = list(OFFERS)[:draw(st.sampled_from([2, 3]))]
    pick = draw(st.sampled_from(identities))
    options = []
    for identity in identities:
        option = golden_option(identity, OFFERS[identity], upfront=draw(st.sampled_from(["1000", "1400", "1600", "1700"])),
                               monthly=draw(st.sampled_from(["0", "20", "40", "50"])))
        lines = option["cost_components"]
        weights = (("complete",) * 3 + ("open rebate",) * 2 if identity == pick else ("expired charge", "expired rebate") * 2) + PROFILES
        profile = draw(st.sampled_from(weights))
        charge = lines[draw(st.integers(0, len(lines) - 1))]
        if profile == "open charge":
            charge.update(amount=None, unknown_reason="Not quoted yet")
        elif profile == "excluded charge":
            charge["status"] = "excluded"
        elif profile in {"open rebate", "expired rebate"}:
            lines.append({**lines[0], "id": f"cost_{identity}_rebate", "label": "Rebate", "kind": "discount",
                          **({"amount": None, "unknown_reason": "Not quoted yet"} if profile == "open rebate"
                             else {"amount": "100", "unknown_reason": None, "quote_valid_until": "2026-11-01"})})
        elif profile == "expired charge":
            charge["quote_valid_until"] = "2026-11-01"
        elif profile == "mixed":
            for line in lines:
                shape = draw(st.integers(0, 6))
                if shape == 0 and line["kind"] != "upfront":
                    line["status"] = "not_applicable"
                elif shape == 1:
                    line.update(amount=None, unknown_reason="Not quoted yet")
                elif shape == 2:
                    line["status"] = "excluded"
                if draw(st.integers(0, 3)) == 0:
                    line["quote_valid_until"] = draw(st.sampled_from(["2026-11-01", "2027-06-01"]))
        options.append(option)
    brief = golden_brief("Replace the label printer", "Which printer?", "Print labels.", options, horizon=12,
                         budget=draw(st.sampled_from([None, None, "1500", "2500"])), requirements=[(FOUR_INCH, "Prints 4-inch labels")]).model_dump(mode="json")
    results = {identity: draw(st.sampled_from(["pass", "pass", "pass", "fail"] if identity == pick else ["pass", "pass", "fail"]))
               for identity in identities}
    return brief, results, pick


@settings(max_examples=300, deadline=None, derandomize=True)
@given(case=incomplete_offers())
def test_an_expiry_withdraws_exactly_the_recommendations_it_could_change(case):
    """The decision itself over whole reports whose totals may be incomplete on any option, the pick included, against an
    oracle that never calls cost_reach or assess_freshness: the pick stands when it has a comparison row and no failed
    requirement, and an expired applicable line withdraws it exactly when the line is on the pick, or on a rival that no
    supported failure excludes and whose lowest possible total (research/calculator.py cost_bounds) is unknown or below
    the pick's total or, when that is incomplete, its highest possible total (unknown when an open charge could raise it)."""
    brief, results, pick = case
    receipts = {("option_costs", identity, None): "supported" for identity in results}
    receipts[("requirement", pick, FOUR_INCH)] = results[pick]
    report = publish_stub(brief, chosen=pick, verdicts=[verdict(identity, FOUR_INCH, result, SPECS[identity]) for identity, result in results.items()],
                          attest=receipts, extra_evidence=tuple(SPECS[identity] for identity in results), created_at=noon(VALUED),
                          published_at=noon(VALUED))
    parsed = {option.id: option for option in DraftBrief.model_validate(brief).options}
    rows = {row["option_id"]: row for row in report["comparison"]}
    failed = set(report["decision_insights"]["failed_option_ids"])
    standing = pick if pick in rows and pick not in failed and not any(item["result"] == "fail" for item in rows[pick]["constraint_results"]) else None
    lapsed = {option["id"] for option in brief["options"] for line in option["cost_components"]
              if line["status"] != "not_applicable" and line["quote_valid_until"] and line["quote_valid_until"] < VALUED.isoformat()}
    withdraw = False
    if standing:
        total = rows[standing]["total"]
        high = Decimal(total) if total is not None else cost_bounds(parsed[standing], "USD", 12, as_of=VALUED).upper
        for identity in lapsed:
            low = cost_bounds(parsed[identity], "USD", 12, as_of=VALUED).lower
            withdraw = withdraw or identity == standing or identity not in failed and (low is None or high is None or low < high)
    event(f"standing {bool(standing)}, incomplete pick {bool(standing) and rows[standing]['total'] is None}, withdrawn {withdraw}")
    if withdraw:
        assert (report["recommendation"], report["readiness"]) == (None, "insufficient_evidence"), report["readiness_reasons"]
        assert report["readiness_reasons"][0].endswith("is withdrawn until a current quote is entered."), report["readiness_reasons"]
    else:
        assert (report["recommendation"] or {}).get("option_id") == standing, (report["readiness_reasons"], standing, lapsed, failed)
