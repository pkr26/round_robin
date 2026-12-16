"""calculation-readiness-4: an incomplete quote fails a cost limit when even its lowest possible total breaks it.

The live editor starts every option with five blank cost lines, so incomplete quotes are the normal state. Every amount
is a nonnegative decimal and only a discount subtracts, so an open charge can only raise a total: the current priced
lines already bound it from below. research/calculator.py ``cost_bounds`` computes that bound once.
orchestration/reporting.py ``comparison_data`` fails an at-most or exact cost limit on it, with the calculation as basis,
and reports/questions.py ranks its requests and states "Even its lowest possible total" from the same bound. An unknown,
excluded or expired discount line (of nonzero quantity) removes the lower limit, so the result stays unknown, and so does
a subtotal under the cap.

Offers start as the live editor seeds them (frontend/app/live-workspace.tsx:36-45 ``option``, :359-361 ``editCost`` and
:365-369 ``setBudget``), as the audit's probe probes/audit/verify/calculation-readiness-4/probe_verify.py built them.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timezone
from decimal import Decimal
import json
from types import SimpleNamespace

from hypothesis import assume, event, given, settings, strategies as st
import pytest

from round_robin.orchestration.controller import resolved_brief
from round_robin.orchestration.reporting import UNASSESSED_REASON, build_report, comparison_data
from round_robin.reports.insights import decision_insights
from round_robin.reports.questions import rank_question_worklist
from round_robin.research.calculator import (STANDARD_COST_KINDS, CalculationError, CostBounds, cost_bounds, cost_interval,
                                             lifecycle_total)
from round_robin.schemas.briefs import DraftBrief, Option

AS_OF = date(2026, 11, 29)
PUBLISHED = datetime(2026, 11, 29, 18, 0, tzinfo=timezone.utc)
PAST, FUTURE = date(2026, 1, 31), date(2027, 6, 30)
OLD_REASON = "simulation cannot establish it"
EDITOR_LINES = (("upfront", "upfront cost", "once"), ("recurring", "Monthly recurring cost", "monthly"),
                ("installation", "installation cost", "once"), ("maintenance", "Monthly maintenance cost", "monthly"),
                ("tax_delivery", "Tax and delivery cost", "once"))


# --- briefs as the live editor writes them ----------------------------------------------------------------------------

def line(option_id: str, kind: str, amount: str | None = None, *, label: str | None = None, frequency: str = "once",
         status: str = "included", quantity: str = "1", valid_until: date | None = None, source: str | None = None) -> dict:
    return {"id": f"cost_{option_id}_{kind}", "label": label or f"{kind} cost", "kind": kind, "amount": amount, "currency": "USD",
            "quantity": quantity, "frequency": frequency, "status": status,
            "unknown_reason": "Amount not supplied" if status == "included" and amount is None else None,
            "source_ref": source or f"quote_{option_id}", "unit": "item",
            "quote_valid_until": valid_until.isoformat() if valid_until else None}


def editor_option(option_id: str, label: str, role: str = "candidate", **amounts: str) -> dict:
    """An option as the live editor seeds it: five standard lines, blank unless an amount is typed."""
    return {"id": option_id, "label": label, "role": role, "provenance": "user_supplied", "consequences": [],
            "cost_components": [line(option_id, kind, amounts.get(kind), label=label_text, frequency=frequency)
                                for kind, label_text, frequency in EDITOR_LINES]}


def editor_brief(options: list[dict], *, budget: str | None = "3000", horizon: int = 24, requirements=()) -> dict:
    hard = [{"id": "requirement_budget", "description": "Total cost within the supplied budget", "origin": "user_supplied",
             "metric": "total_cost", "operator": "lte", "threshold": budget}] if budget else []
    hard += list(requirements)
    return DraftBrief.model_validate({
        "schema_version": "1.0", "revision": 1, "title": "Replace the label printer", "question": "Which offer?", "background": "",
        "goal": "Pick one", "currency": "USD", "budget": budget, "deadline": None, "timezone": "America/Phoenix", "location": "",
        "horizon_months": horizon, "options": options, "hard_requirements": hard, "preferences": [], "user_facts": [],
        "selected_attachment_ids": [], "public_research_terms": []}).model_dump(mode="json")


def two_offers(**extra: str) -> list[dict]:
    return [editor_option("candidate_a", "Amber Supply", upfront="5000", **extra),
            editor_option("candidate_b", "Cobalt Systems", upfront="5000", **extra)]


def model(option: dict) -> Option:
    return Option.model_validate(option)


def rows(brief: dict) -> dict:
    found, _ = comparison_data(DraftBrief.model_validate(brief), as_of=AS_OF)
    return {row["option_id"]: row for row in found}


def verdict(row: dict, requirement_id: str = "requirement_budget") -> dict:
    return next(item for item in row["constraint_results"] if item["requirement_id"] == requirement_id)


def publish(snapshot: dict, *, chosen: str | None, mode: str = "live") -> dict:
    """Publish through the real build_report from stand-ins for saved steps, as the audit's probe did."""
    brief, _ = resolved_brief(deepcopy(snapshot))
    simulated = mode == "simulated"
    run = SimpleNamespace(id="run_probe", owner_id="owner_probe", meeting_id="meeting_probe", input_snapshot=deepcopy(snapshot),
                          created_at=PUBLISHED, event_sequence=0,
                          configuration={"mode": mode, "resolved_brief": brief, "evidence_prepared": True})
    references = sorted({part["source_ref"] for option in brief["options"] for part in option["cost_components"]})
    evidence = [{"id": reference, "verification_status": "user_supplied", "sha256": format(index + 1, "x").rjust(64, "a")}
                for index, reference in enumerate(references)]
    output = {"summary": f"Recommend {chosen}.", "recommendation_option_id": chosen, "constraints": [], "audit_passed": True,
              "critical_defects": [], "dissent": []}
    steps = [SimpleNamespace(id=identity, status="succeeded", stage=stage, provider=provider, error_code=None,
                             result_json={"output": deepcopy(output)})
             for identity, stage, provider in (("proposal_one", "proposal", "openai"), ("proposal_two", "proposal", "google"),
                                               ("proposal_three", "proposal", "anthropic"), ("synthesis_one", "synthesis", "openai"),
                                               ("audit_one", "audit", "anthropic"))]
    usage = {"simulated": simulated, "status": "reported", "actual_cost": "0" if simulated else "0.10",
             "conservative_exposure_usd": "0" if simulated else "0.10", "unknown_operation_ids": [], "request_count": 5}
    return build_report(run, steps, status="completed", stop_reason="protocol_complete", report_id="report_probe", version=1,
                        usage=usage, evidence=evidence, published_at=PUBLISHED)


