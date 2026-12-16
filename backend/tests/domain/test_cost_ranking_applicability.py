"""calculation-readiness-8: a requirement that does not apply to an option counts as met when costs are ranked
(IMPROVEMENT_PLAN 7.5 Phase 1 and 7.6 T6 (a); docs/adr/0017).

The plan's acceptance first: option A passes requirement R and R does not apply to option B. Both rank on one cost
frontier, the dearer one is marked dominated, and the report states that scope instead of a blocker, while its decisive
tradeoff, next action and questions compare the two offers. Then the rule's edges: which options the scope note names,
the former different_cost_basis (refused, never published), a simulated pick, and a report published under the old rule,
which still reads as published. Two Hypothesis properties close it: relabelling a supported pass as not applicable never
changes the cost ranking, and it changes a whole published report with manual requirements, open quote lines and an
optional cost limit only in that verdict, its receipt and the scope note.
"""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal
import json
from uuid import uuid4

from hypothesis import event, given, settings, strategies as st
from pydantic import ValidationError
import pytest
from sqlalchemy import select

from backend.tests.register.register_support import (api_client, attest_all, factory, golden_brief, golden_option,  # noqa: F401 - factory is a fixture
                                                     publish_stub, run_simulated)
from round_robin.database.models import ReportVersion
from round_robin.orchestration import reporting
from round_robin.reports import insights
from round_robin.reports.insights import applicability_note, comparable_cost_leaders, comparison_blocker_note, cost_comparison
from round_robin.schemas.briefs import DraftBrief
from round_robin.schemas.discussion import DecisionInsights

ONSITE = "requirement_onsite"
INSTALLER = "An on-site installer is available for set-up"
SCOPE = f"Cost ranking scope: “{INSTALLER}” does not apply to Cobalt hosted labels."


def installer_brief() -> dict:
    """At 12 months the on-site printer totals USD 1600 and the hosted service USD 1840 (equal at 20 months)."""
    return golden_brief("Replace the label printer", "Which label system should we adopt?", "Print shipping labels in-house.",
                        [golden_option("candidate_a", "Amber on-site printer", upfront="1000", monthly="50"),
                         golden_option("candidate_b", "Cobalt hosted labels", upfront="1600", monthly="20")],
                        horizon=12, requirements=[(ONSITE, INSTALLER)]).model_dump(mode="json")


def receipts(brief: dict, verdicts: dict) -> dict:
    """The owner's receipts: costs supported for every complete quote, and each (option, requirement) verdict given."""
    found = {("option_costs", option["id"], None): "supported" for option in brief["options"]
             if all(line["amount"] is not None or line["status"] != "included" for line in option["cost_components"])}
    found.update({("requirement", option_id, requirement_id): result for (option_id, requirement_id), result in verdicts.items()})
    return found


def row(identity: str, total: str | None, *results: tuple, missing=(), currency="USD", horizon=12) -> dict:
    return {"option_id": identity, "label": identity.replace("_", " ").title(), "total": total, "missing_components": list(missing),
            "currency": currency, "horizon_months": horizon,
            "constraint_results": [{"requirement_id": requirement, "result": result, "basis_refs": ["source_test"] if supported else [],
                                    "disputed": disputed} for requirement, result, supported, disputed in results]}


def met(requirement: str, result: str = "pass") -> tuple:
    return requirement, result, True, False


# --- the plan's acceptance -------------------------------------------------------------------------------------------

def test_an_option_a_requirement_does_not_apply_to_ranks_on_one_frontier_with_the_option_that_passes_it():
    ranking = cost_comparison({ONSITE}, [row("candidate_a", "1600.00", met(ONSITE)), row("candidate_b", "1840.00", met(ONSITE, "not_applicable"))])
    assert ranking == {"cost_frontier_option_ids": ["candidate_a"], "dominated_option_ids": ["candidate_b"], "unresolved_option_ids": [],
                       "failed_option_ids": [], "tied_lowest_cost_option_ids": [], "cost_comparison_blocker": None}
    cheaper = cost_comparison({ONSITE}, [row("candidate_a", "1600.00", met(ONSITE)), row("candidate_b", "1500.00", met(ONSITE, "not_applicable"))])
    assert (cheaper["cost_frontier_option_ids"], cheaper["dominated_option_ids"]) == (["candidate_b"], ["candidate_a"])
    tied = cost_comparison({ONSITE}, [row("candidate_a", "1600.00", met(ONSITE)), row("candidate_b", "1600.00", met(ONSITE, "not_applicable"))])
    assert tied["tied_lowest_cost_option_ids"] == ["candidate_a", "candidate_b"] and tied["cost_comparison_blocker"] is None


