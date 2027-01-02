"""board-decision-v2 on fixed scenarios (rd-2-decide-rule acceptance 2; IMPROVEMENT_PLAN 2.8 and 2.13).

One scenario for each status (consensus; majority with a minority report; split with the two strongest cases by Borda
count and the crux; needs_evidence; no_feasible_option; insufficient_openings), the plan's label-printer example, and
the scenario the lead asked for after calculation-readiness-8: a must-have that does not apply to one option counts as
met, with a scope caveat, in the computed decision and in the legacy cost ranking alike. Then scenarios for rule clauses
the properties might not draw, and the owner's verdict on a must-have budget against each calculator status
(docs/adr/0024: the owner decides the budget's scope, the calculator its arithmetic).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from fractions import Fraction

import pytest

from round_robin.decision.readiness import READY_REASON
from round_robin.deliberation.board import KnownUnknown, Verification
from round_robin.deliberation.decide import RULE_VERSION, decide
from round_robin.domain.calculator import ExchangeRate, TaxRate
from round_robin.domain.frame import DEFER, Budget, FrameOption, Unknown
from round_robin.reports.insights import applicability_note, cost_comparison
from round_robin.schemas.briefs import DraftBrief

from backend.tests.council.council_support import (LABEL_PRINTER_DAY, VALUATION, agree, attest, board, criterion, label_printer, line, make_frame,
                                                   option, quote, reading, seat)

O1, O2, O3 = "O1", "O2", "O3"
TWO = (criterion("K1", 1, "Prints 4-inch labels"), criterion("K2", 2, "Works with our shipping software"))


def three_options():
    return [option(O1, "Amber Supply"), option(O2, "Cobalt Systems"), option(O3, "Keep handwritten labels", baseline=True)]


def test_consensus():
    frame = make_frame(three_options(), TWO)
    seats = [seat(letter, (O2, O1, DEFER, O3)) for letter in "ABC"]
    decision = decide(frame, board(seats), valuation_date=VALUATION)
    assert decision.rule_version == RULE_VERSION == "board-decision-v2"
    assert (decision.status, decision.recommended, decision.agreement) == ("consensus", O2, "3-0")
    assert decision.minority == () and decision.tally == ((O2, 3),)
    # Nothing is attested, so the choice is conditional: each must-have of O2 waits for the owner.
    assert decision.readiness == "conditional"
    assert decision.reasons == ("Cobalt Systems: no reading that counts settles whether it meets “Prints 4-inch labels”.",
                                "Cobalt Systems: no reading that counts settles whether it meets “Works with our shipping software”.")
    assert [(crux.id, crux.kind, crux.option, crux.criterion) for crux in decision.cruxes] == [("X1", "unknown", O2, "K1"), ("X2", "unknown", O2, "K2")]


def test_majority_with_a_minority_report_in_the_dissenters_own_words():
    frame = make_frame(three_options(), TWO)
    words = "Amber's dispatch is faster, and our labels run out in March."
    seats = [seat("A", (O2, O1, DEFER, O3)), seat("B", (O2, DEFER, O1, O3)), seat("C", (O1, O2, DEFER, O3), statement=words)]
    decision = decide(frame, board(seats), valuation_date=VALUATION)
    assert (decision.status, decision.recommended, decision.agreement) == ("majority", O2, "2-1")
    assert [(item.seat, item.lens, item.top, item.statement) for item in decision.minority] == [("C", "Fit & alternatives", O1, words)]


def test_split_names_the_two_strongest_cases_by_borda_count_and_the_crux():
    frame = make_frame(three_options(), TWO)
    seats = [seat("A", (O1, O2, O3, DEFER)), seat("B", (O2, O1, O3, DEFER)), seat("C", (O3, O2, O1, DEFER))]
    # O1's labels are contested: if O1 fails them, seat A's top moves to O2, which then has a majority.
    cells = [reading("A", O1, "K1", "pass"), reading("C", O1, "K1", "fail")]
    decision = decide(frame, board(seats, cells), valuation_date=VALUATION)
    assert (decision.status, decision.recommended, decision.agreement) == ("split", None, None)
    assert decision.borda == ((O1, 6), (O2, 7), (O3, 5), (DEFER, 0))
    assert decision.strongest == (O2, O1)
    assert decision.readiness == "insufficient_evidence"
    crux = decision.cruxes[0]
    assert (crux.id, crux.kind, crux.option, crux.criterion, crux.decisive) == ("X1", "contested", O1, "K1", True)
    # Every open must-have cell is resolved as a failure and the vote recomputed: each one that would end the split is a crux.
    assert [(change.crux, change.option, change.criterion, change.status, change.recommended) for change in decision.what_would_change] == [
        ("X1", O1, "K1", "majority", O2), ("X2", O1, "K2", "majority", O2), ("X3", O2, "K1", "majority", O1), ("X4", O2, "K2", "majority", O1),
        ("X5", O3, "K1", "majority", O2), ("X6", O3, "K2", "majority", O2)]
    assert [crux.kind for crux in decision.cruxes] == ["contested", *["unknown"] * 5]
    assert decision.verify == ((O1, "K1"),)
    assert decision.reasons[0] == ("The advisers are split: no option has a majority of the votes. The two strongest cases by Borda count "
                                   f"are Cobalt Systems and Amber Supply. The first crux: {crux.text}")
    assert "seats A read it as met" not in crux.text and "seat A read it as met and seat C as failed" in crux.text


def test_needs_evidence_when_defer_has_strictly_the_most_first_places():
    question = "Will the new site's lease be signed before March?"
    frame = make_frame(three_options(), TWO, unknowns=[Unknown("U1", question, decisive=True)])
    seats = [seat("A", (DEFER, O1, O2, O3)), seat("B", (DEFER, O2, O1, O3)), seat("C", (O1, DEFER, O2, O3))]
    decision = decide(frame, board(seats), valuation_date=VALUATION)
    assert (decision.status, decision.recommended) == ("needs_evidence", None)
    assert decision.tally == ((O1, 1), (DEFER, 2))
    assert decision.readiness == "insufficient_evidence"
    assert decision.reasons[0] == f"More advisers would defer than choose any one option. The question to settle first: {question}"
    assert question in decision.next_evidence


def test_no_feasible_option_only_from_rule_1():
    budget = criterion("K3", 3, "At most USD 3,000", limit=Budget("3000", "USD"))
    frame = make_frame([option(O1, "Amber Supply", lines=(line("a_up", "Printer", "upfront", "5000", source="quote_a"),)),
                        option(O2, "Cobalt Systems"), option(O3, "Keep handwritten labels", baseline=True)], (*TWO, budget))
    seats = [seat(letter, (O1, O2, O3, DEFER)) for letter in "ABC"]
    cells = [*agree("AB", O2, "K1", "fail")]
    decision = decide(frame, board(seats, cells, attestations=[attest(O3, "K2", "fail")]), valuation_date=VALUATION)
    assert (decision.status, decision.recommended, decision.readiness) == ("no_feasible_option", None, "no_feasible_option")
    assert [(item.option, item.rule, item.criterion) for item in decision.eliminated] == [(O1, "1a", "K3"), (O2, "1c", "K1"), (O3, "1b", "K2")]
    assert decision.reasons[0] == "Every option fails a must-have (rule 1); see the eliminations."
    assert decision.eliminated[0].reason == "Even the lowest possible 12-month cost of Amber Supply, USD 5000.00, exceeds the budget of USD 3000.00: " \
                                            "its current priced lines already total that, and nothing still open can lower it."
    # One seat's failures alone never make every option infeasible (calculation-readiness-2).
    lone = [reading("A", option_id, "K1", "fail") for option_id in (O1, O2, O3)]
    single = decide(make_frame(three_options(), TWO), board(seats, lone), valuation_date=VALUATION)
    assert single.status == "consensus" and single.eliminated == ()


def test_insufficient_openings_shows_the_one_vote_labelled():
    frame = make_frame(three_options(), TWO)
    seats = [seat("A", (O2, O1, DEFER, O3)), seat("B", None), seat("C", (O1, O2, DEFER, O3), duty="advocate")]
    decision = decide(frame, board(seats), valuation_date=VALUATION)
    assert (decision.status, decision.recommended, decision.readiness) == ("insufficient_openings", None, "insufficient_evidence")
    assert decision.tops == (("A", O2),) and decision.not_voting == ("B", "C")
    # Seat C, an assigned advocate, gave a valid position too: it has no vote, so the sentence speaks of votes.
    assert decision.reasons[0] == ("Fewer than two advisers have a vote (an assigned advocate never votes, and a seat without a valid final "
                                   "position cannot), so no choice is made. The one vote, seat A's, is for Cobalt Systems; it is shown, "
                                   "not counted.")
    # The vote is the seat's top among the options rule 1 left: with Cobalt eliminated, seat A's vote is for Amber Supply,
    # though seat A ranks Cobalt first.
    eliminated = decide(frame, board(seats, attestations=[attest(O2, "K1", "fail")]), valuation_date=VALUATION)
    assert eliminated.tops == (("A", O1),) and eliminated.reasons[0].endswith("The one vote, seat A's, is for Amber Supply; it is shown, not counted.")


def priced_at(frame, option_id: str, line_id: str, amount: str):
    """The Frame with one of an option's lines priced at ``amount``, as an included line (its other terms kept)."""
    target = frame.option(option_id)
    lines = tuple(item.model_copy(update={"amount": amount, "unknown_reason": None, "status": "included"}) if item.id == line_id else item
                  for item in target.cost_lines)
    return replace(frame, options=tuple(replace(item, cost_lines=lines) if item.id == option_id else item for item in frame.options))


