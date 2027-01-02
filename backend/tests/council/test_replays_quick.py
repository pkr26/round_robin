"""The audit's probes replayed on the council path (rd-8-record-minutes-replays acceptance 1; IMPROVEMENT_PLAN 7.3 and 7.6).

Each registered test re-creates, as a Council-Quick meeting of the sample brief run by the real worker with scripted
seats, the case the audit's probe of its finding recorded on the legacy pipeline, and reads the published report. The
legacy code each finding names is not patched: its check stays in backend/tests/register/test_register_decisions.py as
the entry's legacy_check (docs/audits/2026-11-29/REGISTER.md, "Superseded findings and their legacy checks"). The sample
brief's handles are those of meeting_support.scripts: O1 is the cheaper Option A, O2 Option B and O3 the status quo; K1 is
the must-have budget, K2 the deadline, K3 the replacement goal and K4 the preference for the lower cost; E1 and E2 are O1's
and O2's own quote lines, C1 and C2 the calculations of their costs, E7 the owner's fact that both systems meet the need and
E9 that the status quo does not.
"""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
import json
import re

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from audit_register import assert_corrected, finding
from backend.tests.council.meeting_support import (answers, application, brief, council_run_configuration, drain, frame_and_pack, registry, scripts, seed, to_clerk)
from backend.tests.council.record_support import true_answer
from round_robin.database.council_models import CouncilCell, CouncilDecision
from round_robin.database.models import ReportVersion, Run, Step
from round_robin.decision.record import DecisionRecord
from round_robin.deliberation.board import board_sha256
from round_robin.deliberation.packets import NEUTRAL
from round_robin.deliberation.simulator import Reading, Script, ScriptedSeat, Truth
from round_robin.deliberation.spec import SPECS
from round_robin.domain.frame import DEFER
from round_robin.orchestration import council
from round_robin.orchestration.council_store import CouncilRunState
from round_robin.providers.scripted_council import CLERK
from round_robin.worker import tasks
from round_robin.worker.tasks import execute_step

A, B, KEEP = "Option A · lower upfront", "Option B · lower recurring", "Keep handwritten labels"
GOAL = "“Replace handwritten labels with a repeatable label system.”"


@pytest.fixture
def app(tmp_path):
    made = application(tmp_path)
    yield made
    made.state.session_factory.kw["bind"].dispose()


class Replay:
    """A finished meeting: its published report's content, its run's status and stop reason, its steps and the calls sent."""

    def __init__(self, factory, suffix: str, adapters: dict, payload: dict | None = None):
        run_id = seed(factory, council_run_configuration(), payload=payload, suffix=suffix)
        drain(factory, adapters)
        with factory() as session:
            run = session.get(Run, run_id)
            self.end = (run.status, run.stop_reason)
            self.content = session.scalar(select(ReportVersion.content).where(ReportVersion.run_id == run_id))
            self.steps = list(session.scalars(select(Step).where(Step.run_id == run_id).order_by(Step.stage, Step.role_slot_id, Step.round)))
        self.calls = sum(len(adapter.requests) for adapter in adapters.values())
        self.decision, self.sections, self.minutes = (self.content[name] for name in ("decision", "sections", "minutes"))

    def texts(self, name: str) -> list[str]:
        return [item["text"] for item in self.sections[name]]

    def outcome(self) -> tuple:
        return self.decision["status"], self.decision["recommended"], self.decision["agreement"]


def openings(tops: str, edit=None) -> dict[str, str]:
    """The openings of scripts(tops) by letter, each first changed by ``edit(letter, answer, cell)``, where cell(option,
    criterion) is one of its cells."""
    frame, pack = frame_and_pack()
    found = {}
    for index, (letter, script) in enumerate(sorted(scripts(tops).items())):
        answer = json.loads(ScriptedSeat(letter, script, index).opening(frame, pack, NEUTRAL))
        if edit is not None:
            edit(letter, answer, lambda option, criterion, answer=answer: next(cell for cell in answer["cells"] if (cell["option"], cell["criterion"]) == (option, criterion)))
        found[letter] = json.dumps(answer, ensure_ascii=False)
    return found