@pytest.mark.parametrize("chosen", ["candidate_a", "candidate_b"])
def test_the_report_ranks_both_offers_and_states_the_scope_instead_of_a_blocker(chosen):
    brief = installer_brief()
    report = publish_stub(brief, chosen=chosen, attest=receipts(brief, {("candidate_a", ONSITE): "pass", ("candidate_b", ONSITE): "not_applicable"}))
    ranking = report["decision_insights"]
    assert ranking["cost_comparison_blocker"] is None
    assert (ranking["cost_frontier_option_ids"], ranking["dominated_option_ids"]) == (["candidate_a"], ["candidate_b"])
    assert report["main_reasons"][1] == (SCOPE + " A requirement that does not apply to an option counts as met for the cost ranking, "
                                         "as it does for readiness.")
    assert not any("common cost ranking is unavailable" in reason for reason in report["main_reasons"])
    # Published under the rules in force, which include v4's (later versions keep it: x-prior-audit-recheck-a-1 made v5).
    assert report["algorithm_policy_version"] == reporting.ALGORITHM_POLICY_VERSION
    assert int(reporting.ALGORITHM_POLICY_VERSION.rsplit("_v", 1)[1]) >= 4
    assert "not applicable to an option counts as met" in ranking["limitations"][0]
    assert "Amber on-site printer costs USD 240 less at this horizon." in report["tradeoff"]
    assert "before ranking these options" not in json.dumps(report)


@pytest.mark.parametrize("simulated", [False, True])
@pytest.mark.parametrize("chosen", ["candidate_a", "candidate_b", None])
def test_a_not_applicable_report_is_the_all_pass_report_plus_the_scope_note(chosen, simulated):
    """Every field, including the tradeoff, what would change the answer, the next action and the questions, equals the
    report in which Cobalt passes the requirement; only that verdict, its receipt and the scope note differ."""
    brief = installer_brief()
    exempt = publish_stub(brief, chosen=chosen, simulated=simulated,
                          attest=receipts(brief, {("candidate_a", ONSITE): "pass", ("candidate_b", ONSITE): "not_applicable"}))
    passing = publish_stub(brief, chosen=chosen, simulated=simulated,
                           attest=receipts(brief, {("candidate_a", ONSITE): "pass", ("candidate_b", ONSITE): "pass"}))
    assert normalized(exempt) == passing
    assert any(reason.startswith(SCOPE) for reason in exempt["main_reasons"])
    if chosen == "candidate_a":
        assert "against their break-even at 20 months" in exempt["next_action"] and "Both total USD 2000.00 at month 20." in exempt["tradeoff"]


def test_the_questions_bound_an_open_line_by_an_offer_a_requirement_does_not_apply_to():
    """Amber's installation is not yet quoted; Cobalt, to which the requirement does not apply, is its comparison peer."""
    brief = installer_brief()
    line = next(item for item in brief["options"][0]["cost_components"] if item["kind"] == "installation")
    line.update(amount=None, unknown_reason="The installer has not quoted yet")
    verdicts = {("candidate_a", ONSITE): "pass", ("candidate_b", ONSITE): "not_applicable"}
    exempt = publish_stub(brief, chosen="candidate_a", attest=receipts(brief, verdicts))
    passing = publish_stub(brief, chosen="candidate_a", attest=receipts(brief, {**verdicts, ("candidate_b", ONSITE): "pass"}))
    question = next(item for item in exempt["next_evidence"] if "Amber" in item["question"] and "installation" in item["question"].lower())
    assert "Cobalt hosted labels" in question["affected_conclusion"]
    assert exempt["next_evidence"] == passing["next_evidence"] and normalized(exempt) == passing


