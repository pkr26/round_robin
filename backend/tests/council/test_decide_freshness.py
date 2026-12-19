"""Readiness on the Council path keeps the freshness rules of prior-audit-recheck-a-1 and -7 (rd-2-decide-rule acceptance 4).

The readiness core is reports/readiness.py's, re-exported by decision/readiness.py (docs/adr/0018); the Council applies it
with its own relevance (decision/readiness.py ``council_freshness``):

- a deadline holds through its own day: valued the day before, on and the day after the deadline, the same choice is ready,
  ready and conditional ("Deadline passed");
- an expired quote on a rival with a rule-1 elimination that survives the renewal of every lapsed quote the rival has
  keeps the option and its readiness, and a reason names the expiry, after the readiness reason;
- an expiry on the chosen option, on a rival in the running whose bounds could still undercut it, on a rival whose
  elimination the renewal could undo, or on a rival in the running that decide.py's _revisable names makes readiness
  conditional with a reason naming the quote and its date, while the vote stands;
- rule 1a eliminates both of calculation-readiness-4's USD 5,000 offers with open lines against a USD 3,000 budget, through
  domain/calculator.py cost_bounds.

Two properties check the rule: one against an independent oracle for each lapsed line, and one that renews every lapsed
quote of a ready decision's rivals, with its included lines at their old amounts, at zero and at USD 100,000, and computes
the decision again.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction

from hypothesis import HealthCheck, event, example, given, settings, strategies as st
import pytest

from round_robin.decision import readiness as council_readiness
from round_robin.decision.readiness import READY_REASON, QuoteLine, council_freshness
from round_robin.deliberation import eliminate
from round_robin.deliberation.board import BUDGET_SET_ASIDE, Verification
from round_robin.deliberation.decide import decide
from round_robin.domain.frame import DEFER, Budget, Deadline

from backend.tests.council.council_support import VALUATION, agree, attest, board, criterion, line, make_frame, option, quote, reading, seat

V = VALUATION
DEADLINE = V + timedelta(days=5)
CURRENT = {"quote_valid_until": V + timedelta(days=20)}
O1, O2, O3 = "O1", "O2", "O3"
PROPERTY = settings(max_examples=2000, deadline=None, derandomize=True, suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much])


def amber(**terms):
    return quote(O1, "quote_o1", dated=terms or CURRENT, upfront="1600", recurring="20", installation="0", maintenance="0", tax_delivery="0")


def cobalt(upfront: str = "2000", **terms):
    return quote(O2, "quote_o2", dated=terms or CURRENT, upfront=upfront, recurring="10", installation="0", maintenance="0", tax_delivery="0")


def frame_for(o1_lines, o2_lines, *, deadline: date = DEADLINE):
    criteria = (criterion("K1", 1, "Prints 4-inch labels"), criterion("K2", 2, "At most USD 3,000", limit=Budget("3000", "USD")),
                criterion("K3", 3, "Installed by the deadline", limit=Deadline(deadline)))
    return make_frame([option(O1, "Amber Supply", lines=o1_lines), option(O2, "Cobalt Systems", lines=o2_lines),
                       option(O3, "Keep handwritten labels", baseline=True)], criteria, horizon=12)


def meeting(cells=(), attestations=(), ranking=(O1, O2, DEFER, O3)):
    """Three seats rank Amber first (or as ``ranking`` says), and the owner attests each of Amber's must-haves."""
    seats = [seat(letter, ranking) for letter in "ABC"]
    return board(seats, cells, attestations=(*(attest(O1, key) for key in ("K1", "K2", "K3")), *attestations))


def run(frame, meeting_board, valuation=V, recorded_on=V - timedelta(days=10)):
    return decide(frame, meeting_board, valuation_date=valuation, recorded_on=recorded_on)


def expired_on(days: int, lines: str = "Upfront, Monthly fee, Installation and 2 more lines") -> str:
    return f"Cobalt Systems: the quote for {lines} expired on {V - timedelta(days=days)}, before this valuation date, {V}, so those amounts count as unknown"


WAITS = "so the vote for Amber Supply stands but is not ready to choose until a current quote is entered."


@pytest.mark.parametrize("valuation, expected", [(DEADLINE - timedelta(days=1), "ready_to_choose"), (DEADLINE, "ready_to_choose"),
                                                 (DEADLINE + timedelta(days=1), "conditional")], ids=["day-before", "deadline-day", "day-after"])
def test_a_deadline_holds_through_its_own_day(valuation, expected):
    decision = run(frame_for(amber(), cobalt()), meeting(), valuation)
    assert (decision.status, decision.recommended, decision.readiness) == ("consensus", O1, expected)
    if expected == "conditional":
        assert decision.reasons == (f"Deadline passed: the decision deadline, {DEADLINE}, is before this valuation date, {valuation}. Confirm a "
                                    "new deadline, or that the choice can still be completed in time.",)
        assert decision.decision_valid_through == DEADLINE < valuation
    else:
        assert decision.reasons == (READY_REASON,)
        assert decision.decision_valid_through == DEADLINE >= valuation


@pytest.mark.parametrize("valuation, recorded_on, quote_date", [(date.max, None, None), (V, date.max, None), (V, None, date.max),
                                                                (date.max - timedelta(days=29), None, None)],
                         ids=["valued-on-the-last-day", "run-started-on-the-last-day", "quoted-on-the-last-day", "valued-29-days-before-it"])