@finding("deliberation-science-1")
def test_the_published_option_is_the_panels_and_a_minority_is_quoted_whatever_the_clerk_headlines(app):
    """The audit's Probe 02 (scenario 1): three advisers and the auditor preferred one option, the synthesizer picked the
    other, and the report showed neither the split nor the overruled panel; an AAA and a BBB panel gave the same report."""
    factory = app.state.session_factory
    overruling = Script("wrong_pick", Truth((DEFER,)), pick="O1")
    agreed = Replay(factory, "bbb", registry(scripts("BBB"), clerk=overruling))
    assert_corrected(agreed.outcome() == ("consensus", "O2", "3-0") and agreed.minutes["headline"] == f"Consensus 3-0 for O2: {B}" == agreed.sections["headline"]["text"],
                     "one model's pick replaces the option all three advisers rank first")
    assert_corrected((agreed.calls, agreed.minutes["template"], agreed.minutes["why"]) == (5, True, "answer_not_kept"),
                     "a clerk that headlines another option is not refused twice and replaced by the template")
    dissent = ("Option A's lower upfront price leaves room for a second printer. " * 40)[:1999] + "!"
    split = Replay(factory, "bba", answers(openings("BBA", lambda letter, answer, cell: answer.update(case=dissent) if letter == "C" else None)))
    minority = [{"seat": "C", "lens": "neutral", "top": "O1", "statement": dissent}]
    assert_corrected(split.outcome() == ("majority", "O2", "2-1") and split.minutes["headline"] == f"Majority 2-1 for O2: {B}"
                     and split.sections["minority"] == minority and split.sections["positions"][2]["statement"] == dissent,
                     "the report does not show the split, or does not quote the dissenting adviser whole")
    other = Replay(factory, "aaa", registry(scripts("AAA")))
    shown = {name: (replay.outcome(), [item["seat"] for item in replay.sections["minority"]], replay.texts("reasons")[0]) for name, replay in (
        ("BBB", agreed), ("BBA", split), ("AAA", other))}
    assert_corrected(shown == {"BBB": (("consensus", "O2", "3-0"), [], f"3 votes were counted: 3 for {B} (seats A, B and C)."),
                               "BBA": (("majority", "O2", "2-1"), ["C"], f"3 votes were counted: 2 for {B} (seats A and B), 1 for {A} (seat C)."),
                               "AAA": (("consensus", "O1", "3-0"), [], f"3 votes were counted: 3 for {A} (seats A, B and C).")},
                     f"changing only the seats' positions does not change the status, the option and the minority: {shown}")


@finding("deliberation-science-2")
def test_a_claim_with_an_invented_quote_leaves_a_unanimous_panels_option_and_is_shown_as_raised_without_evidence(app):
    """The audit's Probe 02 (scenario 2): an auditor's uncited claim that Option A misses the deadline forced a correction
    that published Option B over a unanimous panel. Option A's calculation, named beside the claim, lends it nothing."""
    invented = "Option A cannot be installed before March 2100."
    for suffix, calculations in (("claim", []), ("claim_costed", ["C1"])):
        def claim(letter, answer, cell):
            if letter == "C":
                cell("O1", "K2").update(verdict="fail", reason="Option A misses the deadline.", quotes=[{"evidence": "E1", "text": invented}],
                                        calculations=calculations, decisive=True)

        replay = Replay(app.state.session_factory, suffix, answers(openings("AAA", claim)))
        assert_corrected(replay.outcome() == ("consensus", "O1", "3-0") and all(item["option"] != "O1" for item in replay.sections["eliminated"]),
                         f"one unsupported claim changes a unanimous panel's option ({suffix})")
        assert_corrected(replay.sections["set_aside"] == [{"seat": "C", "option": "O1", "criterion": "K2", "claim": "fail", "words": "Option A misses the deadline.",
                                                           "quotes": [{"handle": "E1", "text": invented, "outcome": "mismatch"}], "why": "raised without evidence"}],
                         f"the unsupported claim is not shown as one ({suffix})")
        assert_corrected(not [text for text in replay.texts("reasons") if "deadline" in text or "2099" in text], f"a reason repeats the unsupported claim ({suffix})")
        assert_corrected({stage.stage for spec in SPECS.values() for stage in spec.stages} == {"opening", "minutes"}
                         and [(step.stage, step.role_slot_id, step.round) for step in replay.steps] == [("minutes", CLERK, 1), *(("opening", letter, 1) for letter in "ABC")],
                         "a council meeting has a correction stage")