def test_the_bounded_tradeoff_compares_an_incomplete_offer_with_one_a_requirement_does_not_apply_to():
    """An unquoted trade-in credit leaves Amber's total open below USD 1600, under Cobalt's checked USD 1840."""
    brief = installer_brief()
    brief["options"][0]["cost_components"].append({
        "id": "cost_candidate_a_trade_in", "label": "Trade-in credit", "kind": "discount", "amount": None, "currency": "USD", "quantity": "1",
        "frequency": "once", "status": "included", "unknown_reason": "The credit is not yet quoted", "source_ref": "quote_candidate_a",
        "unit": "item", "quote_valid_until": None})
    verdicts = {("candidate_a", ONSITE): "pass", ("candidate_b", ONSITE): "not_applicable"}
    exempt = publish_stub(brief, chosen=None, attest=receipts(brief, verdicts))
    passing = publish_stub(brief, chosen=None, attest=receipts(brief, {**verdicts, ("candidate_b", ONSITE): "pass"}))
    assert "Amber on-site printer costs at most USD 1600.00 over 12 months" in exempt["tradeoff"]
    assert normalized(exempt) == passing


# --- the scope note --------------------------------------------------------------------------------------------------

def note(rows, requirements):
    """The scope note of a report on ``rows`` whose brief has these (id, description) manual requirements."""
    brief = golden_brief("Scope", "Which?", "Pick one", [golden_option("option_x", "X")], requirements=requirements)
    return applicability_note(brief, rows, cost_comparison({identity for identity, _ in requirements}, rows))


def test_the_scope_note_names_each_requirement_and_only_the_ranked_options_it_does_not_apply_to():
    requirements = [("req_one", "Installs on site"), ("req_two", "Works offline")]
    rows = [row("option_a", "100.00", met("req_one"), met("req_two", "not_applicable")),
            row("option_c", "300.00", met("req_one", "not_applicable"), met("req_two", "not_applicable")),
            row("option_b", "200.00", met("req_one", "not_applicable"), met("req_two", "not_applicable")),
            # Unresolved and failed options are not ranked, so the note never names them.
            row("option_d", None, met("req_one", "not_applicable"), met("req_two")),
            row("option_e", "50.00", met("req_one", "not_applicable"), met("req_two", "fail"))]
    assert note(rows, requirements) == (
        "Cost ranking scope: “Installs on site” does not apply to Option B and Option C. A requirement that does not apply to an "
        "option counts as met for the cost ranking, as it does for readiness.")
    rows[0]["constraint_results"][1]["result"] = "pass"
    assert note(rows, requirements).startswith(
        "Cost ranking scope: “Installs on site” does not apply to Option B and Option C; “Works offline” does not apply to "
        "Option B and Option C.")


@pytest.mark.parametrize("results", [("pass", "pass"), ("not_applicable", "not_applicable")])
def test_no_scope_note_when_the_ranked_options_share_their_applicability(results):
    rows = [row("option_a", "100.00", met("req_one", results[0])), row("option_b", "200.00", met("req_one", results[1])),
            row("option_c", "50.00", met("req_one", "unknown"))]
    assert note(rows, [("req_one", "Installs on site")]) is None


def test_the_scope_note_bounds_long_descriptions_and_labels():
    description, label = "D" * 500, "L" * 500
    rows = [row("option_a", "100.00", met("req_one")), {**row("option_b", "200.00", met("req_one", "not_applicable")), "label": label}]
    text = note(rows, [("req_one", description)])
    assert f"“{'D' * 119}…” does not apply to {'L' * 79}…." in text


# --- the former cost-basis branch, and reports published under the old rule ------------------------------------------

@pytest.mark.parametrize("other", [{"currency": "EUR"}, {"horizon": 24}])
def test_ranked_options_on_another_cost_basis_are_refused_never_ranked(other):
    with pytest.raises(ValueError, match="one currency and horizon"):
        cost_comparison({ONSITE}, [row("candidate_a", "1600.00", met(ONSITE)), row("candidate_b", "1840.00", met(ONSITE), **other)])
    # An option that is not ranked is never compared, as before.
    unresolved = cost_comparison({ONSITE}, [row("candidate_a", "1600.00", met(ONSITE)), row("candidate_b", None, met(ONSITE), **other)])
    assert unresolved["cost_comparison_blocker"] == "unresolved_options"