def test_a_freshness_window_past_the_calendars_last_day_ends_on_it(valuation, recorded_on, quote_date):
    """A quote line's freshness window that would end after the calendar's last day ends on it: the line is current, and the
    choice is ready and valid through that day."""
    lines = quote(O1, "quote_o1", dated={"quote_date": quote_date} if quote_date else None, upfront="1000")
    frame = make_frame([option(O1, "Amber Supply", lines=lines), option(O2, "Keep", baseline=True)], [criterion("K1", 1, "Prints labels")])
    meeting_board = board([seat("A", (O1, DEFER, O2)), seat("B", (O1, DEFER, O2))], attestations=[attest(O1, "K1")])
    decision = decide(frame, meeting_board, valuation_date=valuation, recorded_on=recorded_on)
    assert (decision.outcome, decision.readiness, decision.reasons) == (("consensus", O1), "ready_to_choose", (READY_REASON,))
    assert decision.decision_valid_through == date.max


def over_budget_with_an_expired_line():
    """Cobalt's current upfront charge alone breaks the budget; its maintenance quote expired."""
    return (line("o2_upfront", "Upfront", "upfront", "5000", source="quote_o2", **CURRENT),
            line("o2_recurring", "Monthly fee", "recurring", "10", frequency="monthly", source="quote_o2", **CURRENT),
            line("o2_installation", "Installation", "installation", "0", source="quote_o2", **CURRENT),
            line("o2_maintenance", "Maintenance", "maintenance", "15", frequency="monthly", source="quote_o2", quote_valid_until=V - timedelta(days=5)),
            line("o2_tax_delivery", "Tax and delivery", "tax_delivery", "0", source="quote_o2", **CURRENT))


@pytest.mark.parametrize("rule", ["1a", "1b", "1c"])
def test_an_expired_quote_on_a_rival_rule_1_eliminated_keeps_the_option_and_its_readiness_and_is_named(rule):
    """Each elimination here survives the renewal of the expired quote: 1a because a renewal is an open charge, which can
    only raise the lowest possible total; 1b on a criterion other than the budget because it is the owner's verdict; 1c
    because the failure rests on readings that do not cite the expired quote and no reading contests it."""
    expired = {"quote_valid_until": V - timedelta(days=5)}
    o2_lines = over_budget_with_an_expired_line() if rule == "1a" else cobalt(**expired)
    cells = agree("AB", O2, "K1", "fail", handles=("E7",)) if rule == "1c" else ()
    attestations = [attest(O2, "K1", "fail")] if rule == "1b" else []
    decision = run(frame_for(amber(), o2_lines), meeting(cells, attestations))
    assert [(item.option, item.rule) for item in decision.eliminated] == [(O2, rule)]
    assert (decision.status, decision.recommended, decision.readiness) == ("consensus", O1, "ready_to_choose")
    lines = "Maintenance" if rule == "1a" else "Upfront, Monthly fee, Installation and 2 more lines"
    note = expired_on(5, lines) + "; this cannot change the decision, because Cobalt Systems is eliminated by a must-have it fails."
    # The expiry is named in a reason, after the readiness reason, as the legacy reasons place their notes.
    assert decision.reasons == (READY_REASON, note) and decision.notes == ()
    assert decision.decision_valid_through == DEADLINE


def test_a_reading_that_rests_on_the_expired_quote_no_longer_eliminates():
    """A verdict citing the rival's own expired quote is set aside, so the rival is back in the running and its expiry
    could undercut the choice."""
    decision = run(frame_for(amber(), cobalt(quote_valid_until=V - timedelta(days=5))),
                   meeting(agree("AB", O2, "K1", "fail", handles=("quote_o2",))))
    assert decision.eliminated == () and decision.recommended == O1 and decision.readiness == "conditional"
    assert decision.set_aside == (("A", O2, "K1", "rests on a quote that has expired"), ("B", O2, "K1", "rests on a quote that has expired"))
    assert decision.reasons == (expired_on(5) + "; a current quote could still make it cheaper than Amber Supply (its lowest possible total, "
                                f"USD 0.00, is below Amber Supply's USD 1840.00), {WAITS}",)


def test_an_expiry_on_the_chosen_option_makes_readiness_conditional_while_the_vote_stands():
    """The chosen option's own expiry is named; its budget, which the owner attested, also waits for the calculation,
    because with its quote expired the calculator can no longer settle it (docs/adr/0024)."""
    expiry = V - timedelta(days=3)
    decision = run(frame_for(amber(quote_valid_until=expiry), cobalt()), meeting())
    assert (decision.status, decision.recommended, decision.readiness) == ("consensus", O1, "conditional")
    assert decision.reasons == (
        f"Amber Supply: the quote for Upfront, Monthly fee, Installation and 2 more lines expired on {expiry}, before this valuation date, {V}, "
        "so those amounts count as unknown; the vote for Amber Supply stands, but it is not ready to choose until a current quote is entered.",
        "Amber Supply: the owner's attestation that it meets “At most USD 3,000” waits for the calculation to settle it. Amber Supply's "
        "12-month cost is not settled against the budget of USD 3000.00: Upfront, Monthly fee, Installation, Maintenance, Tax and delivery "
        f"(quote expired {expiry}).")
    assert decision.decision_valid_through == expiry


def test_an_expiry_on_a_rival_that_could_undercut_the_choice_makes_readiness_conditional():
    expiry = V - timedelta(days=2)
    decision = run(frame_for(amber(), cobalt("1000", quote_valid_until=expiry)), meeting())
    assert (decision.status, decision.recommended, decision.readiness) == ("consensus", O1, "conditional")
    assert decision.reasons == (expired_on(2) + "; a current quote could still make it cheaper than Amber Supply (its lowest possible total, "
                                f"USD 0.00, is below Amber Supply's USD 1840.00), {WAITS}",)