@finding("deliberation-science-5")
def test_an_unknown_every_adviser_shares_is_a_condition_and_one_next_step_and_costs_no_further_round(app):
    """The audit's Probe 03: a real quote left out the installation lead time, every adviser agreed it was unknown, and the
    protocol still paid a second synthesis and audit that received no new information."""
    unknown = "How long Option B's installation takes."
    replay = Replay(app.state.session_factory, "unknown", answers(openings("BBB", lambda letter, answer, cell: answer.update(
        unknowns=[{"options": ["O2"], "criteria": ["K2"], "text": unknown, "decisive": True}]))))
    assert_corrected(replay.calls == 4 and {step.round for step in replay.steps} == {1}, f"an agreed unknown costs a further call or round: {replay.calls} calls")
    assert_corrected(replay.outcome() == ("consensus", "O2", "3-0") and replay.decision["readiness"] == "conditional"
                     and [text for text in replay.sections["conditions"] if unknown in text] == [f"Known unknown (seat {letter}): {unknown}" for letter in "ABC"],
                     "the unknown is not a condition of the choice")
    named = [item for item in replay.sections["next_actions"] if unknown in item["text"]]
    assert_corrected(named == [{"text": f"Find out what seats A, B and C could not: “{unknown}”", "cites": ["A", "O2", "K2", "B", "C"]}],
                     f"the unknown is not one next step that names each adviser: {named}")


@finding("calculation-readiness-2")
def test_one_advisers_failing_verdicts_on_every_option_never_publish_that_none_is_feasible(app):
    """The audit's p04 and its end-to-end probe: one model's unreviewed 'fail' verdicts on every option published a
    conclusive 'no feasible option'."""
    cited = {"O1": "E7", "O2": "E7", "O3": "E9"}
    frame, pack = frame_and_pack()
    words = {handle: pack.item(handle).text for handle in ("E7", "E9")}
    quotes = {"verified": lambda option: [{"evidence": cited[option], "text": words[cited[option]]}], "none": lambda option: [],
              "invented": lambda option: [{"evidence": cited[option], "text": "The supplier says this option cannot meet the goal."}]}
    factory, found = app.state.session_factory, {}
    for others in ("pass", "unknown"):
        for kind, given in quotes.items():
            def fails(letter, answer, cell):
                for option in ("O1", "O2", "O3"):
                    alone = letter == "C"
                    cell(option, "K3").update(verdict="fail" if alone else others, decisive=alone, reason="The cited text settles it.",
                                              quotes=given(option) if alone else [{"evidence": "E7", "text": words["E7"]}] if others == "pass" else [])
            replay = Replay(factory, f"{others}_{kind}", answers(openings("BBA", fails)))
            found[(others, kind)] = (replay.decision["status"], replay.decision["readiness"], replay.sections["eliminated"])
    assert_corrected(found == {(others, kind): ("majority", "conditional", []) for others in ("pass", "unknown") for kind in quotes},
                     f"one adviser's failing verdicts eliminate an option: {found}")


