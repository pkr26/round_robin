"""board-decision-v2's properties (rd-2-decide-rule acceptance 1; IMPROVEMENT_PLAN 6 A1.1).

Each property runs on 2,000 derandomized Hypothesis examples drawn by the strategies of council_support.py and of this
module; the examples given with @example pin cases a fixed example set might not draw, and event() labels count how often
the cases a claim is about occur.

The seven A1.1 properties: the decision is invariant under permutations of seat letters, vendors, peer order and arrival
order; no single seat overturns a 2-1 majority without a rule-1 elimination; an unsupported objection or verdict never
eliminates and never changes the status or the option (and taking the evidence away from failing readings never adds
an elimination, from met readings never removes one); an owner "fail" on a must-have always eliminates that option; a
document from a rival party never eliminates an option; a known unknown yields a condition and never a further round; and
assigned advocates never vote. Then: no_feasible_option only when rule 1 eliminates every option, never by one seat's
verdicts; what_would_change lists exactly the crux resolutions that change the status or the option, checked by brute
force: each open cell attested both ways, and each budget unsettled_budgets returns failed by the owner and priced at
each of its thresholds, each decided again from scratch; a ready decision has every must-have of its option attested and
no decisive crux; pricing any current open line (an unknown amount, or a line the quote excludes) of a ready decision
never changes its option or takes its status out of consensus or majority; an owner's "not applicable" on a budget keeps
rule 1a off that option, now and with any of its open lines priced at USD 100,000; each budget threshold is the least
amount at which the calculator fails the budget; thresholds are named only for the open entries that are one priced
charge line in the total's currency, and such an entry with none does not fail the budget even at LINE_AMOUNT_LIMIT; the
rank-order-centroid weights of one to twelve ranked criteria sum to 1 and fall with rank; DEFER with strictly the most
first places gives needs_evidence; the status follows rule 4 as an independent oracle computes it from the seats'
rankings; a seat's lean changes nothing but the Decision's lean and the Board's hash; cells' reasons and positions'
statements that state no number or other numbers change nothing but the Board's hash and the dissenting seats' statements
(ADR 0025); and a caller's decimal context of one digit, with exponent limits of 0, that traps every signal changes no
Decision.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import date
import decimal
from decimal import Decimal
from fractions import Fraction
import random as stdlib_random

from hypothesis import HealthCheck, assume, event, example, given, settings, strategies as st

from round_robin.deliberation.board import Board, KnownUnknown, Position
from round_robin.deliberation.decide import decide
from round_robin.deliberation.vote import roc_weights
from round_robin.domain.calculator import LINE_AMOUNT_LIMIT, TaxRate, cost_bounds
from round_robin.domain.frame import DEFER, Budget, FrameOption, Unknown

from backend.tests.council.council_support import (VALUATION, attest, board, budget_meetings, claims, criterion, frames, label_printer, leans, line,
                                                   make_frame, meetings, option, priced_meetings, quote, reading, ready_meetings, seat)

PROPERTY = settings(max_examples=2000, deadline=None, derandomize=True,
                    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large, HealthCheck.filter_too_much])
ANY_MEETING = st.one_of(meetings(), priced_meetings())


def run(frame, current):
    return decide(frame, current, valuation_date=VALUATION)


def projection(decision, mapping=None):
    """Everything a decision says but the Board's hash, with seat letters mapped through ``mapping`` and seat-ordered
    parts sorted; free text is compared only by how many items hold it, because it names seats by letter."""
    mapping = mapping or {}

    def letters(values):
        return tuple(sorted(mapping.get(value, value) for value in values))

    return (decision.rule_version, decision.status, decision.recommended, decision.agreement,
            tuple(sorted((mapping.get(letter, letter), top) for letter, top in decision.tops)), decision.tally, decision.borda, decision.strongest,
            tuple(sorted((mapping.get(item.seat, item.seat), item.lens, item.top, item.statement) for item in decision.minority)),
            letters(decision.not_voting), tuple((item.option, item.rule, item.criterion) for item in decision.eliminated),
            tuple((cell.option, cell.criterion, cell.value, cell.basis, letters(cell.met_by), letters(cell.failed_by)) for cell in decision.matrix),
            decision.costs, decision.weights, decision.scores, tuple((crux.id, crux.kind, crux.option, crux.criterion, crux.decisive) for crux in decision.cruxes),
            tuple((item.crux, item.option, item.criterion, item.resolution, item.status, item.recommended, item.thresholds)
                  for item in decision.what_would_change),
            decision.verify, decision.readiness, len(decision.reasons), len(decision.notes), len(decision.next_evidence),
            decision.decision_valid_through, decision.lean,
            tuple(sorted((mapping.get(letter, letter), option_id, criterion_id, why) for letter, option_id, criterion_id, why in decision.set_aside)))


def without(decision, *names):
    """The decision with the named fields blanked, to compare everything else."""
    return replace(decision, **{name: None for name in names})


# --- the seven A1.1 properties ----------------------------------------------------------------------------------------


def two_budget_attestations():
    """Two owner 'fail' attestations on budgets the calculator passes, each giving a cost note."""
    priced = [option(identity, label, lines=quote(identity, f"quote_{identity.lower()}", upfront=upfront, recurring="0", installation="0",
                                                  maintenance="0", tax_delivery="0"))
              for identity, label, upfront in (("O2", "Cobalt Systems", "1200"), ("O1", "Amber Supply", "1000"))]
    frame = make_frame([*priced, option("O3", "Keep", baseline=True)], [criterion("K1", 1, "Within budget", limit=Budget("3000", "USD"))])
    seats = [seat(letter, ("O1", "O2", DEFER, "O3")) for letter in "ABC"]
    return frame, board(seats, attestations=[attest("O1", "K1", "fail"), attest("O2", "K1", "fail")])


@PROPERTY
@given(ANY_MEETING, st.randoms(use_true_random=False))
@example(two_budget_attestations(), stdlib_random.Random(1))
def test_the_decision_and_the_board_hash_are_invariant_under_arrival_order(meeting, random):
    frame, current = meeting
    shuffled = Board(*(tuple(random.sample(list(part), len(part)))
                       for part in (current.seats, current.cells, current.verifications, current.attestations, current.unknowns)))
    assert run(frame, shuffled) == run(frame, current)


@PROPERTY
@given(ANY_MEETING, st.randoms(use_true_random=False))
def test_the_decision_is_invariant_under_seat_letters_vendors_and_peer_order(meeting, random):
    frame, current = meeting
    letters = [item.letter for item in current.seats]
    mapping = dict(zip(letters, random.sample("FGHIJKLMNPQRSTUVWXY", len(letters))))
    vendors = random.sample([item.vendor for item in current.seats], len(letters))
    seats = tuple(replace(item, letter=mapping[item.letter], vendor=vendor, peer_order=tuple(random.sample(sorted(mapping.values()), len(letters))))
                  for item, vendor in zip(current.seats, vendors))
    relabelled = Board(seats, tuple(replace(cell, seat=mapping[cell.seat]) for cell in current.cells), current.verifications, current.attestations,
                       tuple(replace(item, raised_by=mapping[item.raised_by]) for item in current.unknowns))
    assert projection(run(frame, relabelled)) == projection(run(frame, current), mapping)
    # Vendors and peer order alone change nothing but the Board's hash.
    same_letters = replace(current, seats=tuple(replace(item, vendor=vendor, peer_order=tuple(reversed(letters))) for item, vendor in zip(current.seats, vendors)))
    assert without(run(frame, same_letters), "board_sha256") == without(run(frame, current), "board_sha256")


@st.composite
def majorities(draw):
    """Three voting seats: A and B rank one option first, C (the dissenter) another."""
    frame = draw(frames(max_options=4, max_criteria=3))
    winner = draw(st.sampled_from(frame.option_ids))
    other = draw(st.sampled_from([item for item in frame.option_ids if item != winner]))
    rankings = [(winner, *draw(st.permutations([item for item in frame.alternatives if item != winner]))) for _ in "AB"]
    rankings.append((other, *draw(st.permutations([item for item in frame.alternatives if item != other]))))
    return frame, board([seat(letter, ranking) for letter, ranking in zip("ABC", rankings)], draw(claims(frame, "ABC")))


@PROPERTY
@given(majorities(), st.data())
def test_no_single_seat_overturns_a_two_to_one_majority_without_a_rule_1_elimination(case, data):
    frame, current = case
    base = run(frame, current)
    assume(base.status == "majority" and base.agreement == "2-1")
    dissenter = next(letter for letter, top in base.tops if top != base.recommended)
    letter = data.draw(st.sampled_from((dissenter, dissenter, "A", "B")))
    # The dissenter may change its position and its readings; any other seat only its readings.
    ranking = data.draw(st.permutations(frame.alternatives)) if letter == dissenter else None
    seats = tuple(replace(item, position=replace(item.position, ranking=tuple(ranking))) if ranking and item.letter == letter else item
                  for item in current.seats)
    cells = (*(cell for cell in current.cells if cell.seat != letter), *data.draw(claims(frame, letter)))
    after = run(frame, replace(current, seats=seats, cells=tuple(cells)))
    if after.eliminated_options == base.eliminated_options:
        assert after.recommended == base.recommended
        assert after.status in ("majority", "consensus")


@PROPERTY
@given(ANY_MEETING, st.data())
def test_an_unsupported_objection_or_verdict_never_eliminates_and_never_changes_the_status_or_the_option(meeting, data):
    frame, current = meeting
    assume(frame.criteria)
    base = run(frame, current)
    letters = [item.letter for item in current.seats]
    taken = {(cell.seat, cell.option, cell.criterion) for cell in current.cells}
    added = []
    for letter, option_id, criterion_id, verdict in data.draw(st.lists(st.tuples(st.sampled_from(letters), st.sampled_from(frame.option_ids),
                                                                                 st.sampled_from(frame.criterion_ids), st.sampled_from(("pass", "fail", "not_applicable"))),
                                                                       max_size=8)):
        if (letter, option_id, criterion_id) not in taken:
            taken.add((letter, option_id, criterion_id))
            added.append(reading(letter, option_id, criterion_id, verdict, evidence="unverified"))
    after = run(frame, replace(current, cells=(*current.cells, *added)))
    assert (after.eliminated, after.outcome, after.matrix) == (base.eliminated, base.outcome, base.matrix)
    # Taking the evidence away from failing readings can only take eliminations away; from met readings, only add them (a
    # met reading that stops counting can leave two agreeing failures uncontested: test_decide_table.py).
    failing = tuple(weaken(cell) if cell.verdict == "fail" and data.draw(st.booleans()) else cell for cell in current.cells)
    assert run(frame, replace(current, cells=failing)).eliminated_options <= base.eliminated_options
    met = tuple(weaken(cell) if cell.verdict in ("pass", "not_applicable") and data.draw(st.booleans()) else cell for cell in current.cells)
    assert run(frame, replace(current, cells=met)).eliminated_options >= base.eliminated_options


def weaken(cell):
    """The same reading with no evidence: it no longer counts."""
    return replace(cell, evidence="unverified", handles=())


@PROPERTY
@given(st.one_of(meetings(must=True), priced_meetings()), st.data())
def test_an_owner_fail_on_a_must_have_always_eliminates_that_option(meeting, data):
    frame, current = meeting
    assume(frame.must_haves)
    option_id, criterion_id = data.draw(st.sampled_from(frame.option_ids)), data.draw(st.sampled_from(frame.must_haves))
    attestations = (*(item for item in current.attestations if (item.option, item.criterion) != (option_id, criterion_id)),
                    attest(option_id, criterion_id, "fail"))
    after = run(frame, replace(current, attestations=attestations))
    assert (option_id, "1b", criterion_id) in {(item.option, item.rule, item.criterion) for item in after.eliminated}
    assert after.recommended != option_id


@PROPERTY
@given(ANY_MEETING, st.data())
def test_a_document_from_a_rival_party_never_eliminates_an_option(meeting, data):
    frame, current = meeting
    assume(frame.criteria)
    base = run(frame, current)
    voting = {item.letter for item in current.voters}
    taken = {(cell.seat, cell.option, cell.criterion) for cell in current.cells}
    added = []
    for letter in [item.letter for item in current.seats]:
        for option_id in frame.option_ids:
            criterion_id = data.draw(st.sampled_from(frame.criterion_ids))
            party = data.draw(st.sampled_from([*(item for item in frame.option_ids if item != option_id), "unbound"]))
            if (letter, option_id, criterion_id) not in taken and data.draw(st.booleans()):
                taken.add((letter, option_id, criterion_id))
                added.append(reading(letter, option_id, criterion_id, data.draw(st.sampled_from(("fail", "fail", "pass"))), party=party))
    after = run(frame, replace(current, cells=(*current.cells, *added)))
    assert (after.eliminated, after.outcome, after.matrix) == (base.eliminated, base.outcome, base.matrix)
    assert {(cell.seat, cell.option, cell.criterion) for cell in added if cell.seat in voting} <= {item[:3] for item in after.set_aside}


@PROPERTY
@given(ANY_MEETING, st.data())
def test_a_known_unknown_yields_a_condition_and_never_a_further_round(meeting, data):
    frame, current = meeting
    base = run(frame, current)
    target = data.draw(st.sampled_from((None, *frame.option_ids)))
    text = "Whether the landlord allows a second sign"
    if data.draw(st.booleans()):
        raised = data.draw(st.sampled_from([item.letter for item in current.seats]))
        frame_after, current_after = frame, replace(current, unknowns=(*current.unknowns, KnownUnknown("Z9", text, raised, target)))
    else:
        frame_after, current_after = replace(frame, unknowns=(*frame.unknowns, Unknown("U9", text, True, target))), current
    after = run(frame_after, current_after)
    assert (after.outcome, after.eliminated, after.cruxes, after.what_would_change, after.verify) == (
        base.outcome, base.eliminated, base.cruxes, base.what_would_change, base.verify)
    assert text in after.next_evidence
    if after.recommended is not None and target in (None, after.recommended):
        assert after.readiness == "conditional" and any(reason.endswith(text) for reason in after.reasons)


@PROPERTY
@given(ANY_MEETING, st.data())
def test_assigned_advocates_never_vote(meeting, data):
    frame, current = meeting
    base = run(frame, current)
    advocate = seat("Z", data.draw(st.permutations(frame.alternatives)), duty="advocate", lean=data.draw(leans(frame.alternatives)),
                    decisive=tuple(data.draw(st.lists(st.sampled_from([(o, k) for o in frame.option_ids for k in frame.criterion_ids]), max_size=2,
                                                      unique=True))) if frame.criteria else ())
    after = run(frame, replace(current, seats=(*current.seats, advocate), cells=(*current.cells, *data.draw(claims(frame, "Z")))))
    assert after.not_voting == tuple(sorted((*base.not_voting, "Z")))
    assert without(after, "not_voting", "board_sha256") == without(base, "not_voting", "board_sha256")


# --- the other properties of the plan ---------------------------------------------------------------------------------


@PROPERTY
@given(ANY_MEETING)
def test_no_feasible_option_only_when_rule_1_eliminates_every_option(meeting):
    frame, current = meeting
    decision = run(frame, current)
    assert (decision.status == "no_feasible_option") == (len(decision.tops) >= 2 and decision.eliminated_options >= set(frame.option_ids))
    assert (decision.readiness == "no_feasible_option") == (decision.status == "no_feasible_option")


@PROPERTY
@given(meetings(extras_too=False), st.data())
def test_one_seats_verdicts_never_make_every_option_infeasible(meeting, data):
    frame, current = meeting
    assume(frame.must_haves)
    letter = data.draw(st.sampled_from([item.letter for item in current.seats]))
    every = tuple(reading(letter, option_id, criterion_id, "fail", evidence=data.draw(st.sampled_from(("verified", "owner"))))
                  for option_id in frame.option_ids for criterion_id in frame.must_haves)
    for cells in (tuple(cell for cell in current.cells if cell.seat == letter), every):
        decision = run(frame, replace(current, cells=cells))
        assert decision.eliminated == () and decision.status != "no_feasible_option"


def owner_verdicts(current):
    return {(item.option, item.criterion): item.verdict for item in current.attestations}


def unsettled_budgets(frame, current, base):
    """The cost checks of the must-have budgets the calculator has not settled (open, or a quote it cannot total) of the
    options still in the running, unless the owner attests that the option fails the budget or that it does not apply:
    worked out from the owner's attestations, the calculator's checks and the eliminations, never from the decision's
    matrix or cruxes."""
    budget = frame.budget
    if budget is None or not budget.must_have:
        return []
    owner = owner_verdicts(current)
    return [check for check in base.costs if check.option not in base.eliminated_options and check.status in ("open", "unavailable")
            and owner.get((check.option, budget.id)) not in ("fail", "not_applicable")]


@PROPERTY
@given(st.one_of(meetings(), priced_meetings(), *(budget_meetings() for _ in range(3))))
@example(label_printer("pass"))
@example(label_printer("not_applicable"))
def test_what_would_change_lists_exactly_the_resolutions_that_change_the_status_or_the_option(meeting):
    """Brute force: every open cell of the matrix is attested each way by the owner; every must-have budget the
    calculator has not settled (unsettled_budgets, worked out without the matrix, so an owner's 'pass' there is resolved too)
    is failed by the owner, in place of any 'pass', and priced at each of its thresholds; and the decision is computed again
    from scratch each time. Every way of resolving one key must give one outcome, and the resolutions whose status or
    option differ must be exactly the ones listed. A listed change on the budget carries its option's cost-check thresholds,
    any other carries none, and its text names thresholds exactly when it carries some."""
    frame, current = meeting
    base = run(frame, current)
    expected = {}

    def resolve(key, brute):
        if brute.outcome != base.outcome:
            expected.setdefault(key, set()).add(brute.outcome)

    for cell in base.matrix:
        if cell.open:
            for resolution in ("pass", "fail"):
                resolve((cell.option, cell.criterion, resolution),
                        run(frame, replace(current, attestations=(*current.attestations, attest(cell.option, cell.criterion, resolution)))))
    owner = owner_verdicts(current)
    for check in unsettled_budgets(frame, current, base):
        key = (check.option, frame.budget.id, "fail")
        others = tuple(item for item in current.attestations if (item.option, item.criterion) != key[:2])
        resolve(key, run(frame, replace(current, attestations=(*others, attest(check.option, frame.budget.id, "fail")))))
        for line_id, _, value in check.thresholds:
            resolve(key, run(repriced(frame, check.option, line_id, value), current))
        if owner.get(key[:2]) == "pass":
            event("owner pass, budget awaiting the calculation" + (", with a threshold" if check.thresholds else ", no threshold"))
    assert all(len(outcomes) == 1 for outcomes in expected.values()), expected
    listed = {(item.option, item.criterion, item.resolution): (item.status, item.recommended) for item in base.what_would_change}
    assert listed == {key: next(iter(outcomes)) for key, outcomes in expected.items()}
    costs = {check.option: check.thresholds for check in base.costs}
    for item in base.what_would_change:
        named = costs.get(item.option, ()) if item.criterion == getattr(frame.budget, "id", None) else ()
        assert item.thresholds == named and ("(as it does once" in item.text) == bool(named), item
    assert {item.crux for item in base.what_would_change} == {crux.id for crux in base.cruxes if crux.kind in ("contested", "single", "unknown")}
    event("a budget change listed" if any(item.criterion == getattr(frame.budget, "id", None) for item in base.what_would_change) else "no budget change")


def majority_with_a_rival_crux():
    """Seats A and B rank Amber first and C Cobalt, whose labels are unknown: failing them only turns the majority into a
    consensus, so that crux is not decisive and the choice is ready."""
    frame = make_frame([option("O1", "Amber Supply"), option("O2", "Cobalt Systems"), option("O3", "Keep", baseline=True)],
                       [criterion("K1", 1, "Prints labels")])
    seats = [seat("A", ("O1", "O2", DEFER, "O3")), seat("B", ("O1", "O2", DEFER, "O3")), seat("C", ("O2", "O1", DEFER, "O3"))]
    return frame, board(seats, attestations=[attest("O1", "K1"), attest("O3", "K1")])


@PROPERTY
@given(st.one_of(ANY_MEETING, budget_meetings(), ready_meetings()))
@example(majority_with_a_rival_crux())
def test_a_ready_decision_has_every_must_have_of_its_option_attested_and_no_decisive_crux(meeting):
    """READY_REASON's claim, on every drawn meeting: when a decision is ready to choose, the owner attested every
    must-have of its option as met or not applicable; its must-have budget, when it is priced, is passed by the
    calculation unless the owner took it out of the budget; and no decisive crux remains (a rival's crux can at most turn
    a majority into a consensus)."""
    frame, current = meeting
    decision = run(frame, current)
    if decision.readiness != "ready_to_choose":
        event("not ready")
        return
    event("ready with a crux on a rival" if decision.cruxes else "ready with no crux")
    owner, chosen = owner_verdicts(current), decision.recommended
    assert all(owner.get((chosen, criterion_id)) in ("pass", "not_applicable") for criterion_id in frame.must_haves)
    budget = frame.budget
    if budget is not None and budget.must_have and frame.option(chosen).priced:
        assert owner[(chosen, budget.id)] == "not_applicable" or {check.option: check.status for check in decision.costs}[chosen] == "pass"
    assert not any(crux.decisive for crux in decision.cruxes)


def repriced(frame, option_id, line_id, amount: Decimal):
    """The Frame with one line priced at ``amount``, as an included, current line (its tax rates kept)."""
    target = frame.option(option_id)
    update = {"amount": format(amount, "f"), "unknown_reason": None, "status": "included", "quote_valid_until": None}
    lines = tuple(item.model_copy(update=update) if item.id == line_id else item for item in target.cost_lines)
    return replace(frame, options=tuple(replace(item, cost_lines=lines) if item.id == option_id else item for item in frame.options))


def taxed_installation():
    """Cobalt's installation is still open and taxed at 7%: 100 + 841.13 x 1.07 = 1000.0091 rounds to 1000.01, over the
    USD 1,000 budget, so the threshold is USD 841.13, one cent below the first estimate."""
    lines = (line("o2_upfront", "Upfront", "upfront", "100", source="quote_o2"), line("o2_installation", "Installation", "installation", None, source="quote_o2"),
             *(line(f"o2_{kind}", kind, kind, None, status="not_applicable", source="quote_o2") for kind in ("recurring", "maintenance", "tax_delivery")))
    tax = TaxRate(id="tax_o2", label="Sales tax", percent="7", applies_to=["o2_installation"], source_ref="quote_o2", rate_date=date(2026, 12, 1))
    frame = make_frame([option("O1", "Amber"), FrameOption("O2", "Cobalt", "candidate", lines, (tax,)), option("O3", "Keep", baseline=True)],
                       [criterion("K1", 1, "Within budget", must=False, limit=Budget("1000", "USD"))])
    return frame, board([seat(letter, ("O2", "O1", DEFER, "O3")) for letter in "ABC"])


@PROPERTY
@given(priced_meetings(), st.integers(0, 10**6))
@example(taxed_installation(), 0)
def test_each_budget_threshold_is_the_least_amount_at_which_the_calculator_fails_the_budget(meeting, extra):
    """Priced at a threshold, or at a larger amount drawn up to USD 10,000 more, the open line makes the calculator fail
    the budget whatever else is still open; one cent less does not. It is checked through the calculator's status, so a budget that is a preference,
    which eliminates nothing, is checked too; and on taxed lines and fractional quantities, where the calculator's
    half-even rounding of the total decides the cent."""
    frame, current = meeting
    cent = Decimal("0.01")
    for check in run(frame, current).costs:
        for line_id, _, value in check.thresholds:
            assert value == value.quantize(cent) and value > 0
            for amount, fails in ((value, True), (value + extra * cent, True), (value - cent, False)):
                after = {item.option: item.status for item in run(repriced(frame, check.option, line_id, amount), current).costs}
                assert (after[check.option] == "fail") == fails, (amount, value)


def open_lines(frame, option_id):
    """The option's current lines whose amount is unknown, or which the quote excludes."""
    return [part.id for part in frame.option(option_id).cost_lines if part.status == "excluded" or part.status == "included" and part.amount is None
            if part.quote_valid_until is None or part.quote_valid_until >= VALUATION]


@PROPERTY
@given(ready_meetings())
def test_pricing_an_open_line_never_changes_a_ready_decisions_recommendation(meeting):
    """Pricing any current open line (an unknown amount, or a line the quote excludes) of any priced option of a ready
    decision, at 0, at each of its thresholds and at USD 100,000, keeps its recommended option, and its status a consensus
    or a majority. Its readiness can still change, through rule 5 (test_decide_table.py)."""
    frame, current = meeting
    base = run(frame, current)
    if base.readiness != "ready_to_choose":
        event("not ready")
        return
    checks = {check.option: check for check in base.costs}
    lines = [(item.id, line_id) for item in frame.options if item.priced for line_id in open_lines(frame, item.id)]
    event("ready with an open line" if lines else "ready with nothing open")
    for option_id, line_id in lines:
        named = [value for named_line, _, value in checks[option_id].thresholds if named_line == line_id]
        for amount in (Decimal(0), *named, Decimal(100000)):
            after = run(repriced(frame, option_id, line_id, amount), current)
            assert after.recommended == base.recommended and after.status in ("consensus", "majority"), (option_id, line_id, amount, after.outcome)


@PROPERTY
@given(st.one_of(budget_meetings(), ready_meetings()))
def test_an_owners_not_applicable_on_a_budget_keeps_rule_1a_off_that_option(meeting):
    """The owner decides a budget's scope: rule 1a eliminates exactly the options the calculator fails on a must-have
    budget, less those the owner attests the budget does not apply to (a 'not applicable' on another criterion takes
    nothing out of the budget). Such an option is never eliminated by rule 1a, whatever its calculation says now or once
    any of its open lines is priced at USD 100,000. When the calculator fails it, a cost note says that its calculation
    does not eliminate it if the budget is a must-have, and that the owner's attestation differs from its calculation if
    the budget is a preference."""
    frame, current = meeting
    base = run(frame, current)
    outside = {option_id for (option_id, criterion_id), verdict in owner_verdicts(current).items()
               if criterion_id == frame.budget.id and verdict == "not_applicable"}
    failing = {check.option for check in base.costs if check.status == "fail"}
    assert {item.option for item in base.eliminated if item.rule == "1a"} == (failing - outside if frame.budget.must_have else set())
    if any(verdict == "not_applicable" and criterion_id != frame.budget.id and option_id in failing
           for (option_id, criterion_id), verdict in owner_verdicts(current).items()):
        event("the calculator fails an option the owner attests another criterion does not apply to")
    exempt = sorted(option_id for option_id in outside if frame.option(option_id).priced)
    for option_id in exempt:
        assert (option_id, "1a") not in {(item.option, item.rule) for item in base.eliminated}
        if dict((check.option, check.status) for check in base.costs)[option_id] == "fail":
            event("the calculator fails an option outside the budget")
            label = frame.option(option_id).label
            if frame.budget.must_have:
                assert any(text.startswith("The owner attests that") and f"does not apply to {label}," in text for text in base.notes)
            else:
                event("the calculator fails an option outside a preference budget")
                assert any(text.startswith(f"The owner's attestation on {label}'s budget differs from its calculation") for text in base.notes)
        for line_id in open_lines(frame, option_id):
            event("an option outside the budget with an open line")
            after = run(repriced(frame, option_id, line_id, Decimal(100000)), current)
            assert (option_id, "1a") not in {(item.option, item.rule) for item in after.eliminated}


@PROPERTY
@given(st.one_of(priced_meetings(), budget_meetings()))
def test_thresholds_are_named_only_for_one_priced_charge_in_the_totals_currency(meeting):
    """Thresholds are named only while the calculator leaves the budget open and the quote has a lowest possible total,
    and only for an open entry whose amount raises the total and that is one priced line in the total's currency
    (cost_bounds: direction 1 and a single charged-units count); such an entry with no threshold does not fail the budget
    even at LINE_AMOUNT_LIMIT. A line in another currency, a multi-line renewal and a discount never get one."""
    frame, current = meeting
    for check in run(frame, current).costs:
        if check.status != "open":
            assert check.thresholds == ()
            continue
        bounds = cost_bounds(frame.option(check.option).quote, frame.currency, frame.horizon_months, as_of=VALUATION)
        eligible = {entry.priced[0].id for entry in bounds.open if bounds.lower is not None and entry.direction == 1 and entry.units is not None
                    and entry.units > 0}
        named = [line_id for line_id, _, _ in check.thresholds]
        assert len(named) == len(set(named)) and set(named) <= eligible
        if any(part.currency != frame.currency for part in frame.option(check.option).cost_lines):
            event("an open quote with a line in another currency")
        for line_id in sorted(eligible - set(named)):
            after = run(repriced(frame, check.option, line_id, LINE_AMOUNT_LIMIT), current)
            assert {item.option: item.status for item in after.costs}[check.option] != "fail"


@PROPERTY
@given(st.integers(1, 12).flatmap(lambda count: st.permutations(range(1, count + 1))))
def test_the_criteria_weights_sum_to_one_and_fall_with_rank(ranks):
    frame = make_frame([option("O1"), option("O2", baseline=True)], [criterion(f"K{index}", rank) for index, rank in enumerate(ranks, start=1)])
    weights = dict(roc_weights(frame))
    assert sum(weights.values()) == 1
    by_rank = [weights[f"K{ranks.index(rank) + 1}"] for rank in range(1, len(ranks) + 1)]
    assert all(higher > lower for higher, lower in zip(by_rank, by_rank[1:]))
    assert by_rank[0] == sum(Fraction(1, index) for index in range(1, len(ranks) + 1)) / len(ranks)


@PROPERTY
@given(ANY_MEETING)
def test_defer_with_strictly_the_most_first_places_gives_needs_evidence(meeting):
    frame, current = meeting
    decision = run(frame, current)
    tally = dict(decision.tally)
    quorate = len(decision.tops) >= 2 and not decision.eliminated_options >= set(frame.option_ids)
    strictly = tally.get(DEFER, 0) > max(tally.get(item, 0) for item in frame.option_ids)
    assert (decision.status == "needs_evidence") == (quorate and strictly)


def rule_4(frame, current, eliminated):
    """An independent oracle for rules 2 to 4: from the voting seats' rankings and the eliminated options."""
    rankings = [item.position.ranking for item in current.seats if item.duty == "seat" and item.position is not None]
    tops = [next(alternative for alternative in ranking if alternative not in eliminated) for ranking in rankings]
    counts = Counter(tops)
    if len(tops) < 2:
        return "insufficient_openings", None
    if all(item in eliminated for item in frame.option_ids):
        return "no_feasible_option", None
    if all(counts[DEFER] > counts[item] for item in frame.option_ids):
        return "needs_evidence", None
    if len(set(tops)) == 1:
        return "consensus", tops[0]
    leaders = [item for item in frame.option_ids if counts[item] * 2 > len(tops)]
    return ("majority", leaders[0]) if leaders else ("split", None)


@PROPERTY
@given(ANY_MEETING)
def test_the_status_follows_rule_4_from_the_seats_rankings(meeting):
    frame, current = meeting
    decision = run(frame, current)
    assert decision.outcome == rule_4(frame, current, decision.eliminated_options)
    if decision.status == "majority":
        assert len(decision.minority) == len(decision.tops) - dict(decision.tally)[decision.recommended]
        assert all(item.top != decision.recommended for item in decision.minority)


@PROPERTY
@given(ANY_MEETING, st.data())
def test_a_seats_lean_changes_nothing_but_the_lean_and_the_board_hash(meeting, data):
    frame, current = meeting
    seats = tuple(replace(item, position=Position(item.position.ranking, data.draw(leans(frame.alternatives)), item.position.statement,
                                                  item.position.decisive)) if item.position else item for item in current.seats)
    assert without(run(frame, replace(current, seats=seats)), "lean", "board_sha256") == without(run(frame, current), "lean", "board_sha256")


#: Claim text that states numbers no meeting's quotes or calculations hold, and text that states none.
CONTRADICTING = ("It costs USD 9,999,999.99 and ships next-day.", "Zero cost; delivery in 1 day; 0 users; fourty seats.",
                 "costs 1 USD, takes 9999 days, Tier XII, 2 Millionen")
NEUTRAL = ("", "The quoted passage supports this reading.")


def with_text(current, text):
    """The Board with every cell's reason and every position's statement replaced by ``text``."""
    cells = tuple(replace(cell, reason=text) for cell in current.cells)
    seats = tuple(replace(item, position=Position(item.position.ranking, item.position.p_best, text, item.position.decisive)) if item.position else item
                  for item in current.seats)
    return replace(current, cells=cells, seats=seats)


@PROPERTY
@given(st.one_of(ANY_MEETING, budget_meetings(), ready_meetings()), st.sampled_from(NEUTRAL), st.sampled_from(CONTRADICTING))
def test_claim_text_with_a_contradicting_number_changes_no_decision(meeting, neutral, text):
    """ADR 0025, "Claim text and the decision": a Board whose cells' reasons and positions' statements are its own, text
    that states no number (also the empty text) or text that states other numbers gives the same Decision but for the
    Board's hash and the dissenting seats' statements, which carry each Board's text."""
    frame, current = meeting
    original = run(frame, current)
    for written, decision in ((neutral, run(frame, with_text(current, neutral))), (text, run(frame, with_text(current, text)))):
        assert without(decision, "minority", "board_sha256") == without(original, "minority", "board_sha256")
        assert [(item.seat, item.lens, item.top) for item in decision.minority] == [(item.seat, item.lens, item.top) for item in original.minority]
        assert all(item.statement == written for item in decision.minority)


def hostile_current_context() -> decimal.Context:
    return decimal.Context(prec=1, rounding=decimal.ROUND_DOWN, Emax=0, Emin=0, capitals=0, clamp=1,
                           traps=[decimal.Clamped, decimal.DivisionByZero, decimal.Inexact, decimal.InvalidOperation, decimal.Overflow,
                                  decimal.Rounded, decimal.Subnormal, decimal.Underflow, decimal.FloatOperation])


@PROPERTY
@given(st.one_of(meetings(), priced_meetings(), budget_meetings(), ready_meetings()))
@example(label_printer())
def test_the_callers_decimal_context_changes_no_decision(meeting):
    """A caller's decimal context with a precision of one digit, rounding down, exponent limits of 0, lower-case exponents,
    clamping and every signal trapped changes no Decision."""
    frame, current = meeting
    expected = run(frame, current)
    with decimal.localcontext(hostile_current_context()):
        found = run(frame, current)
    assert found == expected