def monthly_fee_expired(upfront: str = "2500", recurring: str = "10", days: int = 2):
    """Cobalt's current lines with its monthly fee's quote expired."""
    lines = cobalt(upfront)
    lines = tuple(item.model_copy(update={"amount": recurring}) if item.id == "o2_recurring" else item for item in lines)
    return (*lines[:1], lines[1].model_copy(update={"quote_valid_until": V - timedelta(days=days)}), *lines[2:])


def test_an_expiry_on_a_rival_that_cannot_undercut_the_choice_is_a_note():
    decision = run(frame_for(amber(), monthly_fee_expired()), meeting())
    assert (decision.recommended, decision.readiness) == (O1, "ready_to_choose")
    assert decision.reasons == (READY_REASON, expired_on(2, "Monthly fee") + "; even its lowest possible total, USD 2500.00, is not below "
                                "Amber Supply's USD 1840.00, so a current quote cannot undercut Amber Supply.")


def test_a_rival_that_cannot_undercut_a_bounded_incomplete_choice_is_a_note():
    """Amber's loyalty discount is still open, so Amber has no total, but its highest possible total, USD 1,840, is
    known, and the calculation settles its budget as passed. Cobalt's lowest possible total, USD 2,500, is not below it,
    so Cobalt's expired monthly fee cannot undercut the choice."""
    lines = (*amber(), line("o1_discount", "Loyalty discount", "discount", None, source="quote_o1", **CURRENT))
    decision = run(frame_for(lines, monthly_fee_expired()), meeting())
    [check] = [item for item in decision.costs if item.option == O1]
    assert (check.status, check.total, check.upper) == ("pass", None, Decimal("1840.00"))
    assert (decision.recommended, decision.readiness) == (O1, "ready_to_choose")
    assert decision.reasons == (READY_REASON, expired_on(2, "Monthly fee") + "; even its lowest possible total, USD 2500.00, is not below "
                                "Amber Supply's USD 1840.00, so a current quote cannot undercut Amber Supply.")


def test_a_rival_whose_lowest_total_equals_the_choice_cannot_undercut_it():
    """The boundary: a lowest possible total equal to the chosen option's total cannot undercut it."""
    decision = run(frame_for(amber(), monthly_fee_expired(upfront="1840")), meeting())
    assert decision.readiness == "ready_to_choose"
    assert decision.reasons[1].endswith("even its lowest possible total, USD 1840.00, is not below Amber Supply's USD 1840.00, so a current "
                                        "quote cannot undercut Amber Supply.")
    one_cent_less = run(frame_for(amber(), monthly_fee_expired(upfront="1839.99")), meeting())
    assert one_cent_less.readiness == "conditional" and "could still make it cheaper than Amber Supply" in one_cent_less.reasons[0]


def test_a_reading_that_rests_on_a_rivals_expired_quote_keeps_the_choice_from_being_ready():
    """A rival in the running that cannot undercut the choice: its expiry is still a condition when a reading on it cites
    the expired quote, because a current quote would let that reading count again and change the rival's cells."""
    cells = [reading("C", O2, "K1", "pass", handles=("quote_o2",))]
    decision = run(frame_for(amber(), monthly_fee_expired()), meeting(cells))
    assert decision.set_aside == (("C", O2, "K1", "rests on a quote that has expired"),)
    assert (decision.recommended, decision.readiness) == (O1, "conditional")
    assert decision.reasons == (expired_on(2, "Monthly fee") + f"; a current quote could change how Cobalt Systems meets the criteria, {WAITS}",)


def test_an_expiry_that_could_let_a_rivals_budget_lead_the_owners_criteria_keeps_the_choice_from_being_ready():
    """Rule 5 counts the rival's open budget as one half. Its expired monthly fee keeps it open; were a current quote to
    settle it as met, the owner's ranked criteria, which rank the budget first, would point to Cobalt. So the expiry is a
    condition even though Cobalt cannot undercut the choice."""
    criteria = (criterion("K1", 3, "Prints 4-inch labels"), criterion("K2", 1, "At most USD 3,000", limit=Budget("3000", "USD")),
                criterion("K3", 2, "Easy to learn", must=False))
    frame = make_frame([option(O1, "Amber Supply", lines=amber()), option(O2, "Cobalt Systems", lines=monthly_fee_expired()),
                        option(O3, "Keep handwritten labels", baseline=True)], criteria, horizon=12)
    cells = [*agree("AB", O2, "K1", "pass"), *agree("AB", O2, "K3", "pass"), *agree("AB", O1, "K3", "fail")]
    attestations = [attest(O1, "K1"), attest(O1, "K2")]
    seats = [seat(letter, (O1, O2, DEFER, O3)) for letter in "ABC"]
    decision = run(frame, board(seats, cells, attestations=attestations))
    assert dict(decision.scores) == {O1: Fraction(13, 18), O2: Fraction(25, 36), O3: Fraction(1, 2)} and decision.readiness == "conditional"
    assert decision.reasons == (expired_on(2, "Monthly fee") + f"; a current quote could change how Cobalt Systems meets the criteria, {WAITS}",)
    renewed = run(make_frame([frame.option(O1), option(O2, "Cobalt Systems", lines=cobalt("2500")), frame.option(O3)], criteria, horizon=12),
                  board(seats, cells, attestations=attestations))
    assert renewed.recommended == O1 and renewed.readiness == "conditional"
    assert renewed.reasons == ("Your ranked criteria point to Cobalt Systems; the advisers' overall judgment points to Amber Supply.",)