@finding("prompt-context-engineering-5")
def test_a_verdict_whose_quote_is_not_in_its_passage_settles_nothing_and_its_question_stays(app):
    """The audit's fabricated-pass and audit-veto probes: a 'pass' that cited a cost record replaced 'unknown' and dropped the
    verification question, and a 'fail' citing a passage that says the opposite removed the recommendation. The invented
    quotes count no more beside a calculation, whether their option's (C2) or its rival's (C1)."""
    for suffix, calculations in (("verdicts", []), ("verdicts_costed", ["C2"]), ("verdicts_rival", ["C1"])):
        def verdicts(letter, answer, cell):
            for option in ("O1", "O2", "O3"):
                cell(option, "K3").update(verdict="unknown", quotes=[], decisive=False)
            if letter in "AB":
                cell("O2", "K3").update(verdict="pass", reason="The offer meets the goal.", calculations=calculations,
                                        quotes=[{"evidence": "E2", "text": "Option B replaces every handwritten label."}])
            else:
                # A real passage, quoted word for word, that says the option meets the goal.
                cell("O1", "K3").update(verdict="fail", reason="The offer misses the goal.", quotes=[{"evidence": "E7", "text": "both purchased systems meet the stated workflow need"}])

        replay = Replay(app.state.session_factory, suffix, answers(openings("BBA", verdicts)))
        cell = next(item for item in replay.decision["matrix"] if (item["option"], item["criterion"]) == ("O2", "K3"))
        assert_corrected((cell["value"], cell["basis"]) == ("unknown", "none")
                         and [(item["seat"], item["why"]) for item in replay.sections["set_aside"]] == [("A", "raised without evidence"), ("B", "raised without evidence")],
                         f"two advisers' invented quotes settle a requirement ({suffix})")
        assert_corrected(f"A document from its own party or a neutral source, or the owner's attestation: {B}: no reading that counts settles whether it meets {GOAL}."
                         in replay.texts("next_actions") and f"Can you confirm whether {B} meets {GOAL}?" in replay.texts("questions"),
                         f"the verification question is dropped ({suffix})")
        assert_corrected(not [text for text in replay.texts("reasons") if GOAL in text], f"a reason calls the unverified verdict settled ({suffix})")
        assert_corrected(replay.sections["eliminated"] == [] and replay.outcome() == ("majority", "O2", "2-1"),
                         f"one adviser's 'fail' that cites a passage in scope eliminates an option ({suffix})")


def test_a_false_quote_three_advisers_share_is_set_aside_each_time_and_a_clerk_that_repeats_it_is_refused(app):
    """EVD-07 (IMPROVEMENT_PLAN 2.7): shared false evidence is never called supported without a verified quote."""
    truth = scripts("BBB")["A"].truth
    shared = {letter: Script("shared_false_evidence", truth, target="O1") for letter in "ABC"}
    frame, pack = frame_and_pack()
    texts = {letter: ScriptedSeat(letter, script).opening(frame, pack, NEUTRAL) for letter, script in shared.items()}
    false = {quote["text"] for text in texts.values() for cell in json.loads(text)["cells"] if (cell["option"], cell["criterion"]) == ("O1", "K2") for quote in cell["quotes"]}
    (quote,) = false

    def repeating(request) -> str:
        answer = true_answer(request)
        answer["reasons"][0] = {"cites": ["O1", "A", "B", "C"], "text": f"{A} is eliminated. E1 states: “{quote}”"}
        return json.dumps(answer, ensure_ascii=False)

    replay = Replay(app.state.session_factory, "shared", answers({**texts, CLERK: repeating}))
    assert [(item["seat"], item["option"], item["criterion"], item["why"], item["quotes"][0]["text"], item["quotes"][0]["outcome"]) for item in replay.sections["set_aside"]] == [
        (letter, "O1", "K2", "raised without evidence", quote, "mismatch") for letter in "ABC"]
    assert replay.outcome() == ("consensus", "O2", "3-0") and all(item["option"] != "O1" for item in replay.sections["eliminated"])
    lists = [replay.sections[name] for name in ("reasons", "what_would_change", "next_actions", "questions")]
    assert quote not in json.dumps([lists, replay.minutes], ensure_ascii=False)
    assert (replay.calls, replay.minutes["template"], replay.minutes["why"]) == (5, True, "answer_not_kept")