def test_the_plans_label_printer_example():
    """'Consensus 3-0 for O2; conditional on O2's installation amount; above $640 the status becomes needs_evidence.' The
    threshold is stated on the currency's minor-unit grid: USD 640.01 or more, which in cents is the plan's "above $640"."""
    frame, meeting = label_printer()
    decision = decide(frame, meeting, valuation_date=LABEL_PRINTER_DAY)
    assert (decision.status, decision.recommended, decision.agreement, decision.readiness) == ("consensus", O2, "3-0", "conditional")
    assert [(item.option, item.rule) for item in decision.eliminated] == [(O1, "1c")]
    assert decision.reasons == ("Supplier B's 12-month cost is not settled against the budget of USD 2500.00: Installation (Quoted separately). "
                                "At USD 640.01 or more for Installation, it fails the budget whatever else is still open.",)
    assert decision.next_evidence == (f"A current quote for the open lines: {decision.reasons[0]}",)
    [change] = decision.what_would_change
    assert (change.option, change.criterion, change.resolution, change.status, change.recommended) == (O2, "K2", "fail", "needs_evidence", None)
    assert change.thresholds == (("b_installation", "Installation", Decimal("640.01")),)
    assert change.text == ("If Supplier B fails “Total at most USD 2,500” (as it does once Installation is USD 640.01 or more), the status "
                           "becomes needs_evidence.")
    # Recomputed, not templated: with installation quoted at 640.01 the calculator eliminates Supplier B, and at 640 it does not.
    for amount, status in (("640.01", "needs_evidence"), ("640", "consensus")):
        assert decide(priced_at(frame, O2, "b_installation", amount), meeting, valuation_date=LABEL_PRINTER_DAY).status == status


def test_a_must_have_that_does_not_apply_to_one_option_counts_as_met_with_a_scope_caveat():
    """The lead's scenario after calculation-readiness-8: the computed decision and the legacy cost ranking both treat it as
    met and say so."""
    criteria = (criterion("K1", 1, "Ships the hardware within 10 days"), criterion("K2", 2, "Works with our shipping software"))
    frame = make_frame([option(O1, "Amber Supply"), option(O2, "Cobalt Cloud"), option(O3, "Keep handwritten labels", baseline=True)], criteria)
    seats = [seat("A", (O2, O1, DEFER, O3)), seat("B", (O2, O1, DEFER, O3)), seat("C", (O1, O2, DEFER, O3))]
    cells = [*agree("ABC", O1, "K1", "pass"), *agree("ABC", O2, "K1", "not_applicable"), *agree("ABC", O1, "K2", "pass"), *agree("ABC", O2, "K2", "pass")]
    attestations = [attest(O2, "K1", "not_applicable"), attest(O2, "K2", "pass")]
    decision = decide(frame, board(seats, cells, attestations=attestations), valuation_date=VALUATION)
    assert (decision.status, decision.recommended, decision.readiness) == ("majority", O2, "ready_to_choose")
    cells_of = {(cell.option, cell.criterion): (cell.value, cell.basis) for cell in decision.matrix}
    assert cells_of[(O2, "K1")] == ("not_applicable", "owner") and cells_of[(O1, "K1")] == ("pass", "agreement")
    assert O2 not in decision.eliminated_options and dict(decision.scores)[O2] == dict(decision.scores)[O1] == Fraction(1)
    assert decision.notes == ("Scope: “Ships the hardware within 10 days” does not apply to Cobalt Cloud, where it counts as met.",)
    # The legacy cost ranking of the same offers ranks both on one frontier and states the same scope.
    brief = DraftBrief.model_validate({"revision": 1, "title": "Labels", "question": "Which?", "goal": "Pick one", "currency": "USD",
                                       "hard_requirements": [{"id": "requirement_ships", "description": "Ships the hardware within 10 days",
                                                              "origin": "user_supplied", "metric": "manual", "operator": "manual"}]})
    rows = [{"option_id": identity, "label": label, "total": total, "missing_components": [], "currency": "USD", "horizon_months": 12,
             "constraint_results": [{"requirement_id": "requirement_ships", "result": result, "basis_refs": ["quote"], "disputed": False}]}
            for identity, label, total, result in (("amber", "Amber Supply", "1600", "pass"), ("cobalt", "Cobalt Cloud", "1840", "not_applicable"))]
    ranking = cost_comparison({"requirement_ships"}, rows)
    assert (ranking["cost_frontier_option_ids"], ranking["dominated_option_ids"], ranking["cost_comparison_blocker"]) == (["amber"], ["cobalt"], None)
    assert applicability_note(brief, rows, ranking).startswith("Cost ranking scope: “Ships the hardware within 10 days” does not apply to Cobalt Cloud")


def test_rule_1_needs_two_counted_seats_or_an_upheld_verification_and_never_counts_a_rival_or_unsupported_reading():
    frame = make_frame(three_options(), TWO)
    seats = [seat(letter, (O1, O2, DEFER, O3)) for letter in "ABC"]

    def eliminated(*cells, verifications=()):
        return decide(frame, board(seats, cells, verifications=verifications), valuation_date=VALUATION).eliminated

    assert eliminated(reading("A", O1, "K1", "fail")) == ()
    assert [item.rule for item in eliminated(*agree("AB", O1, "K1", "fail"))] == ["1c"]
    assert eliminated(*agree("AB", O1, "K1", "fail"), reading("C", O1, "K1", "pass")) == ()
    assert [item.reason for item in eliminated(reading("A", O1, "K1", "fail"), verifications=[Verification(O1, "K1", "fail", "upheld")])] == [
        "An uninvolved verification upheld the reading that Amber Supply fails “Prints 4-inch labels”."]
    assert [item.rule for item in eliminated(*agree("AB", O1, "K1", "fail"), reading("C", O1, "K1", "pass"),
                                             verifications=[Verification(O1, "K1", "pass", "rejected")])] == ["1c"]
    assert eliminated(*agree("AB", O1, "K1", "fail", party=O2)) == ()
    assert eliminated(*agree("AB", O1, "K1", "fail", party="unbound")) == ()
    assert eliminated(*agree("AB", O1, "K1", "fail", evidence="unverified")) == ()
    assert [item.rule for item in eliminated(*agree("AB", O1, "K1", "fail", evidence="owner"))] == ["1c"]
    assert [item.rule for item in eliminated(*agree("AB", O1, "K1", "fail", party="neutral"))] == ["1c"]


def test_an_owner_attestation_that_overturns_a_decisive_reading_is_a_decisive_crux():
    """The redesign note's second clarification (golden C3's shape): every seat reads Shopline as failing two-site inventory,
    cites that as decisive and ranks StockSync first; the owner attests that Shopline passes. Shopline is back in the
    running, the vote still says StockSync, and the choice is not ready; the crux names reconvening the advisers with the
    owner's attestation as the way to settle it."""
    criteria = (criterion("K1", 1, "Handles two-site inventory"),)
    frame = make_frame([option(O1, "Shopline"), option(O2, "StockSync"), option(O3, "Keep spreadsheets", baseline=True)], criteria)
    seats = [seat(letter, (O2, O1, DEFER, O3), decisive=((O1, "K1"),)) for letter in "ABC"]
    readings = agree("ABC", O1, "K1", "fail")
    before = decide(frame, board(seats, readings, attestations=[attest(O2, "K1")]), valuation_date=VALUATION)
    assert [(item.option, item.rule) for item in before.eliminated] == [(O1, "1c")] and before.readiness == "ready_to_choose"
    after = decide(frame, board(seats, readings, attestations=[attest(O2, "K1"), attest(O1, "K1", "pass")]), valuation_date=VALUATION)
    assert (after.status, after.recommended, after.eliminated, after.readiness) == ("consensus", O2, (), "conditional")
    [crux] = after.cruxes
    assert (crux.kind, crux.option, crux.criterion, crux.decisive, crux.settle) == ("owner_overturn", O1, "K1", True,
                                                                                    "reconvene the advisers with the owner's attestation")
    assert after.reasons == ("The owner's attestation on Shopline, “Handles two-site inventory”, overturns the reading seats A, B and C cited as "
                             "decisive for their ranking.",)
    # A reading nobody cited as decisive, or one the owner confirms, is no crux.
    for meeting in (board([seat(letter, (O2, O1, DEFER, O3)) for letter in "ABC"], readings, attestations=[attest(O2, "K1"), attest(O1, "K1", "pass")]),
                    board(seats, readings, attestations=[attest(O2, "K1"), attest(O1, "K1", "fail")])):
        assert decide(frame, meeting, valuation_date=VALUATION).cruxes == ()