def test_a_stale_quote_on_a_rival_the_advisers_fail_on_the_budget_is_a_condition():
    """The advisers' readings on Cobalt's open budget do not count, so they cannot eliminate Cobalt: it is in the running,
    and its quote past its freshness window keeps the choice from being ready."""
    recorded_on = V - timedelta(days=40)
    o2_lines = quote(O2, "quote_o2", upfront="2000", recurring="0", installation="?", maintenance="0", tax_delivery="0")
    decision = run(frame_for(amber(), o2_lines), meeting(agree("AB", O2, "K2", "fail", handles=("quote_o2",))), recorded_on=recorded_on)
    assert decision.eliminated == () and decision.recommended == O1 and decision.readiness == "conditional"
    assert decision.set_aside == (("A", O2, "K2", BUDGET_SET_ASIDE), ("B", O2, "K2", BUDGET_SET_ASIDE))
    assert decision.reasons == (f"Cobalt Systems: the quote for Upfront, Monthly fee, Installation and 2 more lines is past its 30-day freshness "
                                f"window, which ended on {recorded_on + timedelta(days=30)}, before this valuation date, {V}: it has no quote "
                                f"date, so its window started on {recorded_on}, when this run started. Confirm its prices are still current, or "
                                "enter a dated quote.",)
    assert not any("cannot change the decision" in reason for reason in decision.reasons)


def promo_expired():
    """Cobalt's current upfront is USD 3,500, and its USD 600 loyalty discount, from another quote, expired 3 days ago."""
    return (line("o2_upfront", "Upfront", "upfront", "3500", source="quote_o2", **CURRENT),
            line("o2_discount", "Loyalty discount", "discount", "600", source="quote_o2_promo", quote_valid_until=V - timedelta(days=3)),
            *(line(f"o2_{kind}", label, kind, "0", frequency=frequency, source="quote_o2", **CURRENT)
              for kind, label, frequency in (("recurring", "Monthly fee", "monthly"), ("installation", "Installation", "once"),
                                             ("maintenance", "Maintenance", "monthly"), ("tax_delivery", "Tax and delivery", "once"))))


def test_an_expired_discount_on_a_rival_the_advisers_fail_on_the_budget_is_a_condition():
    """A renewed discount would bring Cobalt to USD 2,900, within the budget. The advisers' readings on the budget do not
    count, so nothing eliminates Cobalt, and its expired discount keeps the choice from being ready."""
    decision = run(frame_for(amber(), promo_expired()), meeting(agree("AB", O2, "K2", "fail", handles=("quote_o2",))))
    assert decision.eliminated == () and decision.readiness == "conditional"
    assert decision.reasons == (expired_on(3, "Loyalty discount") + "; a current quote could still make it cheaper than Amber Supply (its "
                                f"lowest possible total is unknown), {WAITS}",)


@pytest.mark.parametrize("lapse", ["expired", "stale"])
def test_a_lapsed_quote_on_a_rival_the_owner_fails_on_its_budget_is_a_condition(lapse):
    """The owner's 'fail' on Cobalt's budget eliminates it (1b), but a current price could change that verdict, so an
    expired or a stale quote of Cobalt's is a condition, not a note."""
    recorded_on = V - timedelta(days=40)
    o2_lines = promo_expired() if lapse == "expired" else quote(O2, "quote_o2", upfront="2000", recurring="0", installation="0", maintenance="0",
                                                                tax_delivery="0")
    decision = run(frame_for(amber(), o2_lines), meeting((), [attest(O2, "K2", "fail")]), recorded_on=recorded_on)
    assert [(item.option, item.rule, item.criterion) for item in decision.eliminated] == [(O2, "1b", "K2")]
    assert (decision.recommended, decision.readiness) == (O1, "conditional")
    if lapse == "expired":
        assert decision.reasons == (expired_on(3, "Loyalty discount") + f"; a current quote could undo Cobalt Systems's elimination, {WAITS}",)
    else:
        assert decision.reasons[0].endswith("when this run started. Confirm its prices are still current, or enter a dated quote.")
        assert len(decision.reasons) == 1


def contested_rival(o2_terms):
    """A and B read Cobalt's labels as failing, citing E7; C reads them as met, citing Cobalt's own quote. While that quote
    is expired, C's reading does not count and 1c eliminates Cobalt."""
    o2_lines = cobalt("1000", **o2_terms)
    cells = (*agree("AB", O2, "K1", "fail", handles=("E7",)), reading("C", O2, "K1", "pass", handles=("quote_o2",)))
    return frame_for(amber(), o2_lines), meeting(cells, ranking=(O2, O1, DEFER, O3))


def test_an_expiry_that_would_bring_back_a_contesting_reading_is_a_condition():
    """Renewing Cobalt's quote brings back C's reading, the cell is contested, Cobalt is back, and every seat ranks it
    first: the vote would become a consensus for Cobalt. So the expiry cannot be a note."""
    frame, current = contested_rival({"quote_valid_until": V - timedelta(days=5)})
    decision = run(frame, current)
    assert [(item.option, item.rule, item.criterion) for item in decision.eliminated] == [(O2, "1c", "K1")]
    assert (decision.status, decision.recommended, decision.readiness) == ("consensus", O1, "conditional")
    assert decision.reasons == (expired_on(5) + f"; a current quote could undo Cobalt Systems's elimination, {WAITS}",)
    renewed_frame, renewed = contested_rival(CURRENT)
    assert run(renewed_frame, renewed).outcome == ("consensus", O2)