def test_the_contract_drops_the_unreachable_cost_basis_blocker_and_keeps_the_one_older_reports_carry():
    with pytest.raises(ValidationError):
        DecisionInsights.model_validate({"cost_comparison_blocker": "different_cost_basis"})
    older = DecisionInsights.model_validate({"cost_comparison_blocker": "different_applicability",
                                             "cost_frontier_option_ids": ["candidate_a", "candidate_b"]})
    labels = [{"option_id": "candidate_a", "label": "Amber"}, {"option_id": "candidate_b", "label": "Cobalt"}]
    assert comparison_blocker_note(older.model_dump(mode="json"), labels) == (
        "A common cost ranking is unavailable because different hard requirements apply to these options: Amber, Cobalt.")


def old_rule(required_ids, comparisons):
    """cost_comparison as comparable_cost_choices_v3 published it: options grouped by the requirements they pass."""
    groups, unresolved, failed = {}, [], []
    for item in comparisons:
        results = item["constraint_results"]
        if any(result["requirement_id"] in required_ids and result["result"] == "fail" and result.get("basis_refs")
               and not result.get("disputed") for result in results):
            failed.append(item["option_id"])
            continue
        if (item["total"] is None or item["missing_components"] or {result["requirement_id"] for result in results} != required_ids
                or any(result["result"] not in {"pass", "not_applicable"} or result.get("disputed") or not result.get("basis_refs")
                       for result in results)):
            unresolved.append(item["option_id"])
            continue
        applicable = frozenset(result["requirement_id"] for result in results if result["result"] == "pass")
        groups.setdefault((item.get("currency"), item.get("horizon_months"), applicable), []).append((item["option_id"], Decimal(item["total"])))
    frontier, dominated = [], []
    for alternatives in groups.values():
        lowest = min(amount for _, amount in alternatives)
        for identity, amount in alternatives:
            (frontier if amount == lowest else dominated).append(identity)
    blocker = ("unresolved_options" if unresolved else "different_applicability" if len(groups) > 1
               else "all_options_failed" if failed and not groups else None)
    return {"cost_frontier_option_ids": sorted(frontier), "dominated_option_ids": sorted(dominated), "unresolved_option_ids": sorted(unresolved),
            "failed_option_ids": sorted(failed), "tied_lowest_cost_option_ids": sorted(frontier) if not blocker and len(frontier) > 1 else [],
            "cost_comparison_blocker": blocker}


def test_a_report_published_under_the_old_rule_reads_and_exports_as_published(factory, tmp_path, monkeypatch):
    """ADR 0012: a report that the old rule published with different_applicability reads, and exports its note, exactly as
    published."""
    brief = installer_brief()
    with monkeypatch.context() as release:
        release.setattr(insights, "cost_comparison", old_rule)
        release.setattr(reporting, "ALGORITHM_POLICY_VERSION", "comparable_cost_choices_v3")
        meeting = run_simulated(factory, brief=DraftBrief.model_validate(brief), suffix="cr8_old")
        attest_all(factory, tmp_path, meeting.run_id, {("candidate_a", ONSITE): "pass", ("candidate_b", ONSITE): "not_applicable"})
    with factory() as session:
        saved = session.scalars(select(ReportVersion).where(ReportVersion.run_id == meeting.run_id).order_by(ReportVersion.version.desc())).first()
        published = deepcopy(saved.content)
    assert published["algorithm_policy_version"] == "comparable_cost_choices_v3"
    assert published["decision_insights"]["cost_comparison_blocker"] == "different_applicability"
    with api_client(factory, tmp_path) as client:
        report = client.get(f"/api/runs/{meeting.run_id}/report")
        snapshot = client.get(f"/api/runs/{meeting.run_id}/snapshot")
        export = client.post(f"/api/runs/{meeting.run_id}/exports",
                             json={"command_id": str(uuid4()), "report_id": published["id"], "format": "markdown"})
        assert export.status_code == 200 and export.json()["status"] == "ready", export.text
        content = client.get(export.json()["download_url"])
    assert report.status_code == 200 and report.json() == published
    assert snapshot.status_code == 200 and snapshot.json()["report"] == published
    assert content.status_code == 200
    assert "A common cost ranking is unavailable because different hard requirements apply to these options" in content.text.replace("\\", "")


# --- simulated mode --------------------------------------------------------------------------------------------------