@pytest.mark.parametrize("cited, attested, overturns", [("not_applicable", "pass", False), ("pass", "not_applicable", False),
                                                        ("fail", "not_applicable", True)])
def test_an_owners_attestation_overturns_a_decisive_reading_only_from_the_other_side(cited, attested, overturns):
    """'pass' and 'not applicable' are both met: the owner's 'pass' over a seat's decisive 'not applicable', or the
    reverse, overturns nothing, while the owner's 'not applicable' over a decisive 'fail' is an overturn."""
    frame = make_frame(three_options(), (criterion("K1", 1, "Prints 4-inch labels"),))
    seats = [seat("A", (O1, O2, DEFER, O3), decisive=((O2, "K1"),)), seat("B", (O1, O2, DEFER, O3)), seat("C", (O1, O2, DEFER, O3))]
    meeting = board(seats, [reading("A", O2, "K1", cited)], attestations=[attest(O1, "K1"), attest(O2, "K1", attested)])
    kinds = [crux.kind for crux in decide(frame, meeting, valuation_date=VALUATION).cruxes]
    assert kinds == (["owner_overturn"] if overturns else [])


def test_ranked_criteria_that_point_elsewhere_than_the_vote_are_a_decisive_crux():
    criteria = (criterion("K1", 1, "Lowest running cost", must=False), criterion("K2", 2, "Easy to learn", must=False))
    frame = make_frame([option(O1, "Amber Supply"), option(O2, "Cobalt Systems"), option(O3, "Keep handwritten labels", baseline=True)], criteria)
    seats = [seat(letter, (O2, O1, DEFER, O3)) for letter in "ABC"]
    cells = [*agree("AB", O1, "K1", "pass"), *agree("AB", O1, "K2", "pass"), *agree("AB", O2, "K1", "fail")]
    decision = decide(frame, board(seats, cells), valuation_date=VALUATION)
    assert decision.weights == (("K1", Fraction(3, 4)), ("K2", Fraction(1, 4)))
    assert decision.scores == ((O1, Fraction(1)), (O2, Fraction(1, 8)), (O3, Fraction(1, 2)))
    assert (decision.status, decision.recommended, decision.readiness) == ("consensus", O2, "conditional")
    assert decision.reasons == ("Your ranked criteria point to Amber Supply; the advisers' overall judgment points to Cobalt Systems.",)
    assert [(crux.kind, crux.decisive) for crux in decision.cruxes] == [("criteria", True)]


def test_only_the_owners_attestation_makes_a_must_have_ready():
    """Rule 6's gate on the chosen option's must-haves: the advisers' agreement, an uninvolved verification or the
    calculation settles a cell, but the choice is ready only once the owner has attested it (IMPROVEMENT_PLAN 2.10)."""
    criteria = (criterion("K1", 1, "Prints 4-inch labels"), criterion("K2", 2, "Works offline"),
                criterion("K3", 3, "At most USD 3,000", limit=Budget("3000", "USD")))
    priced = tuple(line(f"o2_{kind}", kind, kind, "100", source="quote_o2") for kind in ("upfront", "recurring", "installation", "maintenance", "tax_delivery"))
    frame = make_frame([option(O1, "Amber Supply"), option(O2, "Cobalt Systems", lines=priced), option(O3, "Keep", baseline=True)], criteria)
    seats = [seat(letter, (O2, O1, DEFER, O3)) for letter in "ABC"]
    cells = [*agree("AB", O2, "K1", "pass"), reading("C", O2, "K2", "pass")]
    verified = [Verification(O2, "K2", "pass", "upheld")]
    decision = decide(frame, board(seats, cells, verifications=verified), valuation_date=VALUATION)
    assert (decision.status, decision.recommended, decision.readiness) == ("consensus", O2, "conditional")
    assert decision.reasons == (
        "Cobalt Systems: “Prints 4-inch labels” needs the owner's attestation; the advisers' agreement alone is not the owner's acceptance.",
        "Cobalt Systems: “Works offline” needs the owner's attestation; an uninvolved verification alone is not the owner's acceptance.",
        "Cobalt Systems: “At most USD 3,000” needs the owner's attestation; the calculation alone is not the owner's acceptance.")
    attested = board(seats, cells, verifications=verified, attestations=[attest(O2, key) for key in ("K1", "K2", "K3")])
    assert decide(frame, attested, valuation_date=VALUATION).readiness == "ready_to_choose"


# --- rule clauses, each pinned by a scenario --------------------------------------------------------------------------


def test_weakening_a_met_reading_lets_two_agreeing_failures_eliminate():
    """A supported 'met' reading contests two failures, so nothing is eliminated. Once that reading is unsupported the two
    failures agree and rule 1c eliminates the option; weakening a failing reading instead eliminates nothing."""
    frame = make_frame([option(O1, "Amber Supply"), option(O2, "Cobalt Systems"), option(O3, "Keep handwritten labels", baseline=True)],
                       (criterion("K1", 1, "Prints 4-inch labels"),))
    seats = [seat(letter, (O1, O2, DEFER, O3)) for letter in "ABC"]
    cells = [reading("A", O1, "K1", "fail"), reading("B", O1, "K1", "fail"), reading("C", O1, "K1", "pass")]

    def run(*readings):
        return decide(frame, board(seats, readings), valuation_date=VALUATION)

    assert (run(*cells).outcome, run(*cells).eliminated) == (("consensus", O1), ())
    weak_met = run(cells[0], cells[1], replace(cells[2], evidence="unverified", handles=()))
    assert weak_met.outcome == ("consensus", O2) and [(item.option, item.rule) for item in weak_met.eliminated] == [(O1, "1c")]
    weak_fail = run(replace(cells[0], evidence="unverified", handles=()), cells[1], cells[2])
    assert (weak_fail.outcome, weak_fail.eliminated) == (("consensus", O1), ())


def priced_pair():
    """Cobalt before Amber in Frame order, each with a complete quote well within a USD 3,000 budget."""
    amber = option(O1, "Amber Supply", lines=tuple(line(f"o1_{kind}", kind, kind, "1000" if kind == "upfront" else "0", source="quote_o1")
                                                   for kind in ("upfront", "recurring", "installation", "maintenance", "tax_delivery")))
    cobalt = option(O2, "Cobalt Systems", lines=tuple(line(f"o2_{kind}", kind, kind, "1200" if kind == "upfront" else "0", source="quote_o2")
                                                      for kind in ("upfront", "recurring", "installation", "maintenance", "tax_delivery")))
    return make_frame([cobalt, amber, option(O3, "Keep handwritten labels", baseline=True)],
                      (criterion("K1", 1, "At most USD 3,000", limit=Budget("3000", "USD")),))


def test_the_decision_does_not_depend_on_the_order_of_owner_attestations():
    """Two owner 'fail' attestations on budgets the calculator passes give one cost note each. In either arrival order
    the Decisions are equal, and the notes follow the Frame's order (Cobalt first), not the order the attestations
    arrived in or their IDs."""
    frame = priced_pair()
    seats = [seat(letter, (O1, O2, DEFER, O3)) for letter in "ABC"]
    first, second = attest(O1, "K1", "fail"), attest(O2, "K1", "fail")
    one = decide(frame, board(seats, attestations=[first, second]), valuation_date=VALUATION)
    other = decide(frame, board(seats, attestations=[second, first]), valuation_date=VALUATION)
    assert one == other
    assert one.notes == (
        "The owner's attestation on Cobalt Systems's budget differs from its calculation: Cobalt Systems's 12-month cost, USD 1200.00, is "
        "within the budget of USD 3000.00.",
        "The owner's attestation on Amber Supply's budget differs from its calculation: Amber Supply's 12-month cost, USD 1000.00, is within "
        "the budget of USD 3000.00.")


def test_the_advisers_readings_never_settle_a_budget():
    """On the plan's example, two 'pass' readings on Supplier B's open budget do not erase the crux ('above $640 the
    status becomes needs_evidence'), and two 'fail' readings do not eliminate Supplier B, because only the calculation or
    the owner's attestation settles a budget."""
    frame, meeting = label_printer()
    for verdict in ("pass", "fail"):
        cells = (*meeting.cells, *agree("AB", O2, "K2", verdict, handles=("E9",), party=O2))
        decision = decide(frame, board(meeting.seats, cells, attestations=meeting.attestations), valuation_date=LABEL_PRINTER_DAY)
        assert (decision.status, decision.recommended, decision.readiness) == ("consensus", O2, "conditional")
        assert [(item.option, item.rule) for item in decision.eliminated] == [(O1, "1c")]
        cell = next(item for item in decision.matrix if (item.option, item.criterion) == (O2, "K2"))
        assert (cell.value, cell.basis, cell.met_by, cell.failed_by) == ("unknown", "none", (), ())
        assert [(change.option, change.criterion, change.status, change.thresholds) for change in decision.what_would_change] == [
            (O2, "K2", "needs_evidence", (("b_installation", "Installation", Decimal("640.01")),))]
        assert decision.set_aside == (("A", O2, "K2", "a budget is settled only by the calculation or the owner's attestation"),
                                      ("B", O2, "K2", "a budget is settled only by the calculation or the owner's attestation"))