def test_an_eliminated_rival_that_cannot_undercut_the_choice_is_still_a_condition_when_its_elimination_may_not_hold():
    """Even when the rival's lowest possible total is not below the choice's, an elimination the renewal could undo keeps
    the choice from being ready: a rival back in the running can change the vote whatever its price."""
    o2_lines = monthly_fee_expired()
    cells = (*agree("AB", O2, "K1", "fail", handles=("E7",)), reading("C", O2, "K1", "pass", handles=("quote_o2",)))
    decision = run(frame_for(amber(), o2_lines), meeting(cells, ranking=(O2, O1, DEFER, O3)))
    assert (decision.recommended, decision.readiness) == (O1, "conditional")
    assert decision.reasons == (expired_on(2, "Monthly fee") + f"; a current quote could undo Cobalt Systems's elimination, {WAITS}",)
    renewed = run(frame_for(amber(), cobalt("2500")), meeting(cells, ranking=(O2, O1, DEFER, O3)))
    assert renewed.outcome == ("consensus", O2)


def two_eliminations_each_surviving_one_lapse():
    """Cobalt's maintenance, USD 500 a month, is past its freshness window and its delivery quote expired, which sets aside
    C's reading of its labels. Rule 1a eliminates Cobalt on the stale price, against a USD 1,500 budget, and rule 1c on
    A's and B's readings. 1a survives the expiry and 1c the stale price, but renewing both lets C's reading contest 1c and
    a current maintenance price undo 1a, so neither elimination shields both lapses."""
    lines = list(quote(O2, "quote_o2", upfront="0", recurring="0", installation="0", maintenance="500", tax_delivery="0"))
    lines[3] = lines[3].model_copy(update={"quote_date": V - timedelta(days=40)})
    lines[4] = lines[4].model_copy(update={"quote_valid_until": V - timedelta(days=5)})
    criteria = (criterion("K1", 1, "Prints 4-inch labels"), criterion("K2", 2, "Within budget", limit=Budget("1500", "USD")))
    frame = make_frame([option(O1, "Amber Supply", lines=amber()), option(O2, "Cobalt Systems", lines=tuple(lines)), option(O3, "Keep", baseline=True)],
                       criteria, horizon=12)
    cells = (*agree("AB", O2, "K1", "fail", handles=("E7",)), reading("C", O2, "K1", "pass", handles=("quote_o2",)))
    seats = [seat(letter, (O1, O2, O3, DEFER)) for letter in "ABC"]
    return frame, board(seats, cells, attestations=[attest(key[0], key[1]) for key in ((O1, "K1"), (O1, "K2"), (O3, "K1"), (O3, "K2"))]), V


def test_two_eliminations_that_each_survive_one_kind_of_lapse_do_not_make_either_lapse_a_note():
    frame, current, recorded_on = two_eliminations_each_surviving_one_lapse()
    decision = run(frame, current, recorded_on=recorded_on)
    assert [(item.option, item.rule, item.criterion) for item in decision.eliminated] == [(O1, "1a", "K2"), (O2, "1c", "K1"), (O2, "1a", "K2")]
    assert (decision.status, decision.recommended, decision.readiness) == ("consensus", O3, "conditional")
    assert [reason.split(":")[0] for reason in decision.reasons] == ["Cobalt Systems", "Cobalt Systems"]
    assert decision.reasons[0].endswith("a current quote could undo Cobalt Systems's elimination, so the vote for Keep stands but is not ready "
                                        "to choose until a current quote is entered.")
    assert decision.reasons[1].endswith("Confirm its prices are still current, or enter a dated quote.")
    renewed_lines = tuple(item.model_copy(update={"quote_date": None, "quote_valid_until": V + timedelta(days=30),
                                                  "amount": "0" if item.id == "o2_maintenance" else item.amount}) for item in frame.option(O2).cost_lines)
    after = run(replace(frame, options=(frame.option(O1), replace(frame.option(O2), cost_lines=renewed_lines), frame.option(O3))), current,
                recorded_on=recorded_on)
    assert after.outcome == ("consensus", O2)


def test_an_upheld_failure_survives_a_renewal_that_brings_back_a_contesting_reading():
    """An uninvolved verification upheld the failure, so the contesting reading's return cannot undo the elimination."""
    frame, current = contested_rival({"quote_valid_until": V - timedelta(days=5)})
    verified = board(current.seats, current.cells, verifications=[Verification(O2, "K1", "fail", "upheld")], attestations=current.attestations)
    decision = run(frame, verified)
    assert [(item.option, item.rule) for item in decision.eliminated] == [(O2, "1c")]
    assert decision.readiness == "ready_to_choose"
    assert decision.reasons[1] == expired_on(5) + "; this cannot change the decision, because Cobalt Systems is eliminated by a must-have it fails."