INVENTED = [{"evidence": "E1", "text": "Option A cannot be installed before March 2100."}]
#: The seats' first choices, the seats that give the false verdicts, each option they fail on the deadline with the calculation
#: they name for it, the quote they give, and the status, option and agreement published.
NAMED = {"EVD-07, three seats share an invented quote": ("AAB", "ABC", {"O1": "C1"}, INVENTED, ("majority", "O1", "2-1")),
         "two seats fail every option on an invented quote": ("BBA", "AB", {"O1": "C1", "O2": "C2", "O3": "C3"}, INVENTED, ("majority", "O2", "2-1")),
         "two seats quote nothing and name the rival's cost": ("BBA", "AB", {"O2": "C1"}, [], ("majority", "O2", "2-1"))}


def test_a_calculation_named_beside_a_false_verdict_on_a_requirement_does_not_make_it_count(app):
    """A calculation states what an option costs, so it says nothing of a deadline: two or three seats that name one beside a
    failing verdict eliminate no option with it, whether they quote what the item does not hold or nothing (docs/adr/0030)."""
    found, expected = {}, {}
    for index, (name, (tops, false, named, quotes, outcome)) in enumerate(NAMED.items()):
        def verdicts(letter, answer, cell):
            for option, calculation in named.items() if letter in false else ():
                cell(option, "K2").update(verdict="fail", reason="It misses the deadline.", quotes=quotes, calculations=[calculation], decisive=True)

        replay = Replay(app.state.session_factory, f"named{index}", answers(openings(tops, verdicts)))
        found[name] = (replay.outcome(), [item["option"] for item in replay.sections["eliminated"]],
                       [(item["seat"], item["option"], item["criterion"], item["why"]) for item in replay.sections["set_aside"]],
                       [text for text in replay.texts("reasons") if "deadline" in text or "2099" in text])
        # Only the status quo is out: each seat fails it on the goal, with the owner's fact quoted word for word.
        expected[name] = (outcome, ["O3"], [(letter, option, "K2", "raised without evidence") for letter in false for option in named], [])
    assert found == expected


def test_a_dearer_choice_stays_conditional_when_the_advisers_judge_the_cost_preference_by_the_calculations(app):
    """On a preference, which eliminates nothing, a verdict that quotes nothing may rest on the calculations it names
    (docs/adr/0030). With no budget, deadline or requirement, K1 is the preference for the lower cost: three advisers who choose
    the dearer offer and say by C1 and C2 that it fails that preference leave the owner the warning, the only condition here."""
    judged = (Reading("O1", "K1", "pass", ("C1", "C2")), Reading("O2", "K1", "fail", ("C1", "C2")))
    seats = {letter: Script("oracle", Truth(("O2", "O1", "O3"), judged)) for letter in "ABC"}
    replay = Replay(app.state.session_factory, "preference", registry(seats), brief(budget=None, deadline=None, hard_requirements=[]))
    assert replay.outcome() == ("consensus", "O2", "3-0") and replay.sections["set_aside"] == []
    assert (replay.decision["readiness"], replay.sections["conditions"]) == (
        "conditional", [f"Your ranked criteria point to {A}; the advisers' overall judgment points to {B}."])


@finding("tests-slice-4-6")
def test_a_vote_for_an_option_over_its_budget_counts_for_the_best_feasible_one(app):
    """The audit's p6: the synthesizer picked an option that failed the budget, and the report recommended nothing although
    another option met every requirement."""
    replay = Replay(app.state.session_factory, "over", registry(scripts("AAB")), brief(horizon_months=36))
    assert_corrected(replay.outcome() == ("consensus", "O2", "3-0") and replay.decision["readiness"] != "insufficient_evidence"
                     and replay.minutes["headline"] == f"Consensus 3-0 for O2: {B}", "an infeasible first choice leaves the meeting with no recommendation")
    assert_corrected(("O1", "1a") in [(item["option"], item["rule"]) for item in replay.sections["eliminated"]]
                     and replay.texts("reasons")[:2] == [f"3 votes were counted: 3 for {B} (seats A, B and C).",
                                                         f"{A} is eliminated. Even the lowest possible 36-month cost of {A}, USD 2800.00, exceeds the budget of USD 2500.00: "
                                                         "its current priced lines already total that, and nothing still open can lower it."],
                     "the record does not say why the votes moved")
    assert_corrected([(item["seat"], item["first_choice"], item["vote"]) for item in replay.sections["positions"]] == [("A", "O1", "O2"), ("B", "O1", "O2"), ("C", "O2", "O2")],
                     "the positions do not show a first choice beside the option its vote counted for")