def test_an_owners_pass_on_an_open_budget_is_a_crux_until_the_calculation_settles_it():
    """The owner attests that Supplier B meets the budget while its installation is still quoted separately. The owner's
    'pass' does not stop rule 1a, so the choice waits for the calculation and rule 8 keeps the plan's crux
    ('above $640 the status becomes needs_evidence'), worded as the readiness condition is. Priced at USD 640.01 the
    calculator eliminates Supplier B despite the owner's 'pass'; priced at USD 640 the choice is ready."""
    frame, meeting = label_printer("pass")
    decision = decide(frame, meeting, valuation_date=LABEL_PRINTER_DAY)
    waits = ("Supplier B: the owner's attestation that it meets “Total at most USD 2,500” waits for the calculation to settle it. Supplier B's "
             "12-month cost is not settled against the budget of USD 2500.00: Installation (Quoted separately). At USD 640.01 or more for "
             "Installation, it fails the budget whatever else is still open.")
    assert (decision.status, decision.recommended, decision.readiness, decision.reasons) == ("consensus", O2, "conditional", (waits,))
    [crux] = decision.cruxes
    assert (crux.id, crux.kind, crux.option, crux.criterion, crux.decisive, crux.text) == ("X1", "unknown", O2, "K2", True, waits)
    [change] = decision.what_would_change
    assert (change.crux, change.option, change.criterion, change.resolution, change.status, change.recommended, change.thresholds) == (
        "X1", O2, "K2", "fail", "needs_evidence", None, (("b_installation", "Installation", Decimal("640.01")),))
    assert change.text == ("If Supplier B fails “Total at most USD 2,500” (as it does once Installation is USD 640.01 or more), the status "
                           "becomes needs_evidence.")
    assert decision.next_evidence == (f"A current quote for the open lines: {waits}",)
    for amount, outcome, readiness in (("640.01", ("needs_evidence", None), "insufficient_evidence"), ("640", ("consensus", O2), "ready_to_choose")):
        after = decide(priced_at(frame, O2, "b_installation", amount), meeting, valuation_date=LABEL_PRINTER_DAY)
        assert (after.outcome, after.readiness) == (outcome, readiness)


def test_an_owners_not_applicable_takes_the_option_out_of_the_budget():
    """The owner attests that the budget does not apply to Supplier B. The owner decides the budget's scope, so rule 1a
    never checks Supplier B: the choice is ready, no crux or change is listed, and with its installation priced at USD
    640.01, 700 or 100,000, which the calculator fails, Supplier B stays the choice, with a note that its calculation
    does not eliminate it."""
    frame, meeting = label_printer("not_applicable")
    decision = decide(frame, meeting, valuation_date=LABEL_PRINTER_DAY)
    assert (decision.status, decision.recommended, decision.readiness, decision.reasons) == ("consensus", O2, "ready_to_choose", (READY_REASON,))
    assert decision.cruxes == () and decision.what_would_change == ()
    scope = "Scope: “Total at most USD 2,500” does not apply to Supplier B, where it counts as met."
    assert decision.notes == (scope,)
    for amount in ("640.01", "700", "100000"):
        after = decide(priced_at(frame, O2, "b_installation", amount), meeting, valuation_date=LABEL_PRINTER_DAY)
        assert (after.outcome, after.readiness, [(item.option, item.rule) for item in after.eliminated]) == (("consensus", O2), "ready_to_choose", [(O1, "1c")])
        [check] = [item for item in after.costs if item.option == O2]
        assert check.status == "fail"
        assert after.notes == (scope, "The owner attests that “Total at most USD 2,500” does not apply to Supplier B, so its calculation does not "
                                      f"eliminate it: {check.reason}")
    assert after.notes[1].endswith("Supplier B's 12-month cost, USD 101860.00, exceeds the budget of USD 2500.00.")


def amber_with(shape: str, verdict: str | None, installation: str | None = None, *, must: bool = True):
    """Every seat ranks Amber first and the owner attests its labels (K1). K2 is a USD 3,000 budget, a must-have unless
    ``must`` is False, and Amber's quote is complete within it (pass) or over it (fail), open (its installation quoted
    separately), one the calculator refuses (unavailable: a line in euros with no exchange rate) or absent (unpriced);
    ``installation``, when given, prices the open shape's installation line; ``verdict`` is the owner's on it."""
    rest = ("recurring", "maintenance", "tax_delivery")
    if shape == "unpriced":
        lines = ()
    elif shape == "unavailable":
        lines = (line("o1_upfront", "Upfront", "upfront", "900", source="quote_o1").model_copy(update={"currency": "EUR"}),
                 *(line(f"o1_{kind}", kind, kind, "0", source="quote_o1") for kind in ("installation", *rest)))
    else:
        lines = (line("o1_upfront", "Upfront", "upfront", "3500" if shape == "fail" else "2000", source="quote_o1"),
                 line("o1_installation", "Installation", "installation", installation if shape == "open" else "0", source="quote_o1"),
                 *(line(f"o1_{kind}", kind, kind, "0", source="quote_o1") for kind in rest))
    frame = make_frame([option(O1, "Amber Supply", lines=lines), option(O2, "Cobalt Systems"), option(O3, "Keep handwritten labels", baseline=True)],
                       (criterion("K1", 1, "Prints labels"), criterion("K2", 2, "At most USD 3,000", must=must, limit=Budget("3000", "USD"))))
    attestations = [attest(O1, "K1"), *([attest(O1, "K2", verdict)] if verdict else [])]
    return decide(frame, board([seat(letter, (O1, O2, DEFER, O3)) for letter in "ABC"], attestations=attestations), valuation_date=VALUATION)


INSTALLATION = (("o1_installation", "Installation", Decimal("1000.01")),)
#: The owner's verdict on Amber's must-have budget against each calculator status: Amber's eliminations, the outcome,
#: Amber's readiness when it is chosen, whether rule 8 lists Amber's budget as a crux with a change, the thresholds of
#: that change, and the cost note on it (the calculator's refusal, an owner's verdict that differs from the
#: calculation, or the owner's taking Amber out of the budget).
BUDGET_TABLE = [
    ("pass", None, [], ("consensus", O1), "conditional", False, (), None),
    ("pass", "pass", [], ("consensus", O1), "ready_to_choose", False, (), None),
    ("pass", "not_applicable", [], ("consensus", O1), "ready_to_choose", False, (), None),
    ("pass", "fail", ["1b"], ("consensus", O2), None, False, (), "differs"),
    ("fail", None, ["1a"], ("consensus", O2), None, False, (), None),
    ("fail", "pass", ["1a"], ("consensus", O2), None, False, (), "differs"),
    ("fail", "not_applicable", [], ("consensus", O1), "ready_to_choose", False, (), "outside"),
    ("fail", "fail", ["1a", "1b"], ("consensus", O2), None, False, (), None),
    ("open", None, [], ("consensus", O1), "conditional", True, INSTALLATION, None),
    ("open", "pass", [], ("consensus", O1), "conditional", True, INSTALLATION, None),
    ("open", "not_applicable", [], ("consensus", O1), "ready_to_choose", False, (), None),
    ("open", "fail", ["1b"], ("consensus", O2), None, False, (), None),
    ("unavailable", None, [], ("consensus", O1), "conditional", True, (), "refused"),
    ("unavailable", "pass", [], ("consensus", O1), "conditional", True, (), "refused"),
    ("unavailable", "not_applicable", [], ("consensus", O1), "ready_to_choose", False, (), "refused"),
    ("unavailable", "fail", ["1b"], ("consensus", O2), None, False, (), "refused"),
    ("unpriced", None, [], ("consensus", O1), "conditional", True, (), None),
    ("unpriced", "pass", [], ("consensus", O1), "ready_to_choose", False, (), None),
    ("unpriced", "not_applicable", [], ("consensus", O1), "ready_to_choose", False, (), None),
    ("unpriced", "fail", ["1b"], ("consensus", O2), None, False, (), None),
]
NOTES = {"refused": "Amber Supply: cost calculation unavailable", "differs": "The owner's attestation on Amber Supply's budget differs from its calculation",
         "outside": "The owner attests that “At most USD 3,000” does not apply to Amber Supply, so its calculation does not eliminate it"}