def recommended(report: dict) -> str | None:
    return (report.get("recommendation") or {}).get("option_id")


# --- research/calculator.py cost_bounds ------------------------------------------------------------------------------

def bounds_of(*lines: dict, horizon: int = 24, as_of: date = AS_OF) -> CostBounds:
    option = {"id": "option_x", "label": "Offer", "role": "candidate", "provenance": "user_supplied", "consequences": [],
              "cost_components": list(lines)}
    return cost_bounds(model(option), "USD", horizon, as_of=as_of)


def standard(option_id: str = "option_x", **amounts: str) -> list[dict]:
    """The five standard lines, each known (amounts given) or blank."""
    return [line(option_id, kind, amounts.get(kind), frequency=frequency) for kind, _, frequency in EDITOR_LINES]


def test_the_editor_default_with_a_typed_upfront_price_is_bounded_below_by_that_price():
    bounds = cost_bounds(model(editor_option("candidate_a", "Amber Supply", upfront="5000")), "USD", 24, as_of=AS_OF)
    assert (bounds.subtotal, bounds.lower, bounds.upper, bounds.exact) == (Decimal("5000.00"), Decimal("5000.00"), None, True)
    assert [entry.direction for entry in bounds.open] == [1, 1, 1, 1]
    assert [entry.units for entry in bounds.open] == [Decimal(24), 1, Decimal(24), 1]