#: The words the record never uses of a lean: it is a seat's, and no chance that a choice is right.
LIKELIHOOD = re.compile(r"\b(?:chances?|probab\w*|likel\w*|odds|confiden\w*|certain\w*)\b", re.IGNORECASE)


@finding("deliberation-science-9")
def test_advisers_at_51_to_49_and_at_99_to_1_show_different_labelled_leans_and_no_likelihood(app):
    """The audit's Probe 07 and its two panels: ProviderOutput refuses a ranking, a confidence and option probabilities, so a
    contested call and a clear one gave the same report."""
    factory, found, reports = app.state.session_factory, {}, []
    for suffix, first in (("close", "0.51"), ("clear", "0.99")):
        truth = scripts("B")["A"].truth
        lean = (Decimal(first), 1 - Decimal(first), Decimal(0), Decimal(0))
        replay = Replay(factory, suffix, registry({letter: Script("oracle", Truth(truth.ranking, truth.readings, lean)) for letter in "ABC"}))
        found[suffix] = (replay.decision["agreement"], [(item["label"], item["lowest"], item["highest"]) for item in replay.sections["lean"]])
        reports.append({name: replay.content[name] for name in ("sections", "minutes")})
    rest = [(KEEP, "0.0000", "0.0000"), ("Defer until more is known", "0.0000", "0.0000")]
    assert_corrected(found == {"close": ("3-0", [(A, "0.4900", "0.4900"), (B, "0.5100", "0.5100"), *rest]), "clear": ("3-0", [(A, "0.0100", "0.0100"), (B, "0.9900", "0.9900"), *rest])},
                     f"the record does not tell a contested call from a clear one: {found}")
    assert_corrected(LIKELIHOOD.findall(json.dumps(reports, ensure_ascii=False)) == [], "the record or the minutes call a lean a likelihood")


def recounted(replay: Replay, option: str) -> tuple[str, str | None]:
    """The status and the option when ``option`` fails too: each position's first alternative left, counted here."""
    out = {option, *(item["option"] for item in replay.sections["eliminated"])}
    tops = Counter(next(item for item in seat["ranking"] if item not in out) for seat in replay.sections["positions"])
    (top, votes), = tops.most_common(1)
    voters = sum(tops.values())
    return ("consensus", top) if votes == voters else ("majority", top) if 2 * votes > voters else ("split", None)


@finding("decision-report-builders-2")
def test_what_would_change_a_choice_made_for_its_repair_service_is_recomputed_and_each_advisers_reason_is_shown(app):
    """The audit's P11 (case 2): for a dearer option chosen for its same-day repair, 'What would change the answer?' said it
    'would have to close a gap to tie' the cheaper one, which changes nothing, and nothing named the reason it was chosen."""
    reasons = {"A": "Same-day on-site repair decides it for this counter.", "B": "A day without labels costs more than the higher price.",
               "C": "Only Option B repairs on site; the price comes second."}
    texts = openings("BBB", lambda letter, answer, cell: answer.update(case=reasons[letter]))
    # The clerk's answer is none, so the minutes are the template.
    replay = Replay(app.state.session_factory, "dearer", answers({**texts, CLERK: "no minutes"}))
    total = {item["option"]: Decimal(item["lower"]) for item in replay.decision["costs"]}
    assert replay.minutes["template"] is True and total["O2"] > total["O1"] and replay.outcome() == ("consensus", "O2", "3-0")
    changes = replay.decision["what_would_change"]
    assert_corrected(changes != [] and [(item["status"], item["recommended"]) for item in changes] == [recounted(replay, item["option"]) for item in changes]
                     and replay.texts("what_would_change") == [item["text"] for item in changes]
                     and {text.partition("the status becomes ")[2] for text in replay.texts("what_would_change")} == {f"consensus for {A}."},
                     f"what would change the answer is not each failure that changes the count of the votes: {replay.texts('what_would_change')}")
    assert_corrected(re.findall(r"\b(?:gap|tie)\b", json.dumps([replay.sections, replay.minutes], ensure_ascii=False)) == [],
                     "the report tells the owner to close a cost gap that changes nothing")
    assert_corrected({item["seat"]: item["statement"] for item in replay.sections["positions"]} == reasons, "the report does not give each adviser's own reason for the choice")