@pytest.mark.parametrize("shape, verdict, rules, outcome, readiness, crux, thresholds, note", BUDGET_TABLE,
                         ids=[f"{shape}-{verdict or 'none'}" for shape, verdict, *_ in BUDGET_TABLE])
def test_the_owners_budget_verdict_against_each_calculator_status(shape, verdict, rules, outcome, readiness, crux, thresholds, note):
    """docs/adr/0024's table: the owner's 'not applicable' takes Amber out of the budget (no rule 1a, settled, no crux);
    the owner's 'pass' does not stop the calculator (rule 1a on a failure, and while the calculator leaves the budget
    open or cannot total the quote, a condition and a crux, with its thresholds); for an unpriced option the owner's
    verdict settles the budget; and the owner's 'fail' eliminates by rule 1b."""
    decision = amber_with(shape, verdict)
    assert [item.rule for item in decision.eliminated if item.option == O1] == rules
    assert decision.outcome == outcome
    assert (decision.readiness if decision.recommended == O1 else None) == readiness
    cruxes = [(item.kind, item.decisive) for item in decision.cruxes if (item.option, item.criterion) == (O1, "K2")]
    changes = [(item.status, item.recommended, item.thresholds) for item in decision.what_would_change if (item.option, item.criterion) == (O1, "K2")]
    assert (cruxes, changes) == (([("unknown", True)], [("consensus", O2, thresholds)]) if crux else ([], []))
    costs = [text for text in decision.notes if not text.startswith("Scope:")]
    assert len(costs) == (note is not None) and all(text.startswith(NOTES[note]) for text in costs)
    scope = "Scope: “At most USD 3,000” does not apply to Amber Supply, where it counts as met."
    assert (scope in decision.notes) == (verdict == "not_applicable")


def test_only_a_not_applicable_on_the_budget_itself_takes_an_option_out_of_it():
    """The owner attests that Amber's labels criterion does not apply to it, but not the budget: Amber's quote is over the
    budget, so rule 1a still eliminates it."""
    lines = (line("o1_upfront", "Upfront", "upfront", "3500", source="quote_o1"),
             *(line(f"o1_{kind}", kind, kind, "0", source="quote_o1") for kind in ("installation", "recurring", "maintenance", "tax_delivery")))
    frame = make_frame([option(O1, "Amber Supply", lines=lines), option(O2, "Cobalt Systems"), option(O3, "Keep handwritten labels", baseline=True)],
                       (criterion("K1", 1, "Prints labels"), criterion("K2", 2, "At most USD 3,000", limit=Budget("3000", "USD"))))
    meeting = board([seat(letter, (O1, O2, DEFER, O3)) for letter in "ABC"], attestations=[attest(O1, "K1", "not_applicable")])
    decision = decide(frame, meeting, valuation_date=VALUATION)
    assert [(item.option, item.rule, item.criterion) for item in decision.eliminated] == [(O1, "1a", "K2")]
    assert decision.outcome == ("consensus", O2)


@pytest.mark.parametrize("shape, verdict", [(shape, verdict) for shape, verdict, *_ in BUDGET_TABLE],
                         ids=[f"{shape}-{verdict or 'none'}" for shape, verdict, *_ in BUDGET_TABLE])
def test_a_preference_budget_eliminates_nothing_needs_no_attestation_and_is_never_resolved_by_rule_8(shape, verdict):
    """The same quotes and owner verdicts against a budget that is a preference: whatever the calculator or the owner
    says of it, nobody is eliminated, the choice is ready (the owner attested Amber's one must-have) and the budget is no
    crux; it only counts in rule 5's scores."""
    decision = amber_with(shape, verdict, must=False)
    assert (decision.eliminated, decision.outcome, decision.readiness) == ((), ("consensus", O1), "ready_to_choose")
    assert [crux for crux in decision.cruxes if crux.criterion == "K2"] == [] and decision.what_would_change == ()


def test_on_a_preference_budget_the_owners_not_applicable_against_a_failing_calculation_is_noted_as_a_difference():
    """On a preference budget, which eliminates nothing, the owner's 'not applicable' against a calculation that fails
    Amber gets the cost note that the owner's attestation differs from the calculation."""
    decision = amber_with("fail", "not_applicable", must=False)
    assert decision.eliminated == ()
    assert [text for text in decision.notes if not text.startswith("Scope:")] == [
        f"{NOTES['differs']}: Amber Supply's 12-month cost, USD 3500.00, exceeds the budget of USD 3000.00."]


@pytest.mark.parametrize("verdict, eliminated", [(None, True), ("pass", True), ("not_applicable", False)], ids=["none", "pass", "not_applicable"])
def test_pricing_the_open_line_at_its_threshold_eliminates_unless_the_owner_took_the_option_out_of_the_budget(verdict, eliminated):
    """Rule 8's change happens: priced at USD 1,000.01 the calculator fails Amber's budget, and rule 1a eliminates Amber
    unless the owner attested that the budget does not apply to it."""
    after = amber_with("open", verdict, installation="1000.01")
    assert ((O1, "1a") in {(item.option, item.rule) for item in after.eliminated}) == eliminated
    assert after.outcome == (("consensus", O2) if eliminated else ("consensus", O1))


@pytest.mark.parametrize("must, limit", [(True, None), (False, None), (True, Budget("3000", "USD")), (False, Budget("3000", "USD"))],
                         ids=["must-have", "preference", "must-have budget", "preference budget"])
def test_a_scope_note_reads_the_same_for_every_kind_of_criterion(must, limit):
    """A criterion that does not apply to one option in the running, whether a must-have, a preference or a budget of
    either kind, gives the one scope note, which names no other pipeline."""
    criteria = (criterion("K1", 1, "Prints labels"), criterion("K2", 2, "Easy to learn", must=must, limit=limit))
    frame = make_frame(three_options(), criteria)
    meeting = board([seat(letter, (O1, O2, DEFER, O3)) for letter in "ABC"], attestations=[attest(O1, "K1"), attest(O1, "K2"), attest(O2, "K2", "not_applicable")])
    decision = decide(frame, meeting, valuation_date=VALUATION)
    assert (decision.outcome, decision.readiness) == (("consensus", O1), "ready_to_choose")
    assert decision.notes == ("Scope: “Easy to learn” does not apply to Cobalt Systems, where it counts as met.",)


def test_pricing_an_open_line_can_still_change_a_ready_decisions_readiness_through_rule_5():
    """Pricing an open line keeps a ready decision's recommended option here, and its consensus, but rule 5 can still
    move: with the budget a preference, Cobalt's installation priced at 0 or USD 1,000 settles Cobalt's budget as met, so
    the owner's ranked criteria point to Cobalt and the choice becomes conditional; Amber's priced at USD 100,000 fails
    Amber's."""
    criteria = (criterion("K1", 1, "Prints labels"), criterion("K2", 2, "Within budget", must=False, limit=Budget("3000", "USD")))

    def frame_with(amber="?", cobalt="?"):
        return make_frame([option(O1, "Amber Supply", lines=quote(O1, "quote_o1", upfront="1000", installation=amber)),
                           option(O2, "Cobalt Systems", lines=quote(O2, "quote_o2", upfront="1000", installation=cobalt)),
                           option(O3, "Keep handwritten labels", baseline=True)], criteria)

    meeting = board([seat(letter, (O1, O2, DEFER, O3)) for letter in "ABC"], agree("AB", O2, "K1", "pass"), attestations=[attest(O1, "K1")])
    ready = decide(frame_with(), meeting, valuation_date=VALUATION)
    assert (ready.outcome, ready.readiness) == (("consensus", O1), "ready_to_choose")
    for priced in ({"cobalt": "0"}, {"cobalt": "1000"}, {"amber": "100000"}):
        after = decide(frame_with(**priced), meeting, valuation_date=VALUATION)
        assert (after.outcome, after.readiness) == (("consensus", O1), "conditional"), priced
        assert after.reasons == ("Your ranked criteria point to Cobalt Systems; the advisers' overall judgment points to Amber Supply.",)


def taxed(cap: str, percent: str | None, quantity: str = "1"):
    """Cobalt's USD 100 upfront line and its installation, still open, perhaps taxed or charged a fractional quantity."""
    lines = (line("o2_upfront", "Upfront", "upfront", "100", source="quote_o2"),
             line("o2_installation", "Installation", "installation", None, source="quote_o2", quantity=quantity),
             *(line(f"o2_{kind}", kind, kind, None, status="not_applicable", source="quote_o2") for kind in ("recurring", "maintenance", "tax_delivery")))
    taxes = (TaxRate(id="tax_o2", label="Sales tax", percent=percent, applies_to=["o2_installation"], source_ref="quote_o2",
                     rate_date=date(2026, 12, 1)),) if percent else ()
    return make_frame([option(O1, "Amber Supply"), FrameOption(O2, "Cobalt Systems", "candidate", lines, taxes),
                       option(O3, "Keep handwritten labels", baseline=True)], (criterion("K1", 1, "Within budget", limit=Budget(cap, "USD")),))