@pytest.mark.parametrize("o2_lines, eliminated_by, kind", [
    pytest.param(cobalt(quote_valid_until=None), "1b", "note", id="rival-failing-a-must-have"),
    pytest.param(tuple(item.model_copy(update={"quote_valid_until": None}) for item in over_budget_with_an_expired_line()), "1a", "condition",
                 id="rival-failing-only-on-cost"),
])
def test_a_quote_past_its_freshness_window_counts_unless_a_must_have_rules_the_rival_out_on_other_grounds(o2_lines, eliminated_by, kind):
    recorded_on = V - timedelta(days=40)
    attestations = [attest(O2, "K1", "fail")] if eliminated_by == "1b" else []
    decision = run(frame_for(amber(), o2_lines), meeting((), attestations), recorded_on=recorded_on)
    assert [item.rule for item in decision.eliminated] == [eliminated_by]
    text = (f"Cobalt Systems: the quote for Upfront, Monthly fee, Installation and 2 more lines is past its 30-day freshness window, which ended "
            f"on {recorded_on + timedelta(days=30)}, before this valuation date, {V}: it has no quote date, so its window started on {recorded_on}, "
            "when this run started.")
    if kind == "note":
        assert decision.readiness == "ready_to_choose"
        assert decision.reasons == (READY_REASON, text + " This cannot change the decision, because Cobalt Systems fails a must-have on other "
                                    "grounds than its cost.")
    else:
        assert decision.readiness == "conditional"
        assert decision.reasons == (text + " Confirm its prices are still current, or enter a dated quote.",)


def test_a_stale_quote_on_the_chosen_option_and_a_lapsed_attestation_are_conditions():
    recorded_on = V - timedelta(days=40)
    lapsed = V - timedelta(days=1)
    decision = run(frame_for(amber(quote_valid_until=None), cobalt()), meeting((), [attest(O2, "K1", "pass", valid_until=lapsed)]),
                   recorded_on=recorded_on)
    assert decision.readiness == "conditional" and decision.decision_valid_through == recorded_on + timedelta(days=30)
    assert decision.reasons[0].startswith("Amber Supply: the quote for Upfront, Monthly fee, Installation and 2 more lines is past its 30-day")
    assert decision.reasons[1] == f"An owner attestation was valid through {lapsed}, before this valuation date, {V}."
    assert len(decision.reasons) == 2


def test_rule_1a_eliminates_both_usd_5000_offers_with_open_lines_against_a_usd_3000_budget_through_cost_bounds(monkeypatch):
    """calculation-readiness-4's case: each offer's known, non-negative subtotal already exceeds the budget."""
    calls = []
    real = eliminate.cost_bounds

    def spy(quote_option, currency, months, *, as_of):
        calls.append(quote_option.label)
        return real(quote_option, currency, months, as_of=as_of)

    monkeypatch.setattr(eliminate, "cost_bounds", spy)
    budget = criterion("K1", 1, "Total cost within the supplied budget", limit=Budget("3000", "USD"))
    offers = [option(O1, "Amber Supply", lines=quote(O1, "quote_o1", upfront="5000", recurring="?", installation="?", maintenance="?", tax_delivery="?")),
              option(O2, "Cobalt Systems", lines=quote(O2, "quote_o2", upfront="5000", recurring="?", installation="?", maintenance="?", tax_delivery="?")),
              option(O3, "Keep the current printer", baseline=True)]
    frame = make_frame(offers, (budget, criterion("K2", 2, "Prints 4-inch labels")), horizon=24)
    seats = [seat(letter, (O1, O2, O3, DEFER)) for letter in "ABC"]
    decision = decide(frame, board(seats), valuation_date=V)
    assert sorted(calls) == ["Amber Supply", "Cobalt Systems"]
    assert [(item.option, item.rule, item.criterion) for item in decision.eliminated] == [(O1, "1a", "K1"), (O2, "1a", "K1")]
    for item, name in zip(decision.eliminated, ("Amber Supply", "Cobalt Systems")):
        assert item.reason == (f"Even the lowest possible 24-month cost of {name}, USD 5000.00, exceeds the budget of USD 3000.00: its current priced "
                               "lines already total that, and nothing still open can lower it.")
    assert (decision.status, decision.recommended) == ("consensus", O3)
    # With the baseline also failing a must-have, none is feasible, as calculation-readiness-4's report is.
    none = decide(frame, board(seats, attestations=[attest(O3, "K2", "fail")]), valuation_date=V)
    assert (none.status, none.readiness) == ("no_feasible_option", "no_feasible_option")


# --- the relevance rule, against an independent oracle for each lapsed line -------------------------------------------


@st.composite
def freshness_inputs(draw):
    lines = []
    for option_id in (O1, O2, O3):
        for index in range(draw(st.integers(0, 3))):
            until = draw(st.one_of(st.none(), st.integers(-30, 30).map(lambda days: V + timedelta(days=days))))
            quoted = draw(st.one_of(st.none(), st.integers(-60, 0).map(lambda days: V + timedelta(days=days))))
            status = draw(st.sampled_from(("included", "included", "excluded", "not_applicable")))
            lines.append(QuoteLine(option_id, f"Option {option_id}", f"Line {index}", f"quote_{option_id.lower()}", status, until, quoted))
    chosen = draw(st.sampled_from((None, O1, O1)))
    survives = st.lists(st.frozensets(st.sampled_from(("expired", "stale"))), min_size=1, max_size=3)
    eliminated = {option_id: draw(survives) for option_id in (O2, O3) if draw(st.booleans())}
    # Totals often come from one small set, so a rival's lowest total often equals the choice's (the boundary).
    money = st.one_of(st.none(), st.sampled_from((0, 1000, 1840, 2500)).map(Decimal), st.integers(0, 5000).map(Decimal))
    return dict(valuation_date=V, recorded_on=V - timedelta(days=draw(st.integers(0, 45))),
                deadline=draw(st.one_of(st.none(), st.integers(-10, 10).map(lambda days: V + timedelta(days=days)))), lines=lines,
                attested_through=draw(st.lists(st.integers(-5, 30).map(lambda days: V + timedelta(days=days)), max_size=2)),
                chosen=chosen, labels={O1: "Amber", O2: "Cobalt", O3: "Keep"}, eliminated=eliminated, revisable=draw(st.sets(st.sampled_from((O1, O2, O3)))),
                chosen_high=draw(money), lowest={option_id: draw(money) for option_id in (O1, O2, O3)}, currency="USD")