def test_a_complete_quote_is_bounded_on_both_sides_by_its_total():
    bounds = bounds_of(*standard(upfront="1000", recurring="50", installation="0", maintenance="0", tax_delivery="0"), horizon=12)
    assert bounds.lower == bounds.upper == bounds.subtotal == Decimal("1600.00") and not bounds.open


def test_a_known_current_discount_lowers_the_bound_by_its_amount():
    known = standard(upfront="5000") + [line("option_x", "discount", "2500", label="Trade-in credit")]
    assert bounds_of(*known).lower == Decimal("2500.00")


@pytest.mark.parametrize("discount", [
    line("option_x", "discount", None, label="Trade-in credit"),
    line("option_x", "discount", None, label="Trade-in credit", status="excluded"),
    line("option_x", "discount", "100", label="Trade-in credit", valid_until=PAST),
], ids=["unknown", "excluded", "expired"])
def test_an_open_unknown_excluded_or_expired_discount_leaves_no_lower_limit(discount):
    complete = standard(upfront="5000", recurring="0", installation="0", maintenance="0", tax_delivery="0")
    bounds = bounds_of(*complete, discount)
    assert bounds.subtotal == Decimal("5000.00") and bounds.lower is None
    # Only the discount is open, and it can only lower the total.
    assert bounds.upper == Decimal("5000.00")


def test_an_expired_date_on_a_not_applicable_discount_opens_nothing():
    """A not-applicable line is left out of every total, so its dates are never read and the complete total stays exact
    (prior-audit-recheck-a-7; docs/adr/0018). Until x-prior-audit-recheck-a-1 the renewal of such a line was open."""
    complete = standard(upfront="5000", recurring="0", installation="0", maintenance="0", tax_delivery="0")
    bounds = bounds_of(*complete, line("option_x", "discount", None, label="Trade-in credit", status="not_applicable", valid_until=PAST))
    assert (bounds.subtotal, bounds.lower, bounds.upper, bounds.open) == (Decimal("5000.00"), Decimal("5000.00"), Decimal("5000.00"), ())


def test_a_discount_with_zero_quantity_cannot_move_the_total():
    bounds = bounds_of(*standard(upfront="5000"), line("option_x", "discount", None, label="Unused credit", quantity="0"))
    assert bounds.lower == Decimal("5000.00")


def test_an_expired_charge_counts_only_through_its_renewal():
    renewed = bounds_of(line("option_x", "upfront", "5000", valid_until=PAST), *standard(recurring="0", installation="0",
                                                                                       maintenance="0", tax_delivery="0")[1:])
    assert renewed.subtotal == Decimal("0.00") and renewed.lower == Decimal("0.00") and renewed.upper is None
    assert renewed.open[-1].expiry == PAST and renewed.open[-1].direction == 1 and renewed.open[-1].units == 1


def test_a_renewal_of_charges_and_discounts_together_can_move_the_total_either_way():
    complete = standard(upfront="5000", recurring="0", installation="0", maintenance="0", tax_delivery="0")
    mixed = [dict(line("option_x", "other", "300", label="Support", valid_until=PAST, source="quote_old"), id="cost_support"),
             dict(line("option_x", "discount", "100", label="Rebate", valid_until=PAST, source="quote_old"), id="cost_rebate")]
    bounds = bounds_of(*complete, *mixed)
    assert bounds.open[-1].direction is None and bounds.open[-1].units is None
    assert (bounds.lower, bounds.upper) == (None, None)


def test_a_missing_charge_category_or_no_included_line_leaves_no_upper_limit():
    assert bounds_of(line("option_x", "upfront", "5000")).upper is None
    nothing = [line("option_x", kind, None, status="not_applicable", frequency=frequency) for kind, _, frequency in EDITOR_LINES]
    assert (bounds_of(*nothing).lower, bounds_of(*nothing).upper) == (Decimal("0.00"), None)