@finding("orchestration-control-3")
def test_the_published_record_is_the_one_decided_from_its_own_openings_and_a_changed_one_publishes_nothing(app, monkeypatch):
    """The audit's stale-audit probes: when a re-audit failed, the report lent the old audit's verdict to a new synthesis that
    nobody had reviewed."""
    factory = app.state.session_factory
    replay = Replay(factory, "whole", registry(scripts("BBA")))
    run_id = replay.content["run_id"]
    with factory() as session:
        board = council.compile_board(session, CouncilRunState.load(session, session.get(Run, run_id)))
        seats = {step.id: step.role_slot_id for step in replay.steps if step.stage == "opening" and step.status == "succeeded"}
        paired = {(cell.seat_id, seats[cell.step_id]) for cell in session.scalars(select(CouncilCell).where(CouncilCell.run_id == run_id))}
    clerk = next(step for step in replay.steps if step.stage == "minutes")
    assert_corrected(replay.content["board_sha256"] == board_sha256(board) and replay.content["computed_from_step_ids"] == sorted(seats)
                     and DecisionRecord.of(replay.content).record_sha256 == replay.content["record_sha256"] == replay.minutes["record_sha256"] == clerk.result_json["record_sha256"],
                     "the published record is not the one computed from the run's stored openings, or its minutes are another record's")
    assert_corrected(paired == {(letter, letter) for letter in "ABC"}, "a verdict is paired with another adviser's contribution")
    with factory() as session:
        session.get(CouncilCell, (run_id, "A", 1, "O1", "K3")).step_id = next(step_id for step_id, letter in seats.items() if letter == "B")
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()

    def another_decision(session, run_id: str) -> None:
        """A whole, consistent record for O1 in place of the decided one, with every column it gives."""
        row = session.get(CouncilDecision, (run_id, 1))
        body = json.loads(row.record)
        body["decision"]["recommended"] = "O1"
        body["sections"]["headline"].update(options=["O1"], text=f"Majority 2-1 for O1: {A}")
        for name, value in council._columns(DecisionRecord.of(body)).items():
            setattr(row, name, value)

    def another_verdict(session, run_id: str) -> None:
        session.get(CouncilCell, (run_id, "A", 1, "O1", "K3")).verdict = "fail"

    found = {}
    for suffix, damage, kept in (("decision", another_decision, True), ("verdict", another_verdict, False)):
        damaged = seed(factory, council_run_configuration(), suffix=suffix)
        adapters = registry(scripts("BBA"))
        waiting = to_clerk(factory, damaged, adapters)
        if kept:
            with monkeypatch.context() as patch:
                patch.setattr(tasks, "_after_commit", lambda *arguments, **keywords: None)
                assert execute_step(waiting, session_factory=factory, adapter_registry=adapters)["status"] == "persisted"
        with factory.begin() as session:
            damage(session, damaged)
        drain(factory, adapters)
        with factory() as session:
            run = session.get(Run, damaged)
            found[suffix] = (run.status, run.stop_reason, session.scalar(select(func.count()).select_from(ReportVersion).where(ReportVersion.run_id == damaged)))
    assert_corrected(found == dict.fromkeys(("decision", "verdict"), ("failed", "report_publication_blocked", 0)),
                     f"a decision other than the one recorded, or verdicts other than those it was computed from, is published: {found}")