def noted(inputs, option_id: str, kind: str, kinds: set[str]) -> bool:
    """The oracle: whether a lapse of this kind on this option, which has lapses of ``kinds``, is a note rather than a
    condition. An eliminated option's lapses are notes when one of its eliminations survives every kind it has."""
    chosen = inputs["chosen"]
    if option_id == chosen:
        return False
    if option_id in inputs["eliminated"]:
        return any(kinds <= survives for survives in inputs["eliminated"][option_id])
    low, high = inputs["lowest"][option_id], inputs["chosen_high"]
    return (kind == "expired" and chosen is not None and option_id not in inputs["revisable"] and low is not None and high is not None
            and low >= high)


@PROPERTY
@given(freshness_inputs())
def test_each_lapse_is_a_note_or_a_condition_as_the_rules_say_and_only_conditions_bound_the_validity_date(inputs):
    result = council_freshness(**inputs)
    assert bool(result.conditions) == (result.valid_through is not None and result.valid_through < V)
    applicable = [item for item in inputs["lines"] if item.applicable]
    ends = {id(item): council_readiness.line_valid_through(item, recorded_on=inputs["recorded_on"]) for item in applicable}
    bounds = [*inputs["attested_through"], *([inputs["deadline"]] if inputs["deadline"] else [])]
    kinds = {}
    for item in applicable:
        if ends[id(item)] < V:
            kinds.setdefault(item.option_id, set()).add("expired" if item.valid_until is not None else "stale")
    for item in applicable:
        end = ends[id(item)]
        kind = "expired" if item.valid_until is not None else "stale"
        mentioned = f"{inputs['labels'][item.option_id]}: the quote for"
        marker = "expired on" if kind == "expired" else "freshness window"
        in_notes = any(text.startswith(mentioned) and marker in text for text in result.notes)
        in_conditions = any(text.startswith(mentioned) and marker in text for text in result.conditions)
        if end >= V:
            bounds.append(end)
            continue
        expected = noted(inputs, item.option_id, kind, kinds[item.option_id])
        assert (in_notes, in_conditions) == (expected, not expected)
        if not expected:
            bounds.append(end)
    # The validity date is the earliest date the decision rests on: every condition's date, and none of the notes'.
    assert result.valid_through == min(bounds, default=None)


# --- renewing a ready decision's lapsed rival quotes never changes its option or its readiness ---------------------------

UNTIL = (None, V - timedelta(days=5), V + timedelta(days=20))
DATED = (None, V - timedelta(days=40), V - timedelta(days=5))


@st.composite
def dated_meetings(draw):
    """Amber's current quote, Cobalt's quote with random amounts and dates (and sometimes a discount from its own promotion),
    a must-have, the budget and a preference; the seats' readings of Cobalt cite E7 or Cobalt's quote, and the owner
    attests Amber's and the baseline's must-haves and sometimes one of Cobalt's cells, its budget included (as met, as not
    applicable or as failed)."""
    values = {kind: draw(st.sampled_from(("0", "500", "1500", "4000", "?"))) for kind in ("upfront", "recurring", "installation", "maintenance", "tax_delivery")}
    lines = list(quote(O2, "quote_o2", **values))
    if draw(st.booleans()):
        lines.append(line("o2_discount", "Loyalty discount", "discount", draw(st.sampled_from(("300", "900"))), source="quote_o2_promo"))
    for index, item in enumerate(lines):
        until, dated = draw(st.sampled_from(UNTIL)), draw(st.sampled_from(DATED))
        lines[index] = item.model_copy(update={"quote_valid_until": until, "quote_date": None if until is not None and dated is not None and dated > until else dated})
    criteria = (criterion("K1", 1, "Prints 4-inch labels"), criterion("K2", 2, "Within budget", limit=Budget(draw(st.sampled_from(("1500", "3000"))), "USD")),
                criterion("K3", 3, "Easy to learn", must=False))
    frame = make_frame([option(O1, "Amber Supply", lines=amber()), option(O2, "Cobalt Systems", lines=tuple(lines)), option(O3, "Keep", baseline=True)],
                       criteria, horizon=12)
    seats = [seat(letter, draw(st.permutations(frame.alternatives))) for letter in "ABC"]
    cells = []
    for letter in "ABC":
        for criterion_id in ("K1", "K2", "K3"):
            verdict = draw(st.sampled_from(("pass", "fail", "fail", None)))
            if verdict is not None:
                cells.append(reading(letter, O2, criterion_id, verdict, handles=draw(st.sampled_from((("E7",), ("quote_o2",), ("quote_o2_promo",))))))
    verifications = [Verification(O2, "K1", draw(st.sampled_from(("pass", "fail"))), draw(st.sampled_from(("upheld", "rejected"))))] if draw(st.booleans()) else []
    attestations = [attest(O1, "K1"), attest(O1, "K2"), attest(O3, "K1"), attest(O3, "K2")]
    extra = draw(st.sampled_from((None, (O2, "K1", "fail"), (O2, "K1", "fail"), (O2, "K1", "fail"), (O2, "K2", "fail"), (O2, "K1", "pass"),
                                  (O2, "K2", "pass"), (O2, "K2", "not_applicable"))))
    if extra:
        attestations.append(attest(*extra))
    return frame, board(seats, cells, verifications=verifications, attestations=attestations), V - timedelta(days=draw(st.integers(0, 45)))