def test_the_simulated_choice_rule_ranks_an_option_a_requirement_does_not_apply_to():
    """providers/simulated.py picks its leaders with comparable_cost_leaders; the report keeps a pick the ranking supports."""
    rows = [row("candidate_a", "1600.00", met(ONSITE)), row("candidate_b", "1840.00", met(ONSITE, "not_applicable"))]
    assert comparable_cost_leaders({ONSITE}, rows) == ["candidate_a"]
    brief = installer_brief()
    verdicts = {("candidate_a", ONSITE): "pass", ("candidate_b", ONSITE): "not_applicable"}
    kept = publish_stub(brief, chosen="candidate_a", simulated=True, attest=receipts(brief, verdicts))
    assert kept["simulated"] is True and kept["recommendation"]["option_id"] == "candidate_a" and kept["readiness"] == "conditional"
    # A dominated pick is still withheld, exactly as when both offers pass.
    assert publish_stub(brief, chosen="candidate_b", simulated=True, attest=receipts(brief, verdicts))["recommendation"] is None


# --- properties ------------------------------------------------------------------------------------------------------

RESULTS = ("pass", "not_applicable", "fail", "unknown")


@st.composite
def ranking_inputs(draw):
    required = [f"req_{index}" for index in range(draw(st.integers(1, 3)))]
    rows = []
    for index in range(draw(st.integers(1, 5))):
        results = [(requirement, draw(st.sampled_from(RESULTS)), draw(st.booleans()) or draw(st.booleans()), draw(st.integers(0, 5)) == 0)
                   for requirement in required if draw(st.integers(0, 9))]
        total = draw(st.none() | st.integers(0, 400).map(lambda cents: f"{cents * 5 / 100:.2f}"))
        rows.append(row(f"option_{index}", total, *results, missing=["Confirm tax"] if draw(st.integers(0, 6)) == 0 else []))
    flips = draw(st.lists(st.booleans(), min_size=sum(len(item["constraint_results"]) for item in rows),
                          max_size=sum(len(item["constraint_results"]) for item in rows)))
    return set(required), rows, flips


def relabelled(rows, flips):
    """Swap pass and not_applicable on the supported, undisputed verdicts the flips select."""
    changed, flags = deepcopy(rows), iter(flips)
    for item in changed:
        for result in item["constraint_results"]:
            if next(flags) and result["basis_refs"] and not result["disputed"] and result["result"] in {"pass", "not_applicable"}:
                result["result"] = "not_applicable" if result["result"] == "pass" else "pass"
    return changed


@settings(max_examples=600, deadline=None, derandomize=True)
@given(ranking_inputs())
def test_relabelling_a_pass_as_not_applicable_never_changes_the_cost_ranking(inputs):
    required, rows, flips = inputs
    ranking = cost_comparison(required, rows)
    assert cost_comparison(required, relabelled(rows, flips)) == ranking
    assert ranking["cost_comparison_blocker"] in {None, "unresolved_options", "all_options_failed"}
    # The rule, stated independently: a supported, undisputed failure fails an option; otherwise it is ranked when its total
    # is complete and every requirement has a supported, undisputed pass or not-applicable verdict, and unresolved when not.
    # The lowest ranked totals form the frontier.
    ranked, unresolved, failed = {}, [], []
    for item in rows:
        verdicts = {result["requirement_id"]: result for result in item["constraint_results"]}
        if any(result["result"] == "fail" and result["basis_refs"] and not result["disputed"] for result in verdicts.values()):
            failed.append(item["option_id"])
        elif (item["total"] is not None and not item["missing_components"] and set(verdicts) == required
                and all(result["result"] in {"pass", "not_applicable"} and result["basis_refs"] and not result["disputed"] for result in verdicts.values())):
            ranked[item["option_id"]] = Decimal(item["total"])
        else:
            unresolved.append(item["option_id"])
    lowest = min(ranked.values(), default=None)
    frontier = sorted(key for key, total in ranked.items() if total == lowest)
    blocker = "unresolved_options" if unresolved else "all_options_failed" if failed and not ranked else None
    assert ranking == {"cost_frontier_option_ids": frontier, "dominated_option_ids": sorted(key for key, total in ranked.items() if total != lowest),
                       "unresolved_option_ids": sorted(unresolved), "failed_option_ids": sorted(failed),
                       "tied_lowest_cost_option_ids": frontier if not blocker and len(frontier) > 1 else [], "cost_comparison_blocker": blocker}