@pytest.mark.parametrize("cap, percent, quantity, least", [("1000.00", "7", "1", "841.13"), ("1003.37", "8.25", "1", "834.53"),
                                                            ("1000.00", None, "0.25", "3600.03"), ("1000", None, "1", "900.01")],
                         ids=["tax-7", "tax-8.25", "quantity-0.25", "untaxed"])
def test_the_budget_threshold_is_the_least_failing_amount_with_tax_or_a_fractional_quantity(cap, percent, quantity, least):
    """The calculator rounds the total half-even to the cent, so with a taxed line or a fractional quantity one cent less
    than the first estimate can already fail: 100 + 841.13 x 1.07 = 1000.0091, which rounds to 1000.01. The threshold is
    the least amount at which the calculator fails the budget, and one cent less does not."""
    frame = taxed(cap, percent, quantity)
    seats = [seat(letter, (O2, O1, DEFER, O3)) for letter in "ABC"]
    decision = decide(frame, board(seats), valuation_date=VALUATION)
    [check] = [item for item in decision.costs if item.option == O2]
    assert check.status == "open" and check.thresholds == (("o2_installation", "Installation", Decimal(least)),)
    for amount, fails in ((Decimal(least), True), (Decimal(least) - Decimal("0.01"), False)):
        lines = tuple(item.model_copy(update={"amount": format(amount, "f"), "unknown_reason": None}) if item.id == "o2_installation" else item
                      for item in frame.option(O2).cost_lines)
        repriced = replace(frame, options=(frame.option(O1), replace(frame.option(O2), cost_lines=lines), frame.option(O3)))
        after = decide(repriced, board(seats), valuation_date=VALUATION)
        assert ((O2, "1a") in {(item.option, item.rule) for item in after.eliminated}) == fails


def test_a_charge_no_amount_a_line_can_hold_makes_fail_has_no_threshold():
    """A USD 1,000,000,000,000 budget against an open line charged 0.000001 times: only an amount above the
    LINE_AMOUNT_LIMIT of a quote line could break it, so the calculator names no threshold for it."""
    lines = (line("o1_upfront", "Upfront", "upfront", None, source="quote_o1", quantity="0.000001"),
             *(line(f"o1_{kind}", kind, kind, "0", source="quote_o1") for kind in ("recurring", "installation", "maintenance", "tax_delivery")))
    frame = make_frame([option(O1, "Amber Supply", lines=lines), option(O2, "Cobalt Systems"), option(O3, "Keep handwritten labels", baseline=True)],
                       (criterion("K1", 1, "Within budget", limit=Budget("1000000000000", "USD")),))
    [check] = decide(frame, board([seat(letter, (O1, O2, DEFER, O3)) for letter in "ABC"]), valuation_date=VALUATION).costs
    assert (check.status, check.thresholds) == ("open", ())
    assert check.reason == "Amber Supply's 12-month cost is not settled against the budget of USD 1000000000000.00: Upfront (Quoted separately)."


def test_a_preference_budget_the_calculator_fails_never_eliminates():
    """Rule 1a eliminates only on a must-have budget: with no owner's verdict on it, a preference budget the calculator
    fails is a failed cell, worth 0 in rule 5."""
    criteria = (criterion("K1", 1, "Prints 4-inch labels", must=False), criterion("K2", 2, "Within USD 1,000", must=False, limit=Budget("1000", "USD")))
    priced = tuple(line(f"o1_{kind}", kind, kind, "1500" if kind == "upfront" else "0", source="quote_o1")
                   for kind in ("upfront", "recurring", "installation", "maintenance", "tax_delivery"))
    frame = make_frame([option(O1, "Amber Supply", lines=priced), option(O2, "Cobalt Systems"), option(O3, "Keep handwritten labels", baseline=True)],
                       criteria)
    decision = decide(frame, board([seat(letter, (O1, O2, DEFER, O3)) for letter in "ABC"]), valuation_date=VALUATION)
    assert decision.eliminated == () and decision.outcome == ("consensus", O1)
    assert [check.status for check in decision.costs] == ["fail"]
    assert next((cell.value, cell.basis) for cell in decision.matrix if (cell.option, cell.criterion) == (O1, "K2")) == ("fail", "calculation")
    assert dict(decision.scores)[O1] == Fraction(3, 4) * Fraction(1, 2) + Fraction(1, 4) * 0


@pytest.mark.parametrize("readings, kind", [((reading("A", O1, "K1", "pass"), reading("B", O1, "K1", "fail")), "contested"),
                                            ((reading("A", O1, "K1", "pass"), reading("B", O1, "K1", "pass", evidence="unverified")), "single")],
                         ids=["contested", "single"])
def test_a_contested_or_single_must_have_keeps_the_chosen_option_conditional(readings, kind):
    """Every other must-have of the chosen option is attested; the one left open is contested, or rests on one counted
    reading (seat B's reading there has no evidence, so it does not count). Its crux is the reason the choice is not ready,
    and the attestation gate adds no sentence of its own for that cell."""
    frame = make_frame(three_options(), TWO)
    seats = [seat(letter, (O1, O2, DEFER, O3)) for letter in "ABC"]
    decision = decide(frame, board(seats, readings, attestations=[attest(O1, "K2")]), valuation_date=VALUATION)
    assert (decision.status, decision.recommended, decision.readiness) == ("consensus", O1, "conditional")
    [crux] = decision.cruxes
    assert (crux.kind, crux.option, crux.criterion, crux.decisive) == (kind, O1, "K1", True)
    assert decision.reasons == (crux.text,)
    if kind == "single":
        assert crux.text == ("Amber Supply: only seat A's reading of “Prints 4-inch labels” counts, as met, and one reading alone never settles "
                             "a cell or eliminates an option.")


def test_a_borda_tie_between_the_strongest_cases_goes_to_frame_order():
    """A split whose second-strongest case is a Borda tie between Cobalt and the baseline: the one listed first in the
    Frame is named."""
    frame = make_frame(three_options(), TWO)
    seats = [seat("A", (O1, O2, O3, DEFER)), seat("B", (O2, O1, O3, DEFER)), seat("C", (O3, DEFER, O1, O2))]
    decision = decide(frame, board(seats), valuation_date=VALUATION)
    assert decision.status == "split" and decision.borda == ((O1, 6), (O2, 5), (O3, 5), (DEFER, 2))
    assert decision.strongest == (O1, O2)


@pytest.mark.parametrize("decisive", [False, True])
def test_only_a_decisive_frame_unknown_on_the_choice_is_a_condition(decisive):
    question = "Will the new site's lease be signed before March?"
    frame = make_frame(three_options(), TWO, unknowns=[Unknown("U1", question, decisive=decisive)])
    seats = [seat(letter, (O2, O1, DEFER, O3)) for letter in "ABC"]
    decision = decide(frame, board(seats, attestations=[attest(O2, "K1"), attest(O2, "K2")]), valuation_date=VALUATION)
    assert decision.recommended == O2 and question in decision.next_evidence
    assert decision.reasons == ((f"Unknown U1: {question}",) if decisive else (READY_REASON,))
    assert decision.readiness == ("conditional" if decisive else "ready_to_choose")


def budget_frame(first_lines=()):
    """A must-have budget, with Amber unpriced (or priced by ``first_lines``) and the other options unpriced."""
    return make_frame([option(O1, "Amber Supply", lines=first_lines), option(O2, "Cobalt Systems"), option(O3, "Keep handwritten labels", baseline=True)],
                      (criterion("K1", 1, "Within budget", limit=Budget("3000", "USD")),))


def test_a_budget_the_calculator_cannot_check_names_what_would_settle_it():
    """With no quote lines, a budget stays open until the owner attests it; on lines the calculator refuses, the owner's
    'pass' still waits for the calculation."""
    seats = [seat(letter, (O1, O2, DEFER, O3)) for letter in "ABC"]
    unpriced = decide(budget_frame(), board(seats), valuation_date=VALUATION)
    assert unpriced.reasons == ("Amber Supply has no quote lines, so the calculation cannot check “Within budget”.",)
    assert unpriced.next_evidence == ("Its quote lines, or the owner's attestation: Amber Supply has no quote lines, so the calculation cannot check "
                                      "“Within budget”.",)
    assert decide(budget_frame(), board(seats, attestations=[attest(O1, "K1")]), valuation_date=VALUATION).readiness == "ready_to_choose"
    euro = (line("o1_upfront", "Upfront", "upfront", "900", source="quote_o1").model_copy(update={"currency": "EUR"}),
            *(line(f"o1_{kind}", kind, kind, "0", source="quote_o1") for kind in ("recurring", "installation", "maintenance", "tax_delivery")))
    refused = decide(budget_frame(euro), board(seats), valuation_date=VALUATION)
    reason = refused.costs[0].reason
    assert refused.costs[0].status == "unavailable" and reason.startswith("Amber Supply: cost calculation unavailable: Currency conversion requires")
    assert refused.reasons == (reason,) and refused.notes == (reason,)
    assert refused.next_evidence == (f"Quote lines the calculator can total: {reason}",)
    attested = decide(budget_frame(euro), board(seats, attestations=[attest(O1, "K1")]), valuation_date=VALUATION)
    assert attested.reasons == (f"Amber Supply: the owner's attestation that it meets “Within budget” waits for the calculation to settle it. {reason}",)