def test_lines_that_cannot_be_totalled_have_no_bounds():
    euro = dict(line("option_x", "installation", "10"), currency="EUR")
    mixed = bounds_of(*standard(upfront="5000")[:2], euro)
    too_much_credit = bounds_of(*standard(upfront="100"), line("option_x", "discount", "500", label="Credit"))
    for bounds in (mixed, too_much_credit):
        assert isinstance(bounds, CostBounds) and (bounds.subtotal, bounds.exact, bounds.lower, bounds.upper) == (None, False, None, None)


def test_quote_freshness_needs_a_calendar_date():
    with pytest.raises(CalculationError, match="explicit calendar date"):
        bounds_of(*standard(upfront="5000"), as_of=PUBLISHED)


def test_the_interval_arithmetic_caps_a_charge_only_when_asked():
    moves = [(1, Decimal(2)), (0, Decimal(5))]
    assert cost_interval(Decimal(10), moves) == (Decimal(10), None)
    assert cost_interval(Decimal(10), moves, charge_limit=Decimal(100)) == (Decimal(10), Decimal(210))
    assert cost_interval(Decimal(10), [(-1, Decimal(1))], charge_limit=Decimal(100)) == (None, Decimal(10))
    assert cost_interval(None, moves) == (None, None)


# --- orchestration/reporting.py comparison_data ----------------------------------------------------------------------

def test_two_offers_priced_above_the_budget_both_fail_it_with_the_calculation_as_basis():
    """Acceptance (1): two candidates with USD 5000 upfront and blank lines against a USD 3000 at-most budget."""
    found = rows(editor_brief(two_offers()))
    for row in found.values():
        result = verdict(row)
        assert row["total"] is None and row["known_subtotal"] == "5000.00"
        assert result["result"] == "fail" and result["basis_refs"] == [row["calculation_id"]]
        assert result["method"] == "deterministic_calculation"
        assert result["reason"].startswith("Even the lowest possible 24-month cost, 5000.00 USD, exceeds the limit of 3000 USD")


@pytest.mark.parametrize("operator,threshold,expected", [
    ("lte", "4999.99", "fail"), ("lte", "5000", "unknown"), ("lte", "5000.01", "unknown"),
    ("eq", "4999.99", "fail"), ("eq", "5000", "unknown"), ("eq", "6000", "unknown"),
    ("gte", "6000", "unknown"), ("gte", "4000", "unknown"),
])
def test_only_a_lower_bound_above_an_at_most_or_exact_limit_fails(operator, threshold, expected):
    brief = editor_brief(two_offers(), budget=None, requirements=[{
        "id": "requirement_cost", "description": "Cost rule", "origin": "user_supplied", "metric": "total_cost",
        "operator": operator, "threshold": threshold}])
    result = verdict(rows(brief)["candidate_a"], "requirement_cost")
    assert result["result"] == expected
    assert result["basis_refs"] == ([rows(brief)["candidate_a"]["calculation_id"]] if expected == "fail" else [])
    if operator == "eq" and expected == "fail":
        assert "exceeds the required total of 4999.99 USD" in result["reason"]


@pytest.mark.parametrize("extra", [
    line("candidate_a", "discount", None, label="Trade-in credit"),
    line("candidate_a", "discount", None, label="Trade-in credit", status="excluded"),
    line("candidate_a", "discount", "250", label="Trade-in credit", valid_until=PAST),
], ids=["unknown-discount", "excluded-discount", "expired-discount"])
def test_an_open_or_expired_discount_keeps_the_result_unknown(extra):
    """Acceptance (2): with a discount still open, even a known subtotal of USD 5000 does not fail a USD 3000 budget."""
    option = editor_option("candidate_a", "Amber Supply", upfront="5000", recurring="0", installation="0", maintenance="0", tax_delivery="0")
    option["cost_components"].append(extra)
    row = rows(editor_brief([option, editor_option("candidate_b", "Cobalt Systems", upfront="100")]))["candidate_a"]
    assert row["total"] is None and Decimal(row["known_subtotal"]) > Decimal("3000")
    assert verdict(row)["result"] == "unknown" and verdict(row)["basis_refs"] == []