@st.composite
def published_cases(draw):
    """A live or simulated report on two to four offers, some quotes open, an optional budget, and one or two owner-attested
    manual requirements; ``exempt`` lists the passes to relabel as not applicable."""
    horizon = draw(st.sampled_from([6, 12, 24, 36]))
    count = draw(st.integers(2, 4))
    baseline = draw(st.sampled_from([None, count - 1])) if count > 2 else None
    options = []
    for index in range(count):
        role = "status_quo" if index == baseline else "candidate"
        option = golden_option(f"option_{index}", f"Offer {'ABCD'[index]}", role=role,
                               upfront=str(draw(st.integers(0, 40)) * 50), monthly=str(draw(st.integers(0, 20)) * 5))
        opening = draw(st.sampled_from(["none"] * 5 + ["installation", "discount"]))
        if opening == "installation":
            option["cost_components"][2].update(amount=None, unknown_reason="Not quoted yet")
        elif opening == "discount":
            option["cost_components"].append({**option["cost_components"][0], "id": f"cost_option_{index}_credit", "label": "Credit",
                                              "kind": "discount", "amount": None, "unknown_reason": "Not quoted yet"})
        options.append(option)
    requirements = [("req_one", "Installs on site"), ("req_two", "Works offline")][:draw(st.integers(1, 2))]
    budget = draw(st.none() | st.sampled_from(["1500", "2500", "4000"]))
    brief = golden_brief("Labels", "Which offer?", "Print labels", options, horizon=horizon, budget=budget, requirements=requirements).model_dump(mode="json")
    verdicts = {}
    for option in options:
        # Most offers meet every requirement; one in four fails one, or leaves it unattested.
        state, odd = draw(st.sampled_from(["met"] * 6 + ["fail", "unknown"])), draw(st.sampled_from(requirements))[0]
        verdicts.update({(option["id"], identity): "fail" if state == "fail" and identity == odd else "pass"
                         for identity, _ in requirements if not (state == "unknown" and identity == odd)})
    exempt = [key for key, value in verdicts.items() if value == "pass" and draw(st.booleans())]
    chosen = draw(st.sampled_from([None, *[option["id"] for option in options]]))
    return brief, verdicts, exempt, chosen, draw(st.booleans())


@settings(max_examples=300, deadline=None, derandomize=True)
@given(published_cases())
def test_a_published_report_changes_only_by_the_relabelled_verdicts_and_the_scope_note(case):
    brief, verdicts, exempt, chosen, simulated = case
    passing = publish_stub(brief, chosen=chosen, simulated=simulated, attest=receipts(brief, verdicts))
    report = publish_stub(brief, chosen=chosen, simulated=simulated,
                          attest=receipts(brief, {**verdicts, **{key: "not_applicable" for key in exempt}}))
    assert normalized(report) == passing
    ranked = set(passing["decision_insights"]["cost_frontier_option_ids"]) | set(passing["decision_insights"]["dominated_option_ids"])
    differs = any(0 < sum((option_id, identity) in exempt for option_id in ranked) < len(ranked)
                  for identity in passing["hard_requirement_ids"])
    assert any(reason.startswith("Cost ranking scope: ") for reason in report["main_reasons"]) == differs
    # What the generated reports exercise (shown by --hypothesis-show-statistics).
    event(f"scope note: {differs}; ranked offers: {len(ranked)}; blocker: {passing['decision_insights']['cost_comparison_blocker']}")
    event("tradeoff: bounded" if "costs at most" in passing["tradeoff"] else "tradeoff: break-even" if "break-even" in passing["what_would_change_answer"]
          else "tradeoff: other")
    event(f"recommendation kept: {passing['recommendation'] is not None}; simulated: {simulated}")


def normalized(report: dict) -> dict:
    """The report with each not-applicable verdict and receipt read as a pass, and without the scope note."""
    copy = deepcopy(report)
    for item in copy["comparison"]:
        for result in item["constraint_results"]:
            if result["result"] == "not_applicable":
                result["result"] = "pass"
    for receipt in copy["evidence_assessments"]:
        if receipt["result"] == "not_applicable":
            receipt["result"] = "pass"
    copy["main_reasons"] = [reason for reason in copy["main_reasons"] if not reason.startswith("Cost ranking scope: ")]
    return copy