@pytest.mark.parametrize("shape", ["open", "unavailable"])
def test_a_rivals_budget_the_owner_attests_while_its_price_is_open_is_a_crux(shape):
    """A split: seat A ranks Amber first, B Cobalt and C the baseline, and the owner attests every cell. Cobalt's
    installation is quoted separately (open), or its upfront price is in euros with no exchange rate (unavailable), so the
    owner's 'pass' on its budget waits for the calculation. Should the calculation fail it, rule 1a eliminates Cobalt,
    seat B's vote moves to Amber and Amber has a majority, so rule 8 lists Cobalt's budget, with the thresholds there
    are; priced at its threshold, the vote becomes that majority."""
    criteria = (criterion("K1", 1, "Prints 4-inch labels"), criterion("K2", 2, "At most USD 3,000", limit=Budget("3000", "USD")))
    cobalt = quote(O2, "quote_o2", upfront="2000", recurring="0", installation="?" if shape == "open" else "0", maintenance="0", tax_delivery="0")
    if shape == "unavailable":
        cobalt = (cobalt[0].model_copy(update={"currency": "EUR"}), *cobalt[1:])
    frame = make_frame([option(O1, "Amber Supply"), option(O2, "Cobalt Systems", lines=cobalt), option(O3, "Keep handwritten labels", baseline=True)],
                       criteria)
    seats = [seat("A", (O1, O2, O3, DEFER)), seat("B", (O2, O1, O3, DEFER)), seat("C", (O3, O2, O1, DEFER))]
    meeting = board(seats, attestations=[attest(option_id, key) for option_id in (O1, O2, O3) for key in ("K1", "K2")])
    decision = decide(frame, meeting, valuation_date=VALUATION)
    assert decision.outcome == ("split", None)
    [crux] = decision.cruxes
    settle = "a current quote for the open lines" if shape == "open" else "quote lines the calculator can total"
    assert (crux.kind, crux.option, crux.criterion, crux.decisive, crux.settle) == ("unknown", O2, "K2", True, settle)
    assert crux.text.startswith("Cobalt Systems: the owner's attestation that it meets “At most USD 3,000” waits for the calculation to settle it.")
    [change] = decision.what_would_change
    thresholds = (("o2_installation", "Installation", Decimal("1000.01")),) if shape == "open" else ()
    assert (change.crux, change.status, change.recommended, change.thresholds) == (crux.id, "majority", O1, thresholds)
    assert decision.reasons[0].endswith(f"The first crux: {crux.text}")
    if shape == "open":
        after = decide(priced_at(frame, O2, "o2_installation", "1000.01"), meeting, valuation_date=VALUATION)
        assert after.outcome == ("majority", O1) and [(item.option, item.rule) for item in after.eliminated] == [(O2, "1a")]


def cobalt_check(lines, cap: str, rates=()):
    """Cobalt's cost check against a budget of ``cap`` US dollars."""
    frame = make_frame([option(O1, "Amber Supply"), FrameOption(O2, "Cobalt Systems", "candidate", tuple(lines), (), tuple(rates)),
                        option(O3, "Keep handwritten labels", baseline=True)], (criterion("K1", 1, "Within budget", limit=Budget(cap, "USD")),))
    decision = decide(frame, board([seat(letter, (O2, O1, DEFER, O3)) for letter in "ABC"]), valuation_date=VALUATION)
    return frame, next(item for item in decision.costs if item.option == O2)


def test_only_one_priced_charge_in_the_totals_currency_gets_a_threshold():
    """Rule 8 names a threshold only for an open entry that is one priced charge line in the total's currency, while the
    quote has a lowest possible total. An open line in euros counts only through its exchange rate, so it has none,
    though EUR 818.19 of it breaks a USD 1,000 budget; so has the renewal of an expired quote that covered two priced
    lines; the renewal of one that covered one priced line has one; and while a discount is open the total has no lowest
    value, so no entry has one."""
    rest = [line(f"o2_{kind}", kind, kind, None, status="not_applicable", source="quote_o2") for kind in ("recurring", "maintenance", "tax_delivery")]
    upfront = line("o2_upfront", "Upfront", "upfront", "100", source="quote_o2")
    euro = line("o2_installation", "Installation", "installation", None, source="quote_o2").model_copy(update={"currency": "EUR"})
    rate = ExchangeRate(id="ecb", label="ECB reference rate", from_currency="EUR", to_currency="USD", rate="1.1", rate_date=date(2026, 12, 8),
                        source_ref="ecb_page")
    frame, check = cobalt_check([upfront, euro, *rest], "1000", [rate])
    assert (check.status, check.thresholds) == ("open", ())
    for amount, status in (("818.19", "fail"), ("818.18", "pass")):
        [after] = [item for item in decide(priced_at(frame, O2, "o2_installation", amount), board([seat(letter, (O2, O1, DEFER, O3)) for letter in "ABC"]),
                                           valuation_date=VALUATION).costs if item.option == O2]
        assert after.status == status
    expired = {"quote_valid_until": date(2026, 12, 7)}
    others = [line(f"o2_{kind}", kind, kind, "0", frequency=frequency, source="quote_o2b") for kind, frequency in
              (("recurring", "monthly"), ("maintenance", "monthly"), ("tax_delivery", "once"))]
    both = [line("o2_upfront", "Upfront", "upfront", "1000", source="quote_o2", **expired),
            line("o2_installation", "Installation", "installation", "200", source="quote_o2", **expired), *others]
    _, check = cobalt_check(both, "3000")
    assert (check.status, check.thresholds) == ("open", ())
    assert check.reason == ("Cobalt Systems's 12-month cost is not settled against the budget of USD 3000.00: Upfront, Installation (quote expired "
                            "2026-12-07).")
    one = [both[0], both[1].model_copy(update={"quote_valid_until": None}), *others]
    _, check = cobalt_check(one, "3000")
    assert (check.status, check.thresholds) == ("open", (("o2_upfront", "Upfront", Decimal("2800.01")),))
    discount = [upfront, line("o2_installation", "Installation", "installation", None, source="quote_o2"),
                line("o2_discount", "Discount", "discount", None, source="quote_o2"), *rest]
    _, check = cobalt_check(discount, "1000")
    assert (check.status, check.lower, check.upper, check.thresholds) == ("open", None, None, ())
    # A line the quote excludes is priced like an unknown one, and a standard category with no line takes no threshold.
    excluded = [upfront, line("o2_installation", "Installation", "installation", None, source="quote_o2", status="excluded"), *rest[:2]]
    frame, check = cobalt_check(excluded, "1000")
    assert (check.status, check.thresholds) == ("open", (("o2_installation", "Installation", Decimal("900.01")),))
    assert check.reason == ("Cobalt Systems's 12-month cost is not settled against the budget of USD 1000.00: Installation (excluded from the "
                            "quote); no tax delivery line. At USD 900.01 or more for Installation, it fails the budget whatever else is still open.")
    _, after = cobalt_check(priced_at(frame, O2, "o2_installation", "900.01").option(O2).cost_lines, "1000")
    assert after.status == "fail"


def test_an_open_charge_that_starts_after_the_horizon_has_no_threshold():
    """Cobalt's installation is still open but starts in month 13 of the 12-month horizon, so none of it is charged
    there: the budget stays open, with no threshold for that line."""
    upfront = line("o2_upfront", "Upfront", "upfront", "100", source="quote_o2")
    late = line("o2_installation", "Installation", "installation", None, source="quote_o2", start_month=13)
    rest = [line(f"o2_{kind}", kind, kind, "0", frequency=frequency, source="quote_o2") for kind, frequency in
            (("recurring", "monthly"), ("maintenance", "monthly"), ("tax_delivery", "once"))]
    _, check = cobalt_check([upfront, late, *rest], "1000")
    assert (check.status, check.lower, check.thresholds) == ("open", Decimal("100.00"), ())