def test_an_expired_amount_never_counts_towards_the_lower_bound():
    """Acceptance (2): an expired line keeps the result unknown unless the current lines alone break the limit."""
    stale = editor_option("candidate_a", "Amber Supply", upfront="2000", installation="0", maintenance="0", tax_delivery="0", recurring="0")
    stale["cost_components"].append(dict(line("candidate_a", "other", "5000", label="Licence", valid_until=PAST), id="cost_licence"))
    row = rows(editor_brief([stale, editor_option("candidate_b", "Cobalt Systems", upfront="100")]))["candidate_a"]
    assert row["known_subtotal"] == "7000.00" and verdict(row)["result"] == "unknown"
    current = deepcopy(stale)
    current["cost_components"][0]["amount"] = "4000"
    row = rows(editor_brief([current, editor_option("candidate_b", "Cobalt Systems", upfront="100")]))["candidate_a"]
    assert verdict(row)["result"] == "fail" and "4000.00 USD" in verdict(row)["reason"]


def test_every_cost_limit_on_a_quote_is_checked_against_the_same_bound():
    limits = [{"id": f"requirement_cost_{operator}", "description": f"Cost {operator}", "origin": "user_supplied",
               "metric": "total_cost", "operator": operator, "threshold": threshold}
              for operator, threshold in (("lte", "4000"), ("eq", "4500"), ("gte", "100"))]
    row = rows(editor_brief(two_offers(), requirements=limits))["candidate_a"]
    assert {item["requirement_id"]: item["result"] for item in row["constraint_results"]} == {
        "requirement_budget": "fail", "requirement_cost_lte": "fail", "requirement_cost_eq": "fail", "requirement_cost_gte": "unknown"}
    assert "exceeds the required total of 4500 USD" in verdict(row, "requirement_cost_eq")["reason"]


def test_a_known_subtotal_under_the_cap_with_open_lines_stays_unknown():
    """Acceptance (3)."""
    found = rows(editor_brief([editor_option("candidate_a", "Amber Supply", upfront="2999.99"),
                               editor_option("candidate_b", "Cobalt Systems", upfront="3000", recurring="0", installation="0",
                                             maintenance="0", tax_delivery="0")]))
    assert verdict(found["candidate_a"])["result"] == "unknown"
    assert verdict(found["candidate_a"])["reason"] == ("The 24-month total is incomplete, so this requirement is not settled until "
                                                       "its missing cost entries are confirmed.")
    # A complete quote keeps the exact check.
    assert verdict(found["candidate_b"])["result"] == "pass"
    assert verdict(found["candidate_b"])["reason"] == "Checked 24-month cost 3000.00 USD lte 3000 USD."


# --- published reports ---------------------------------------------------------------------------------------------

def test_two_offers_over_budget_publish_no_feasible_option_and_no_pick():
    """The audit's failure scenario: the live synthesis picks one of two offers that both provably break the budget."""
    report = publish(editor_brief(two_offers()), chosen="candidate_a")
    assert recommended(report) is None
    assert report["readiness"] == "no_feasible_option"
    assert report["decision_insights"]["failed_option_ids"] == ["candidate_a", "candidate_b"]
    assert report["decision_insights"]["cost_comparison_blocker"] == "all_options_failed"
    assert report["tradeoff"].startswith("No current quote can meet all hard requirements over 24 months.")


@pytest.mark.parametrize("status_quo,result,readiness", [
    ({"recurring": "200"}, "fail", "no_feasible_option"),
    ({kind: "0" for kind, _, _ in EDITOR_LINES}, "pass", "insufficient_evidence"),
    ({}, "unknown", "insufficient_evidence"),
], ids=["status-quo-over-budget", "status-quo-free", "status-quo-unpriced"])
def test_with_the_status_quo_the_over_budget_pick_is_not_published(status_quo, result, readiness):
    """Acceptance (1): the editor always keeps a status quo row. Over budget too (USD 200 a month for 24 months), every
    option fails; free, it passes and the over-budget pick is still withheld; unpriced, it stays open."""
    brief = editor_brief(two_offers() + [editor_option("status_quo", "Keep the current approach", "status_quo", **status_quo)])
    report = publish(brief, chosen="candidate_a")
    assert recommended(report) is None and report["readiness"] == readiness
    assert {"candidate_a", "candidate_b"} <= set(report["decision_insights"]["failed_option_ids"])
    assert {row["option_id"]: verdict(row)["result"] for row in report["comparison"]} == {
        "candidate_a": "fail", "candidate_b": "fail", "status_quo": result}
    if result == "pass":
        assert recommended(publish(brief, chosen="status_quo")) == "status_quo"