def renewed(frame, recorded_on, chosen, amount: str | None):
    """Every lapsed line (expired, or past its 30-day window) of every option but the chosen one, current again: at its old
    amount when ``amount`` is None, otherwise each included line, its amount known or not, at ``amount``."""
    options = []
    for item in frame.options:
        lines = []
        for part in item.cost_lines:
            end = part.quote_valid_until if part.quote_valid_until is not None else (part.quote_date or recorded_on) + timedelta(days=30)
            lapsed = item.id != chosen and part.status != "not_applicable" and end < V
            update = {"quote_valid_until": V + timedelta(days=30), "quote_date": V} if lapsed else {}
            if lapsed and amount is not None and part.status == "included":
                update.update({"amount": amount, "unknown_reason": None})
            lines.append(part.model_copy(update=update))
        options.append(replace(item, cost_lines=tuple(lines)))
    return replace(frame, options=tuple(options))


P7 = (*contested_rival({"quote_valid_until": V - timedelta(days=5)}), V - timedelta(days=10))
FALL_THROUGH = (frame_for(amber(), monthly_fee_expired()), meeting((*agree("AB", O2, "K1", "fail", handles=("E7",)),
                                                                    reading("C", O2, "K1", "pass", handles=("quote_o2",))),
                                                                   ranking=(O2, O1, DEFER, O3)), V - timedelta(days=10))


def awaiting_rival():
    """Amber's total is USD 2,000. Cobalt's current upfront line is USD 2,500 and its installation quote expired, so it
    cannot undercut Amber; the owner attests Cobalt's must-have budget as met while the calculator leaves it open, and
    Cobalt's 'easy to learn' readings make rule 5 point to it, so the choice is conditional and Cobalt's lapse is a note."""
    criteria = (criterion("K1", 1, "Within USD 3,000", limit=Budget("3000", "USD")), criterion("K2", 2, "Prints labels"),
                criterion("K3", 3, "Easy to learn", must=False))
    lapsed = {"quote_valid_until": V - timedelta(days=3)}
    cobalt_lines = (line("o2_upfront", "Upfront", "upfront", "2500", source="quote_o2"),
                    line("o2_installation", "Installation", "installation", "100", source="quote_o2_install", **lapsed),
                    *(line(f"o2_{kind}", kind, kind, None, status="not_applicable", source="quote_o2") for kind in ("recurring", "maintenance", "tax_delivery")))
    frame = make_frame([option(O1, "Amber Supply", lines=quote(O1, "quote_o1", upfront="2000")), option(O2, "Cobalt Systems", lines=cobalt_lines),
                        option(O3, "Keep", baseline=True)], criteria, horizon=12)
    meeting_board = board([seat(letter, (O1, O2, DEFER, O3)) for letter in "ABC"], agree("AB", O2, "K3", "pass"),
                          attestations=[attest(O1, "K1"), attest(O1, "K2"), attest(O2, "K1"), attest(O2, "K2")])
    return frame, meeting_board, V - timedelta(days=10)


def test_renewing_a_noted_rival_lapse_can_lift_a_condition_of_a_conditional_decision():
    """Cobalt's lapse is a note: Cobalt cannot undercut Amber. Renewed at USD 100,000, Cobalt's total breaks the budget it is
    still subject to (the owner's 'pass' does not stop rule 1a), rule 1a eliminates it, rule 5 then points to Amber and the
    choice becomes ready. So on a decision that is already conditional, renewing a noted lapse can lift a condition; the
    renewal property below checks ready decisions only."""
    frame, current, recorded_on = awaiting_rival()
    before = decide(frame, current, valuation_date=V, recorded_on=recorded_on)
    assert (before.outcome, before.readiness) == (("consensus", O1), "conditional")
    assert before.reasons[0] == "Your ranked criteria point to Cobalt Systems; the advisers' overall judgment points to Amber Supply."
    assert before.reasons[-1].endswith("so a current quote cannot undercut Amber Supply.")
    assert before.decision_valid_through is None or before.decision_valid_through >= V
    after = decide(renewed(frame, recorded_on, O1, "100000"), current, valuation_date=V, recorded_on=recorded_on)
    assert (after.outcome, after.readiness, [(item.option, item.rule) for item in after.eliminated]) == (("consensus", O1), "ready_to_choose", [(O2, "1a")])


@PROPERTY
@given(dated_meetings())
@example(P7)
@example(FALL_THROUGH)
@example(two_eliminations_each_surviving_one_lapse())
def test_renewing_every_lapsed_rival_quote_of_a_ready_decision_changes_neither_its_option_nor_its_readiness(case):
    frame, current, recorded_on = case
    decision = decide(frame, current, valuation_date=V, recorded_on=recorded_on)
    if decision.readiness != "ready_to_choose":
        event("not ready")
        return
    noted = [reason for reason in decision.reasons[1:] if "quote for" in reason]
    event("ready with a noted rival lapse" if noted else "ready with nothing lapsed")
    for amount in (None, "0", "100000"):
        after = decide(renewed(frame, recorded_on, decision.recommended, amount), current, valuation_date=V, recorded_on=recorded_on)
        assert (after.recommended, after.readiness) == (decision.recommended, "ready_to_choose"), (amount, decision.reasons, after.reasons)