def test_a_known_unknown_counts_whichever_seat_raised_it_and_never_votes():
    """A known unknown is information, never a vote: one on the chosen option keeps the choice from being ready whether a
    voting seat, an assigned advocate or a seat without a final position raised it, and the vote is the same. One about a
    rival, from a seat or as a decisive Frame unknown, leaves the choice ready and is listed as next evidence."""
    frame = make_frame(three_options(), (criterion("K1", 1, "Prints 4-inch labels"),))
    seats = [*(seat(letter, (O1, O2, DEFER, O3)) for letter in "ABC"), seat("D", (O2, O1, DEFER, O3), duty="advocate"), seat("E", None)]
    text = "Lead time not confirmed"
    for raiser in ("A", "D", "E"):
        decision = decide(frame, board(seats, attestations=[attest(O1, "K1")], unknowns=[KnownUnknown("N1", text, raiser, O1)]),
                          valuation_date=VALUATION)
        assert (decision.outcome, decision.agreement, decision.not_voting) == (("consensus", O1), "3-0", ("D", "E"))
        assert (decision.readiness, decision.reasons) == ("conditional", (f"Known unknown (seat {raiser}): {text}",))
    rival = decide(frame, board(seats, attestations=[attest(O1, "K1")], unknowns=[KnownUnknown("N1", text, "A", O2)]), valuation_date=VALUATION)
    assert (rival.outcome, rival.readiness, rival.next_evidence) == (("consensus", O1), "ready_to_choose", (text,))
    question = "Will Cobalt's lease be signed?"
    flagged = make_frame(three_options(), (criterion("K1", 1, "Prints 4-inch labels"),), unknowns=[Unknown("U1", question, True, O2)])
    decision = decide(flagged, board(seats, attestations=[attest(O1, "K1")]), valuation_date=VALUATION)
    assert (decision.outcome, decision.readiness, decision.next_evidence) == (("consensus", O1), "ready_to_choose", (question,))


#: An unknown by the option and the criterion it names, and what is left of it once the owner has attested these options on K2: whether
#: it is a condition of choosing O1, and whether it is still next evidence.
ANSWERED = {
    (O1, "K2"): {(): (True, True), (O1,): (False, False), (O2,): (True, True)},
    (O2, "K2"): {(): (False, True), (O1,): (False, True), (O2,): (False, False)},
    (None, "K2"): {(): (True, True), (O1,): (False, True), (O2,): (True, True), (O1, O2): (False, True), (O1, O2, O3): (False, False)},
    (O1, None): {(): (True, True), (O1,): (True, True), (O2,): (True, True), (O1, O2, O3): (True, True)}}


def test_an_unknown_is_answered_once_the_owner_attests_what_it_is_about():
    """A seat's unknown or the owner's own, and any verdict: the owner's word on the chosen option's criterion lifts the condition, and
    the question is no longer asked once each option it is about is attested: the one it names or, when it names none, every option,
    the baseline included. One that names no criterion is answered by no attestation."""
    text, criteria = "Whether it works with our software", (TWO[0], criterion("K2", 2, "Works with our shipping software", must=False))
    seats, found = [seat(letter, (O1, O2, DEFER, O3)) for letter in "ABC"], {}
    for about, rows in ANSWERED.items():
        for attested in rows:
            for verdict in ("pass", "not_applicable", "fail") if attested else (None,):
                given = [attest(O1, "K1"), *(attest(option_id, "K2", verdict) for option_id in attested)]
                seen = [decide(make_frame(three_options(), criteria), board(seats, attestations=given, unknowns=[KnownUnknown("A-U1", text, "A", *about)]), valuation_date=VALUATION),
                        decide(make_frame(three_options(), criteria, unknowns=[Unknown("U1", text, True, *about)]), board(seats, attestations=given), valuation_date=VALUATION)]
                found[(about, attested, verdict)] = [(any(text in item for item in decision.conditions), any(text in item for item in decision.reasons),
                                                      text in decision.next_evidence) for decision in seen]
                if (about, attested, verdict) == ((O1, "K2"), (O1,), "pass"):
                    assert [(decision.readiness, decision.reasons) for decision in seen] == [("ready_to_choose", (READY_REASON,))] * 2
    assert found == {key: [(condition, condition, evidence)] * 2 for key in found for condition, evidence in [ANSWERED[key[0]][key[1]]]} and len(found) == 37


def test_a_meeting_that_needs_evidence_leads_with_the_first_question_the_owner_has_not_answered():
    amber, cobalt = "Does Amber print 4-inch labels?", "Does Cobalt work with our software?"
    each, lease = "Which of them work with our software?", "When does the lease end?"
    frame = make_frame(three_options(), TWO, unknowns=[Unknown("U1", amber, True, O1, "K1")])
    seats = [seat("A", (DEFER, O1, O2, O3)), seat("B", (DEFER, O2, O1, O3)), seat("C", (O1, DEFER, O2, O3))]
    unknowns = [KnownUnknown("A-U1", cobalt, "A", O2, "K2"), KnownUnknown("A-U2", each, "A", None, "K2"), KnownUnknown("B-U1", lease, "B")]
    given, leads = [], []
    for attested in ((), (O1, "K1"), (O2, "K2"), (O1, "K2"), (O3, "K2")):
        given += [attest(*attested)] if attested else []
        decision = decide(frame, board(seats, attestations=given, unknowns=unknowns), valuation_date=VALUATION)
        assert decision.status == "needs_evidence"
        leads.append(decision.reasons[0].partition(" The question to settle first: ")[2])
    assert leads == [amber, cobalt, each, each, lease]


def test_an_incomplete_quote_whose_highest_total_equals_the_budget_passes_it():
    """Amber's USD 3,000 upfront line, with a loyalty discount still open: its highest possible total is exactly the
    USD 3,000 budget, which it is within."""
    lines = (*quote(O1, "quote_o1", upfront="3000", recurring="0", installation="0", maintenance="0", tax_delivery="0"),
             line("o1_discount", "Loyalty discount", "discount", None, source="quote_o1"))
    frame = make_frame([option(O1, "Amber Supply", lines=lines), option(O2, "Cobalt Systems"), option(O3, "Keep handwritten labels", baseline=True)],
                       (criterion("K1", 1, "At most USD 3,000", limit=Budget("3000", "USD")),))
    [check] = decide(frame, board([seat(letter, (O1, O2, DEFER, O3)) for letter in "ABC"]), valuation_date=VALUATION).costs
    assert (check.status, check.total, check.lower, check.upper) == ("pass", None, None, Decimal("3000.00"))
    assert check.reason == ("Even the highest possible 12-month cost of Amber Supply, USD 3000.00, is within the budget of USD 3000.00: its current "
                            "priced lines total that, and nothing still open can raise it.")


def test_a_crux_that_only_turns_a_majority_into_a_consensus_is_not_decisive():
    """Seats A and B rank Amber first and C Cobalt; Cobalt's labels are unknown. If Cobalt fails them, seat C's vote moves to
    Amber: the status becomes a consensus, but the recommended option is the same, so the crux is not decisive and the
    choice is ready."""
    frame = make_frame(three_options(), (criterion("K1", 1, "Prints 4-inch labels"),))
    seats = [seat("A", (O1, O2, DEFER, O3)), seat("B", (O1, O2, DEFER, O3)), seat("C", (O2, O1, DEFER, O3))]
    decision = decide(frame, board(seats, attestations=[attest(O1, "K1"), attest(O3, "K1")]), valuation_date=VALUATION)
    assert (decision.outcome, decision.readiness) == (("majority", O1), "ready_to_choose")
    [crux] = decision.cruxes
    assert (crux.kind, crux.option, crux.criterion, crux.decisive) == ("unknown", O2, "K1", False)
    assert [(change.status, change.recommended) for change in decision.what_would_change] == [("consensus", O1)]


def test_no_scope_note_when_a_criterion_applies_to_no_feasible_option():
    """A criterion that does not apply to any option in the running scopes nothing, so no note is given."""
    criteria = (criterion("K1", 1, "Prints 4-inch labels"), criterion("K2", 2, "Ships within 10 days"))
    attestations = [attest(O1, "K1"), *(attest(option_id, "K2", "not_applicable") for option_id in (O1, O2, O3))]
    decision = decide(make_frame(three_options(), criteria), board([seat(letter, (O1, O2, DEFER, O3)) for letter in "ABC"], attestations=attestations),
                      valuation_date=VALUATION)
    assert (decision.outcome, decision.readiness, decision.notes) == (("consensus", O1), "ready_to_choose", ())


def test_a_split_names_only_an_open_cell_as_its_crux():
    """A split with every must-have attested: the owner's 'pass' on Cobalt overturns the reading seat A cited as decisive.
    That is a crux, but not an open cell, so the split's lead names no crux."""
    frame = make_frame(three_options(), (criterion("K1", 1, "Prints 4-inch labels"),))
    seats = [seat("A", (O1, O2, O3, DEFER), decisive=((O2, "K1"),)), seat("B", (O2, O1, O3, DEFER)), seat("C", (O3, O2, O1, DEFER))]
    meeting = board(seats, [reading("A", O2, "K1", "fail")], attestations=[attest(option_id, "K1") for option_id in (O1, O2, O3)])
    decision = decide(frame, meeting, valuation_date=VALUATION)
    assert decision.outcome == ("split", None)
    assert [(crux.kind, crux.option) for crux in decision.cruxes] == [("owner_overturn", O2)]
    assert decision.reasons == ("The advisers are split: no option has a majority of the votes. The two strongest cases by Borda count are "
                                "Cobalt Systems and Amber Supply.",)