def test_a_failed_incomplete_offer_is_explained_as_a_price_not_as_missing_evidence():
    brief = editor_brief(two_offers() + [editor_option("status_quo", "Keep the current approach", "status_quo",
                                                       **{kind: "0" for kind, _, _ in EDITOR_LINES})])
    report = publish(brief, chosen="candidate_a")
    assert "Amber Supply’s current priced lines already total more than the USD 3000 ceiling over 24 months" in report["tradeoff"]
    assert "A revised 24-month total for Amber Supply that meets the USD 3000 ceiling" in report["what_would_change_answer"]


def test_the_lowest_possible_total_in_the_questions_is_the_bound_that_failed():
    report = publish(editor_brief(two_offers() + [editor_option("status_quo", "Keep the current approach", "status_quo")]),
                     chosen="candidate_a")
    texts = [item["affected_conclusion"] for item in report["next_evidence"]]
    for row in report["comparison"]:
        claimed = [text for text in texts if text.startswith(f"{row['label']} has a 24-month current subtotal")
                   and "Even its lowest possible total" in text]
        assert bool(claimed) == (verdict(row)["result"] == "fail"), row["option_id"]
        assert all("Even its lowest possible total of USD 5000.00 exceeds the limit of USD 3000.00." in text for text in claimed)


@pytest.mark.parametrize("mode", ["live", "simulated"])
def test_no_report_says_simulation_cannot_establish_a_requirement(mode):
    """Acceptance (4): the reason a requirement stays unassessed is the same, accurate text in both modes."""
    manual = {"id": "requirement_support", "description": "Next-day on-site support", "origin": "user_supplied",
              "metric": "manual", "operator": "manual", "threshold": None}
    brief = editor_brief([editor_option("candidate_a", "Amber Supply", upfront="1000"),
                          editor_option("candidate_b", "Cobalt Systems", upfront="1200", recurring="0", installation="0",
                                        maintenance="0", tax_delivery="0")], requirements=[manual])
    report = publish(brief, chosen="candidate_b", mode=mode)
    assert report["simulated"] is (mode == "simulated")
    assert OLD_REASON not in json.dumps(report)
    reasons = {verdict(row, "requirement_support")["reason"] for row in report["comparison"]}
    assert reasons == {UNASSESSED_REASON} and "simulat" not in UNASSESSED_REASON.lower()


def test_simulated_mode_recommends_the_only_option_left_within_budget():
    brief = editor_brief(two_offers() + [editor_option("status_quo", "Keep the current approach", "status_quo",
                                                       **{kind: "0" for kind, _, _ in EDITOR_LINES})])
    report = publish(brief, chosen="status_quo", mode="simulated")
    assert report["decision_insights"]["cost_frontier_option_ids"] == ["status_quo"]
    assert report["decision_insights"]["cost_comparison_blocker"] is None
    assert recommended(report) == "status_quo"


def test_the_real_live_pipeline_withholds_a_provably_over_budget_pick(factory, monkeypatch):
    """The finding's scenario through the real controller, worker and report builder with scripted live advisers."""
    from backend.tests.register.register_support import ref_for, run_live

    def script(provider, request, n):
        if request.stage == "intake":
            return None
        references = sorted({ref_for(request, option["id"]) for option in request.brief["options"]})
        return {"summary": f"{request.stage}: recommend Amber Supply.", "recommendation_option_id": "candidate_a",
                "reference_ids": references}

    meeting = run_live(factory, monkeypatch, script, brief=DraftBrief.model_validate(editor_brief(two_offers())), suffix="cr4")
    report = meeting.report
    assert report is not None and report["simulated"] is False
    assert {row["option_id"]: verdict(row)["result"] for row in report["comparison"]} == {"candidate_a": "fail", "candidate_b": "fail"}
    assert recommended(report) is None and report["readiness"] == "no_feasible_option"
    assert OLD_REASON not in json.dumps(report)


@pytest.fixture
def factory(tmp_path):
    from backend.tests.register.register_support import make_factory
    made = make_factory(tmp_path / "db")
    yield made
    made.kw["bind"].dispose()


# --- properties --------------------------------------------------------------------------------------------------------

KINDS = ("upfront", "installation", "recurring", "maintenance", "tax_delivery", "discount", "other")
AMOUNT_VALUES = ("0", "1", "19.99", "250", "1000", "4999.5", "12345.67")
AMOUNTS = st.sampled_from(AMOUNT_VALUES)


@st.composite
def offers(draw):
    """An option with any mix of known, unknown, excluded, not-applicable and expired lines. Two thirds start from the
    editor's five standard lines, and half of those have them priced and current, so a quote can be complete, or open
    only on its extra lines."""
    base = draw(st.sampled_from(["none", "standard", "priced standard"]))
    kinds = list(STANDARD_COST_KINDS) if base != "none" else []
    kinds += draw(st.lists(st.sampled_from(KINDS), max_size=4))
    lines = []
    for index, kind in enumerate(kinds):
        priced = base == "priced standard" and index < len(STANDARD_COST_KINDS)
        status = "included" if priced else draw(st.sampled_from(["included"] * 6 + ["excluded", "not_applicable"]))
        amount = draw(AMOUNTS) if priced else draw(st.sampled_from((None,) + AMOUNT_VALUES)) if status == "included" else None
        lines.append({"id": f"cost_{index}", "label": f"{kind} {index}", "kind": kind, "amount": amount, "currency": "USD",
                      "quantity": draw(st.sampled_from(["1", "1", "2", "0.5", "0"])),
                      "frequency": draw(st.sampled_from(["once", "monthly"])), "status": status,
                      "unknown_reason": "Amount not supplied" if status == "included" and amount is None else None,
                      "source_ref": draw(st.sampled_from(["quote_a", "quote_b"])), "unit": "item",
                      "quote_valid_until": None if priced else draw(st.sampled_from([None] * 4 + [PAST.isoformat(), FUTURE.isoformat()]))})
    return {"id": "option_x", "label": "Offer", "role": "candidate", "provenance": "user_supplied", "consequences": [],
            "cost_components": lines}


def settle(option: dict, draw_amount, *, lowest: bool) -> dict:
    """One way the owner can settle every open entry: renew each expired quote, price each unknown or excluded line, and
    state each missing standard charge. ``lowest`` prices every one of them at zero."""
    settled = deepcopy(option)
    for part in settled["cost_components"]:
        # A not-applicable line stays not applicable whatever its dates (prior-audit-recheck-a-7; docs/adr/0018).
        expired = (part["status"] != "not_applicable" and part["quote_valid_until"] is not None
                   and date.fromisoformat(part["quote_valid_until"]) < AS_OF)
        if expired or part["status"] == "excluded" or (part["status"] == "included" and part["amount"] is None):
            part.update(status="included", amount="0" if lowest else draw_amount(), unknown_reason=None, quote_valid_until=None)
    present = {part["kind"] for part in settled["cost_components"]}
    for kind in STANDARD_COST_KINDS:
        if kind not in present:
            settled["cost_components"].append({"id": f"cost_settled_{kind}", "label": kind, "kind": kind,
                                               "amount": "0" if lowest else draw_amount(), "currency": "USD", "quantity": "1",
                                               "frequency": "once", "status": "included", "unknown_reason": None,
                                               "source_ref": "quote_settled", "unit": "item", "quote_valid_until": None})
    if not any(part["status"] == "included" for part in settled["cost_components"]):
        settled["cost_components"].append({"id": "cost_settled_zero", "label": "Explicit zero", "kind": "upfront", "amount": "0",
                                           "currency": "USD", "quantity": "1", "frequency": "once", "status": "included",
                                           "unknown_reason": None, "source_ref": "quote_settled", "unit": "item",
                                           "quote_valid_until": None})
    return settled


def settled_total(option: dict, horizon: int) -> Decimal | None:
    try:
        calculation = lifecycle_total(model(option), horizon, "USD", calculation_id="calc_settled", as_of=AS_OF)
    except ValueError:
        return None
    assert calculation.output is not None, calculation.missing_components
    return Decimal(calculation.output)


@settings(max_examples=400, deadline=None, derandomize=True)
@given(option=offers(), horizon=st.sampled_from([1, 12, 24]), data=st.data())
def test_every_settlement_of_an_option_lies_within_its_bounds_and_the_lowest_reaches_the_lower_one(option, horizon, data):
    bounds = cost_bounds(model(option), "USD", horizon, as_of=AS_OF)
    event(f"lower {'bounded' if bounds.lower is not None else 'open'}, upper {'bounded' if bounds.upper is not None else 'open'}")
    # A settlement whose discounts exceed its charges cannot be totalled; it says nothing about the bounds.
    total = settled_total(settle(option, lambda: data.draw(AMOUNTS), lowest=False), horizon)
    if total is not None:
        assert bounds.lower is None or total >= bounds.lower
        assert bounds.upper is None or total <= bounds.upper
    if bounds.lower is not None:
        assert settled_total(settle(option, None, lowest=True), horizon) == bounds.lower


@settings(max_examples=300, deadline=None, derandomize=True)
@given(option=offers(), threshold=st.sampled_from(["0", "500", "1000", "2500", "5000"]), operator=st.sampled_from(["lte", "eq"]),
       data=st.data())
def test_a_cost_limit_fails_on_an_incomplete_quote_exactly_when_no_settlement_meets_it(option, threshold, operator, data):
    rival = editor_option("option_y", "Rival", upfront="100", recurring="0", installation="0", maintenance="0", tax_delivery="0")
    brief = editor_brief([option, rival], budget=None, requirements=[{
        "id": "requirement_cost", "description": "Cost rule", "origin": "user_supplied", "metric": "total_cost",
        "operator": operator, "threshold": threshold}])
    row = rows(brief)["option_x"]
    assume(row["known_subtotal"] is not None and row["total"] is None)
    result = verdict(row, "requirement_cost")["result"]
    event(f"{operator} {result}")
    assert result in {"fail", "unknown"}
    total = settled_total(settle(option, lambda: data.draw(AMOUNTS), lowest=False), 24)
    if result == "fail" and total is not None:
        assert total > Decimal(threshold)
    bounds = cost_bounds(model(option), "USD", 24, as_of=AS_OF)
    if bounds.lower is not None:
        # The lowest settlement exceeds the limit exactly when the quote's result is a failure.
        assert (result == "fail") == (settled_total(settle(option, None, lowest=True), 24) > Decimal(threshold))
    else:
        assert result == "unknown"


@settings(max_examples=200, deadline=None, derandomize=True)
@given(first=offers(), second=offers(), threshold=st.sampled_from(["500", "2500", "5000"]))
def test_the_questions_rank_with_the_same_lower_bound_as_the_verdict(first, second, threshold):
    second = {**second, "id": "option_y", "label": "Rival"}
    brief = DraftBrief.model_validate(editor_brief([first, second], budget=threshold))
    found, _ = comparison_data(brief, as_of=AS_OF)
    worklist = rank_question_worklist(brief, found, decision_insights(brief, found), as_of=AS_OF, chosen=None)
    for option in brief.options:
        bounds = cost_bounds(option, "USD", 24, as_of=AS_OF)
        assert worklist.quoted_cost_ranges[option.id][0] == (bounds.lower if bounds.lower is not None else Decimal(0))
