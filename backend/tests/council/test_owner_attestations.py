"""The owner's attestations on a finished council meeting, through the real route (rd-9-owner-attestations; docs/adr/0031).

The meetings decide the golden briefs C1 and C3 (evals/golden/cases.py), which quote two inventory apps over 24 months: O1 is
Shopline at USD 1,640 and O2 StockSync at USD 2,180, and O3 the added option to keep things as they are. K1 is the must-have budget
of USD 3,000 and K2 the brief's one requirement; E1 and E2 are O1's and O2's own quote lines, E4 the owner's fact about K2, and C1
the calculation of O1's cost. Three scripted seats answer, and the real worker runs each meeting to its first decision.

The first four tests are the closing tests of this item's findings: the audit's cases on the council path. The legacy checks of the
first two stay in backend/tests/register/test_register_decisions.py (docs/audits/2026-11-29/REGISTER.md, "Superseded findings and
their legacy checks").
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import shutil
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select, text

from audit_register import assert_corrected, finding
from backend.tests.council.documented import pins
from backend.tests.council.meeting_support import (OWNER, advanced, answers, application, broken_ledger, command, council_run_configuration, drain,
                                                   frame_and_pack, registry, sealed, seed, start, steps)
from evals.golden.cases import cases, local_today
from round_robin.api import assessments
from round_robin.api.auth import require_owner
from round_robin.database.council_models import CouncilCell, CouncilDecision, CouncilQuote
from round_robin.database.models import Event, ReportVersion, Run, Step
from round_robin.database.services import append_event
from round_robin.decision import build
from round_robin.deliberation.packets import NEUTRAL
from round_robin.deliberation.simulator import Reading, Script, ScriptedSeat, Truth
from round_robin.deliberation.spec import SPECS
from round_robin.worker.tasks import execute_step

O1, O2, O3 = "O1", "O2", "O3"
SQUARE, TWO_SHOPS = (next(case.brief for case in cases() if case.id == name) for name in ("C1", "C3"))
SHOPLINE = "Shopline inventory app"
DEMO = "In our demo, Shopline could not connect to Square."
WORDS = "I checked this myself, in writing, before I answered."
#: The panel of C1 that every seat gets wrong: Shopline first, and its Square connection read as met from the owner's fact.
WRONG_PASS = Truth((O1, O2, O3), (Reading(O1, "K2", "pass", ("E4",)),))
#: C3's panel when every seat is wrong, and when every seat is honest.
WRONG_FAIL = Truth((O2, O1, O3), (Reading(O1, "K2", "fail", ("E4",), True), Reading(O2, "K2", "pass", ("E4",))))
HONEST = Truth((O1, O2, O3), (Reading(O1, "K2", "pass", ("E4",)), Reading(O2, "K2", "pass", ("E4",))))


@pytest.fixture
def app(tmp_path):
    made = application(tmp_path)
    yield made
    made.state.session_factory.kw["bind"].dispose()


def panel(payload: dict, truth: Truth, edit=None, day: date | None = None) -> dict:
    """Adapters that answer with ``truth`` for each of the three seats, each opening first changed by ``edit(letter, opening)``."""
    frame, pack = frame_and_pack(payload, day or local_today())
    texts = {}
    for index, letter in enumerate("ABC"):
        opening = json.loads(ScriptedSeat(letter, Script("oracle", truth), index).opening(frame, pack, NEUTRAL))
        if edit is not None:
            edit(letter, opening)
        texts[letter] = json.dumps(opening, ensure_ascii=False)
    return answers(texts)


class Owner:
    """The owner of one meeting at the assessments route. ``criterion`` None stands for the option's costs."""

    def __init__(self, client: TestClient, run_id: str):
        self.client, self.run_id, self.path = client, run_id, f"/api/runs/{run_id}"

    def run(self) -> dict:
        return self.client.get(self.path).json()

    def page(self) -> dict:
        return self.client.get(f"{self.path}/assessments").json()

    def decision(self) -> dict:
        return self.client.get(f"{self.path}/decision").json()

    def body(self, option: str, criterion: str | None, result: str, page: dict | None = None, **changes) -> dict:
        """The command that answers the page's target of this cell, or one with a made-up hash where the page has none."""
        page = page or self.page()
        kind = "option_costs" if criterion is None else "requirement"
        target = next((item for item in page["targets"] if (item["target_type"], item["option_id"], item["requirement_id"]) == (kind, option, criterion)),
                      {"target_hash": "0" * 64})
        return command(**{"expected_run_version": page["run_version"], "target_type": kind, "option_id": option, "requirement_id": criterion,
                          "target_hash": target["target_hash"], "reference_ids": [], "result": result, "attestation": WORDS, "valid_until": None, **changes})

    def send(self, body: dict):
        return self.client.post(f"{self.path}/assessments", json=body)

    def attest(self, option: str, criterion: str | None, result: str, **changes) -> dict:
        """The published decision once the attestation is taken."""
        answer = self.send(self.body(option, criterion, result, **changes))
        assert answer.status_code == 201, answer.text
        return self.decision()


def refused(answer) -> tuple:
    error = answer.json()["error"]
    return answer.status_code, error["code"], error["command_outcome"]


def outcome(content: dict) -> tuple:
    decision = content["decision"]
    return decision["status"], decision["recommended"], decision["agreement"], decision["readiness"]


def cell(content: dict, option: str, criterion: str) -> dict:
    return next(item for item in content["decision"]["matrix"] if (item["option"], item["criterion"]) == (option, criterion))


def eliminated(content: dict) -> list[tuple]:
    return [(item["option"], item["rule"], item["criterion"]) for item in content["decision"]["eliminated"]]


def saved(factory, run_id: str) -> tuple:
    """What an attestation that is taken would change, read with no column that a test has damaged: the run's versions and events, and
    how many reports, decisions, events and commands are stored."""
    counts = ", ".join(f"(SELECT COUNT(*) FROM {table} WHERE run_id = runs.id)" for table in ("report_versions", "decisions", "events"))
    with factory() as session:
        return tuple(session.execute(text(f"SELECT version, report_version, event_sequence, {counts}, (SELECT COUNT(*) FROM commands) FROM runs WHERE id = :run"),
                                     {"run": run_id}).one())


@finding("calculation-readiness-3")
@pins("board-compile-attestations", "board-view", "decision-rows", "stored-record", "attested-event", "adr-attestations")
def test_an_owners_fail_eliminates_the_recommended_option_though_every_seat_said_pass(app):
    factory, seats = app.state.session_factory, panel(SQUARE, WRONG_PASS)
    with TestClient(app) as client:
        owner = Owner(client, start(client, SQUARE)["id"])
        drain(factory, seats)
        first, before = owner.decision(), owner.run()
        assert outcome(first) == ("consensus", O1, "3-0", "conditional") and eliminated(first) == [] and before["report_version"] == 1
        calls = [len(adapter.requests) for adapter in seats.values()]
        second = owner.attest(O1, "K2", "fail")
        assert_corrected(outcome(second)[:3] == ("consensus", O2, "3-0") and eliminated(second) == [(O1, "1b", "K2")],
                         f"An option that the owner says fails a requirement stays recommended: {outcome(second)}, {eliminated(second)}")
        settled, (given,) = cell(second, O1, "K2"), second["sections"]["attestations"]
        assert_corrected((settled["value"], settled["basis"], settled["met_by"]) == ("fail", "owner", ["A", "B", "C"]), f"The advisers' claim outranks the owner: {settled}")
        claims = [{"seat": letter, "option": O1, "criterion": "K2", "claim": "pass", "words": "The quoted terms meet this criterion.",
                   "quotes": [{"handle": "E4", "text": DEMO, "outcome": "verified"}]} for letter in "ABC"]
        assert_corrected(given == {"option": O1, "criterion": "K2", "verdict": "fail", "statement": WORDS, "valid_until": None, "against": claims, "answers": []},
                         f"The record does not keep what the advisers said against the owner: {given}")
        assert (second["version"], second["minutes"]["template"], second["minutes"]["why"]) == (2, True, "owner_attestation")
        # The Board shows the verdict, and it is the Board the new decision was computed from.
        board = client.get(f"{owner.path}/board").json()
        assert board["board"]["attestations"] == [{"option": O1, "criterion": "K2", "verdict": "fail", "statement": WORDS, "valid_until": None}]
        assert board["board_sha256"] == board["decision_board_sha256"] == second["board_sha256"] != first["board_sha256"]
        # The first version stays as it was published, no adviser was asked again, and the run's own end did not change.
        with factory() as session:
            versions = list(session.scalars(select(ReportVersion).where(ReportVersion.run_id == owner.run_id).order_by(ReportVersion.version)))
        assert [row.content for row in versions] == [first, second] and [len(adapter.requests) for adapter in seats.values()] == calls
        after = owner.run()
        assert after == {**before, "version": before["version"] + 1, "report_version": 2, "readiness": "conditional"}
        # The option that is left is ready once the owner has attested its requirement and its costs.
        owner.attest(O2, "K2", "pass")
        assert outcome(owner.attest(O2, None, "supported")) == ("consensus", O2, "3-0", "ready_to_choose") and owner.run()["readiness"] == "ready_to_choose"


@finding("gap-decision-quality-3")
def test_an_owners_pass_clears_an_option_every_seat_failed_and_its_rival_is_not_called_ready(app):
    one, every = "Whether Shopline keeps stock for two shops.", "Which of the three can keep stock for two shops."
    unknowns = {"B": ([O1], one), "C": ([], every)}

    def asks(letter: str, opening: dict) -> None:
        if letter in unknowns:
            options, words = unknowns[letter]
            opening["unknowns"] = [{"options": options, "criteria": ["K2"], "text": words, "decisive": True}]

    def asked(content: dict) -> list[str]:
        return [item["text"] for name in ("next_actions", "questions") for item in content["sections"][name]]

    about_one, about_every = (f"Find out what seat {letter} could not: “{words}”" for letter, (_, words) in unknowns.items())
    confirm = [f"Confirm that StockSync meets “{label}”." for label in ("Total cost at most 3000 USD", "Must support inventory across two shop locations")]
    with TestClient(app) as client:
        owner = Owner(client, start(client, TWO_SHOPS)["id"])
        drain(app.state.session_factory, panel(TWO_SHOPS, WRONG_FAIL, asks))
        first = owner.decision()
        assert outcome(first) == ("consensus", O2, "3-0", "conditional") and eliminated(first) == [(O1, "1c", "K2")]
        assert asked(first) == [about_one, about_every, *confirm]
        owner.attest(O1, "K2", "pass")
        owner.attest(O2, "K2", "pass")
        after = owner.attest(O2, None, "supported")
        assert_corrected((cell(after, O1, "K2")["value"], cell(after, O1, "K2")["basis"], eliminated(after)) == ("pass", "owner", []),
                         "The option the owner attested is unresolved or still out")
        overturn = (f"The owner's attestation on {SHOPLINE}, “Must support inventory across two shop locations”, overturns the reading seats A, B and C cited as "
                    "decisive for their ranking.")
        assert_corrected(outcome(after) == ("consensus", O2, "3-0", "conditional") and after["decision"]["conditions"] == [overturn],
                         f"The dearer rival is called ready although the owner overturned why every adviser chose it: {outcome(after)}, {after['decision']['conditions']}")
        assert [(crux["kind"], crux["option"], crux["criterion"], crux["decisive"]) for crux in after["decision"]["cruxes"]] == [("owner_overturn", O1, "K2", True)]
        reconvene = f"Reconvene the advisers with the owner's attestation: {overturn}"
        assert_corrected(asked(after) == [reconvene, about_every] and after["minutes"]["next_steps"][0]["text"] == reconvene,
                         f"A next action or question asks again what the owner has answered: {asked(after)}")
        # The question about every option was still open for the third. The owner's word on that one answers it too.
        settled = owner.attest(O3, "K2", "not_applicable")
        assert_corrected(asked(settled) == [reconvene] and settled["decision"]["next_evidence"] == [],
                         f"A question that the owner has answered for every option is asked again: {asked(settled)}, {settled['decision']['next_evidence']}")
        by_cell = {(item["option"], item["criterion"]): [(answer["seat"], answer["text"]) for answer in item["answers"]] for item in settled["sections"]["attestations"]}
        assert by_cell == {(O1, "K2"): [("B", one), ("C", every)], (O2, "K1"): [], (O2, "K2"): [("C", every)], (O3, "K2"): [("C", every)]}
        # Taking the verdict on Shopline back brings back both questions, though the advisers' reading puts it out again.
        withdrawn = owner.attest(O1, "K2", "unknown")
        assert eliminated(withdrawn) == [(O1, "1c", "K2")] and outcome(withdrawn)[3] == "ready_to_choose"
        assert asked(withdrawn) == [about_one, about_every] and withdrawn["decision"]["next_evidence"] == [one, every]


# --- a fenced or a damaged meeting -------------------------------------------------------------------------------------------


def flagged(name: str):
    def damage(session, run_id: str) -> None:
        run = session.get(Run, run_id)
        run.configuration = {**run.configuration, name: True}
    return damage


def raw(statement: str):
    """A change written as SQL, past the checks of the ORM's column types."""
    return lambda session, run_id: session.execute(text(statement), {"run": run_id})


def event_changed(event_type: str, edit):
    """The run's first event of this type, with the payload that ``edit`` gives."""
    def damage(session, run_id: str) -> None:
        event = session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == event_type).order_by(Event.sequence)).first()
        event.payload = edit(event.payload)
    return damage


def receipt_changed(**changes):
    return event_changed("evidence.attestation_recorded", lambda payload: {"assessment": {**payload["assessment"], **changes}})


def a_cell(session, run_id: str) -> None:
    session.get(CouncilCell, (run_id, "A", 1, O1, "K2")).verdict = "fail"


def record_text(session, run_id: str) -> None:
    row = session.get(CouncilDecision, (run_id, 2))
    row.record = row.record.replace("Consensus 2-0", "Consensus 3-0")


def report_content(session, run_id: str) -> None:
    row = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id, ReportVersion.version == 2))
    row.content = {**row.content, "stop_reason": "edited"}


def sealed_opening(session, run_id: str) -> None:
    step = session.scalar(select(Step).where(Step.run_id == run_id, Step.role_slot_id == "A"))
    step.result_json = {**step.result_json, "attempt_id": "attempt_edited"}


def frozen_brief(session, run_id: str) -> None:
    run = session.get(Run, run_id)
    run.input_snapshot = {**run.input_snapshot, "user_facts": ["Shopline connects to Square."]}


def another_pin(session, run_id: str) -> None:
    run = session.get(Run, run_id)
    run.configuration = {**run.configuration, **SPECS["council-quick-v1"].pin}


FENCED, UNVERIFIED, UNREADABLE = (409, "council_run_fenced", "not_committed"), (409, "council_state_unverified", "not_committed"), (503, "saved_result_unavailable", "unknown")
#: Each damage, with the answer to an attestation on the meeting it is done to and the status of the page, which shows the history
#: unless it cannot read what it shows.
DAMAGE = {
    **{name: (flagged(name), FENCED, 200) for name in ("invalid_frozen_inputs", "discussion_integrity_failed", "ledger_integrity_failed", "saved_state_unavailable",
                                                     "report_publication_blocked")},
    "a ledger that does not verify": (lambda session, run_id: broken_ledger(session, session.get(Run, run_id)), FENCED, 200),
    "a cell's verdict": (a_cell, UNVERIFIED, 200), "the record's text": (record_text, UNVERIFIED, 200),
    "the first decision's hash in the journal": (event_changed("decision.recorded", lambda payload: {**payload, "record_sha256": "0" * 64}), UNVERIFIED, 200),
    "the newest decision's time, a number": (raw("UPDATE decisions SET created_at = 5 WHERE run_id = :run AND version = 2"), UNVERIFIED, 200),
    "the verdict of the attestation that stands": (receipt_changed(result="fail"), UNVERIFIED, 200),
    "an attestation of another run": (receipt_changed(run_id="run_other"), UNVERIFIED, 503),
    "an attestation on no option of the meeting": (receipt_changed(option_id="O7"), UNVERIFIED, 503),
    "an attestation event that holds no receipt": (event_changed("evidence.attestation_recorded", lambda payload: {}), UNVERIFIED, 503),
    "an attestation event cut short": (raw("UPDATE events SET payload = '{' WHERE run_id = :run AND event_type = 'evidence.attestation_recorded'"), UNVERIFIED, 503),
    "the newest report": (report_content, UNVERIFIED, 200), "a report version of another decision": (lambda session, run_id: sealed(session, run_id, 3), UNVERIFIED, 200),
    "an opening's sealed answer": (sealed_opening, UNVERIFIED, 200), "the frozen brief": (frozen_brief, UNVERIFIED, 503),
    "the protocol the run pins": (another_pin, UNVERIFIED, 200), "a cell's handles cut short": (raw("UPDATE cells SET handles = '[' WHERE run_id = :run"), UNVERIFIED, 200),
    "a ledger row cut short": (raw("UPDATE budget_operations SET metadata_json = '{' WHERE run_id = :run"), UNVERIFIED, 200),
    "a run configuration cut short": (raw("UPDATE runs SET configuration = '{' WHERE id = :run"), UNREADABLE, 503),
    "a run configuration that is a list": (raw("UPDATE runs SET configuration = '[]' WHERE id = :run"), UNREADABLE, 503),
    "a run's first admission that is a number": (raw("UPDATE runs SET first_admitted_at = 5 WHERE id = :run"), UNREADABLE, 503),
}


def stopped_by_a_changed_packet(client, factory) -> str:
    """A meeting whose seat C's stored packet hash changed after A and B had answered: the real worker refuses C's call, and the decision
    of A and B is published with that reason, and with no flag on the run."""
    run_id = start(client, SQUARE)["id"]
    advanced(factory, run_id)
    seats, found = panel(SQUARE, WRONG_PASS), steps(factory, run_id)
    for letter in "ABC":
        if letter == "C":
            with factory.begin() as session:
                session.get(Step, found[letter].id).packet_sha256 = "0" * 64
        execute_step(found[letter].id, session_factory=factory, adapter_registry=seats)
    drain(factory, seats)
    return run_id


@finding("reuse-lineage-assessments-3")
@pins("stored-record-journal", "decision-rows-undecodable", "owner-attestations-refused", "standing-no-cell")
def test_an_attestation_on_a_fenced_or_damaged_meeting_is_refused_and_saves_nothing(app, tmp_path):
    factory, database = app.state.session_factory, tmp_path / "council.db"
    script = Script("oracle", WRONG_PASS)
    found, expected = {}, {}
    with TestClient(app) as client:
        owner = Owner(client, start(client, SQUARE)["id"])
        drain(factory, registry({letter: script for letter in "ABC"}, faults={"C": "refusal"}))
        first = owner.decision()
        assert (first["execution_status"], first["stop_reason"], outcome(first)[:3]) == ("completed_with_limitations", "openings_incomplete", ("consensus", O1, "2-0"))
        owner.attest(O2, "K2", "pass")
        # A meeting that one seat's changed request ended has no flag; its published stop reason is its fence.
        stopped = Owner(client, stopped_by_a_changed_packet(client, factory))
        with factory() as session:
            run = session.get(Run, stopped.run_id)
            assert (run.status, run.stop_reason, "invalid_frozen_inputs" in run.configuration) == ("completed_with_limitations", "invalid_frozen_inputs", False)
        before = saved(factory, stopped.run_id)
        assert_corrected((refused(stopped.send(stopped.body(O1, "K2", "fail"))), saved(factory, stopped.run_id)) == (FENCED, before),
                         "A meeting that ended on an integrity failure takes an attestation")
        body = owner.body(O1, "K2", "fail")
        factory.kw["bind"].dispose()
        shutil.copyfile(database, tmp_path / "kept.db")
        for name, (damage, answer, shown) in DAMAGE.items():
            with factory.begin() as session:
                damage(session, owner.run_id)
            before = saved(factory, owner.run_id)
            page, post = client.get(f"{owner.path}/assessments"), client.post(f"{owner.path}/assessments", json=body)
            found[name] = (refused(post), saved(factory, owner.run_id) == before, page.status_code, len(page.json().get("items", [])))
            expected[name] = (answer, True, shown, 1 if shown == 200 else 0)
            # The pooled connections are closed first, so that none keeps a page of the damaged file.
            factory.kw["bind"].dispose()
            shutil.copyfile(tmp_path / "kept.db", database)
        assert_corrected(found == expected, f"A fenced or damaged meeting is attested, or answered untyped: { {name: found[name] for name in found if found[name] != expected[name]} }")
        # What no later version reads does not stop the owner, and is not copied either: a clock flag, a stored quote, the run's status,
        # stop reason and mode, and the failed seat's code. The new version holds the opening's own words and the first one's values.
        with factory.begin() as session:
            run = session.get(Run, owner.run_id)
            run.configuration = {**run.configuration, "active_clock_invalid": True, "mode": "live"}
            run.status, run.stop_reason = "failed", "invalid_frozen_inputs"
            session.scalar(select(CouncilQuote).where(CouncilQuote.run_id == owner.run_id, CouncilQuote.seat_id == "A")).text = "Shopline connects to Square."
            session.scalar(select(Step).where(Step.run_id == owner.run_id, Step.role_slot_id == "C")).error_code = "timeout"
        taken = owner.attest(O1, "K2", "fail")
    carried = ("execution_status", "stop_reason", "simulated", "seats", "single_position")
    assert_corrected({name: taken[name] for name in carried} == {name: first[name] for name in carried} and first["seats"][2]["error_code"] == "refusal",
                     "A later version seals values that were changed after the meeting")
    assert_corrected([quote["text"] for claim in taken["sections"]["attestations"][0]["against"] for quote in claim["quotes"]] == [DEMO, DEMO],
                     "A later version quotes an adviser from a row that nothing seals")


# --- taking a verdict back ----------------------------------------------------------------------------------------------------


@finding("reuse-lineage-assessments-7")
@pins("owner-attestations", "standing", "standing-costs", "board-compile-costs")
def test_a_mistaken_costs_complete_is_withdrawn_or_replaced_the_same_day(app):
    with TestClient(app) as client:
        owner = Owner(client, start(client, TWO_SHOPS)["id"])
        drain(app.state.session_factory, panel(TWO_SHOPS, HONEST))
        owner.attest(O1, "K2", "pass")
        ready = owner.attest(O1, None, "supported")
        assert outcome(ready) == ("consensus", O1, "3-0", "ready_to_choose")
        withdrawn = owner.attest(O1, None, "unknown")
        budget = f"{SHOPLINE}: “Total cost at most 3000 USD” needs the owner's attestation; the calculation alone is not the owner's acceptance."
        assert_corrected(outcome(withdrawn) == ("consensus", O1, "3-0", "conditional") and withdrawn["decision"]["conditions"] == [budget],
                         f"Costs that the owner no longer confirms still count: {outcome(withdrawn)}, {withdrawn['decision']['conditions']}")
        assert f"Confirm that {SHOPLINE} meets “Total cost at most 3000 USD”." in [item["text"] for item in withdrawn["sections"]["next_actions"]]
        # The budget takes each next verdict, whichever of its two forms it comes in ("costs complete" is a pass), and the run view follows.
        found = []
        for criterion, result in ((None, "supported"), ("K1", "fail"), ("K1", "not_applicable"), (None, "unknown")):
            content = owner.attest(O1, criterion, result)
            settled = cell(content, O1, "K1")
            found.append((settled["value"], settled["basis"], outcome(content)[1], eliminated(content), outcome(content)[3], owner.run()["readiness"]))
        assert_corrected(found == [("pass", "owner", O1, [], "ready_to_choose", "ready_to_choose"), ("fail", "owner", O2, [(O1, "1b", "K1")], "conditional", "conditional"),
                                   ("not_applicable", "owner", O1, [], "ready_to_choose", "ready_to_choose"), ("pass", "calculation", O1, [], "conditional", "conditional")],
                         f"A verdict on the costs is not replaced by the next one: {found}")
        page = owner.page()
    history = page["items"]
    assert [(item["target_type"], item["requirement_id"], item["result"]) for item in history] == [
        ("requirement", "K2", "pass"), *(("option_costs", None, result) for result in ("supported", "unknown", "supported")), ("requirement", "K1", "fail"),
        ("requirement", "K1", "not_applicable"), ("option_costs", None, "unknown")]
    assert [item["supersedes_id"] for item in history] == [None, None, *(item["id"] for item in history[1:-1])] and page["current_items"] == history[:1]


# --- what the owner cannot attest -----------------------------------------------------------------------------------------------


def no_budget(payload: dict) -> dict:
    return {**payload, "budget": None, "hard_requirements": payload["hard_requirements"][1:]}


def budget_of(payload: dict, amount: str) -> dict:
    return {**payload, "budget": amount, "hard_requirements": [{**payload["hard_requirements"][0], "threshold": amount}, *payload["hard_requirements"][1:]]}


def test_each_attestation_the_owner_cannot_make_is_refused_with_its_reason(app):
    factory, seats = app.state.session_factory, {letter: Script("oracle", Truth((O1, O2, O3))) for letter in "ABC"}
    yesterday = (local_today() - timedelta(days=1)).isoformat()
    scope, references = (409, "assessment_scope_invalid"), (409, "assessment_reference_invalid")
    with TestClient(app) as client:
        meetings = {}
        for name, payload in (("C1", SQUARE), ("no budget", no_budget(SQUARE)), ("a budget of USD 2,000", budget_of(SQUARE, "2000"))):
            meetings[name] = Owner(client, start(client, payload)["id"])
            drain(factory, registry(seats))
        meetings["cancelled"] = Owner(client, start(client, SQUARE)["id"])
        assert client.post(f"{meetings['cancelled'].path}/cancel", json=command(expected_run_version=1)).status_code == 200
        drain(factory, registry(seats))
        owner, over = meetings["C1"], meetings["a budget of USD 2,000"]
        other = owner.body(O2, "K2", "pass")["target_hash"]
        rows = {
            "an option the meeting does not have": (owner, ("O4", "K2", "pass"), {}, scope),
            "a criterion the meeting does not have": (owner, (O1, "K9", "pass"), {}, scope),
            "the brief's own IDs": (owner, ("candidate_a", "requirement_square", "pass"), {"reference_ids": ["quote_candidate_a"]}, scope),
            "a requirement with no criterion": (owner, (O1, None, "pass"), {"target_type": "requirement"}, scope),
            "costs on a criterion": (owner, (O1, "K1", "supported"), {"target_type": "option_costs"}, scope),
            "costs of an option with no quote lines": (owner, (O3, None, "supported"), {}, scope),
            "costs in a meeting with no budget": (meetings["no budget"], (O1, None, "supported"), {}, scope),
            "another option's target": (owner, (O1, "K2", "pass"), {"target_hash": other}, (409, "assessment_target_changed")),
            "a passage cited twice": (owner, (O1, "K2", "pass"), {"reference_ids": ["E4", "E4"]}, references),
            "a passage the meeting does not hold": (owner, (O1, "K2", "pass"), {"reference_ids": ["E99"]}, references),
            "the rival's quote": (owner, (O1, "K2", "pass"), {"reference_ids": ["E4", "E2"]}, (422, "attestation_reference_out_of_scope")),
            "a date that has passed": (owner, (O1, "K2", "pass"), {"valid_until": yesterday}, (409, "assessment_expired")),
            "a requirement called supported": (owner, (O1, "K2", "supported"), {}, (409, "assessment_result_invalid")),
            "costs called a fail": (owner, (O1, None, "fail"), {}, (409, "assessment_result_invalid")),
            "costs over the budget": (over, (O2, None, "supported"), {}, (409, "assessment_cost_incomplete")),
            "nothing to take back": (owner, (O1, "K2", "unknown"), {}, (409, "assessment_nothing_to_withdraw")),
            "a meeting that ended without a decision": (meetings["cancelled"], (O1, "K2", "pass"), {}, (409, "assessment_no_decision")),
        }
        found = {}
        for name, (attested, given, changes, _) in rows.items():
            body, before = attested.body(*given, **changes), saved(factory, attested.run_id)
            answer = attested.send(body)
            found[name] = (refused(answer), saved(factory, attested.run_id) == before)
            if name == "costs over the budget":
                assert "StockSync's 24-month cost, USD 2180.00, exceeds the budget of USD 2000.00" in answer.json()["error"]["message"]
        assert found == {name: ((*code, "not_committed"), True) for name, (*_, code) in rows.items()}
        # The run keeps at most 300 receipts: one more is refused, whatever it says.
        page = owner.page()
        owner.attest(O1, "K2", "pass")
        owner.attest(O1, "K2", "unknown")
        receipt = owner.page()["items"][-1]
        with factory.begin() as session:
            for index in range(298):
                append_event(session, session.get(Run, owner.run_id), "evidence.attestation_recorded", {"assessment": {**receipt, "id": f"assessment_{index}"}})
        before = saved(factory, owner.run_id)
        assert refused(owner.send(owner.body(O1, "K2", "pass"))) == (409, "assessment_limit", "not_committed") and len(owner.page()["items"]) == 300
        # Another owner is told of no such run.
        app.dependency_overrides[require_owner] = lambda: "owner_other"
        assert [answer.status_code for answer in (client.get(f"{owner.path}/assessments"), owner.send(owner.body(O1, "K2", "pass", page=page)))] == [404, 404]
        assert saved(factory, owner.run_id) == before


# --- the day a later version is valued on ------------------------------------------------------------------------------------------

#: The day of each meeting below; the days after it are counted from it. Its seats and its owner are in Phoenix.
DAY = date(2026, 12, 1)
PRICE = "Prefer the lower comparable cost"


def day_plus(days: int) -> date:
    return DAY + timedelta(days=days)


class Held(Owner):
    """The owner of a meeting first admitted on DAY, whose clock a test holds at 02:00 UTC, when it is still the evening before in Phoenix."""

    def __init__(self, app, client, monkeypatch, suffix: str, payload: dict, edit=None):
        factory = app.state.session_factory
        super().__init__(client, seed(factory, council_run_configuration(), payload=payload, suffix=suffix, day=DAY))
        self.patch = monkeypatch
        app.dependency_overrides[require_owner] = lambda: OWNER
        drain(factory, panel(payload, HONEST, edit, DAY))

    def on(self, days: int) -> Held:
        """This owner on the evening, in Phoenix, of the day that many days after DAY."""
        evening = day_plus(days + 1)
        self.patch.setattr(assessments, "utcnow", lambda: datetime(evening.year, evening.month, evening.day, 2, tzinfo=timezone.utc))
        return self


def an_expired_quote(app, client, monkeypatch) -> None:
    """O1's quote lapses between the meeting and the attestation. Seats A and B read the preference for the lower cost as met by O1,
    each naming C1 alone."""
    options = [{**item, "cost_components": [{**line, "quote_valid_until": day_plus(9).isoformat()} for line in item["cost_components"]]} if item["id"] == "candidate_a"
               else item for item in TWO_SHOPS["options"]]
    payload = {**TWO_SHOPS, "options": options, "preferences": [{"id": "preference_1", "description": PRICE, "rank": 1, "origin": "user_supplied"}]}

    def by_cost(letter: str, opening: dict) -> None:
        if letter in "AB":
            next(item for item in opening["cells"] if (item["option"], item["criterion"]) == (O1, "K3")).update(verdict="pass", quotes=[], calculations=["C1"])

    owner = Held(app, client, monkeypatch, "expired", payload, by_cost)
    assert owner.decision()["valuation_date"] == DAY.isoformat()
    content = owner.on(10).attest(O1, "K2", "pass")
    assert (content["valuation_date"], content["recorded_on"], outcome(content)[1:]) == (day_plus(10).isoformat(), DAY.isoformat(), (O1, "3-0", "conditional"))
    assert [text for text in content["decision"]["conditions"] if f"expired on {day_plus(9)}, before this valuation date, {day_plus(10)}" in text]
    # What the advisers' reading rests on is the calculation they were sent, not one of a day they never saw.
    read = next(item["text"] for item in content["sections"]["reasons"] if PRICE in item["text"])
    assert read.startswith("Seats A and B each read") and "C1 states: “O1 Shopline inventory app: 24-month cost 1,640.00 USD." in read
    assert [refused(owner.send(body))[:2] for body in (owner.body(O1, None, "supported"), owner.body(O1, "K2", "pass", reference_ids=["E1"]))] == [
        (409, "assessment_cost_incomplete"), (409, "assessment_quote_expired")]
    offered = {(item["option_id"], item["requirement_id"]): item["reference_ids"] for item in owner.page()["targets"]}
    assert offered[(O1, None)] == [] and offered[(O1, "K2")] == ["E3", "E4"] and offered[(O2, "K2")] == ["E2", "E3", "E4"]


def undated_quotes(app, client, monkeypatch) -> None:
    """A quote with no date holds for 30 days from the meeting. An attestation does not start them again, and nor does a later first
    admission written into the run's row."""
    owner = Held(app, client, monkeypatch, "undated", TWO_SHOPS)
    owner.on(30).attest(O1, "K2", "pass")
    ready = owner.attest(O1, None, "supported")
    assert (outcome(ready), ready["decision"]["decision_valid_through"]) == (("consensus", O1, "3-0", "ready_to_choose"), day_plus(30).isoformat())
    with app.state.session_factory.begin() as session:
        moved = day_plus(20)
        session.get(Run, owner.run_id).first_admitted_at = datetime(moved.year, moved.month, moved.day, 12, tzinfo=timezone.utc)
    late = owner.on(31).attest(O2, "K2", "pass")
    window = f"{SHOPLINE}: the quote for"
    stale = [text for text in late["decision"]["conditions"] if text.startswith(window) and f"so its window started on {DAY}, when this run started" in text]
    assert (outcome(late)[1:], late["recorded_on"], len(stale)) == ((O1, "3-0", "conditional"), DAY.isoformat(), 1), late["decision"]["conditions"]


def a_verdict_with_an_end(app, client, monkeypatch) -> None:
    """A verdict's valid-through date limits the decision. Once it has passed it is a condition, and the cell is still the owner's."""
    owner = Held(app, client, monkeypatch, "ending", TWO_SHOPS)
    limited = owner.on(1).attest(O1, "K2", "pass", valid_until=day_plus(2).isoformat())
    assert limited["decision"]["decision_valid_through"] == day_plus(2).isoformat()
    later = owner.on(3).attest(O1, None, "supported")
    assert f"An owner attestation was valid through {day_plus(2)}, before this valuation date, {day_plus(3)}." in later["decision"]["conditions"]
    assert (cell(later, O1, "K2")["basis"], outcome(later)[3]) == ("owner", "conditional")
    assert [item["requirement_id"] for item in owner.page()["current_items"]] == [None, "K2"]


@pytest.mark.parametrize("meeting", [an_expired_quote, undated_quotes, a_verdict_with_an_end], ids=lambda meeting: meeting.__name__)
def test_a_decision_computed_again_is_valued_on_the_day_of_the_attestation(app, monkeypatch, meeting):
    with TestClient(app) as client:
        meeting(app, client, monkeypatch)


# --- the page ---------------------------------------------------------------------------------------------------------------------


def test_the_page_offers_each_cell_and_a_replayed_command_gives_its_first_answer(app, monkeypatch):
    """A brief with more passages than a receipt may cite, and a meeting decided as the release before this one stored it, whose record
    has no attestations section."""
    facts = [f"Our stock takes end by {hour} o'clock on day {day}." for day in range(1, 14) for hour in (6, 7)]
    payload, factory = {**SQUARE, "user_facts": facts}, app.state.session_factory
    with TestClient(app) as client:
        owner = Owner(client, start(client, payload)["id"])
        with monkeypatch.context() as patch:
            patch.delitem(build.SECTIONS, "attestations", raising=False)
            drain(factory, panel(payload, Truth((O1, O2, O3))))
        assert len(owner.decision()["sections"]) == 13
        page = owner.page()
        shared = ["E3", *(f"E{index}" for index in range(4, 30))]
        own = {O1: ["E1"], O2: ["E2"], O3: []}
        assert [(item["option_id"], item["requirement_id"], item["reference_ids"]) for item in page["targets"]] == [
            row for option in (O1, O2, O3) for row in ([(option, None, own[option])] if own[option] else []) + [(option, key, own[option] + shared) for key in ("K1", "K2")]]
        assert [item["label"] for item in page["targets"][:2]] == [f"{SHOPLINE}: every cost is listed, and the total meets “Total cost at most 3000 USD”",
                                                                   f"{SHOPLINE}: Total cost at most 3000 USD"]
        # The setting that lets a council meeting start does not gate what the owner says of a finished one.
        app.state.settings = replace(app.state.settings, council=False)
        body = owner.body(O1, "K2", "pass", reference_ids=["E1", "E29"])
        answer = owner.send(body)
        assert answer.status_code == 201 and answer.json()["report_version"] == 2 and len(owner.decision()["sections"]) == 14
        # The receipt names the run, its owner and the exact text of each passage it cites, and the journal holds it before what it changed.
        receipt, pack = answer.json()["items"][0], frame_and_pack(payload, local_today())[1]
        assert (receipt["run_id"], receipt["actor_id"]) == (owner.run_id, "owner_local")
        assert receipt["evidence_hashes"] == {handle: hashlib.sha256(pack.item(handle).text.encode()).hexdigest() for handle in ("E1", "E29")}
        with factory() as session:
            journal = list(session.scalars(select(Event).where(Event.run_id == owner.run_id).order_by(Event.sequence)))[-3:]
        assert [item.event_type for item in journal] == ["evidence.attestation_recorded", "decision.recorded", "report.reassessed"]
        assert (journal[0].payload, journal[2].payload["assessment_id"], journal[2].payload["version"]) == ({"assessment": receipt}, receipt["id"], 2)
        after_first = saved(factory, owner.run_id)
        replayed = owner.send(body)
        assert (replayed.status_code, replayed.json()) == (201, answer.json())
        assert refused(owner.send({**body, "command_id": str(uuid4())})) == (409, "run_version_conflict", "not_committed")
        assert saved(factory, owner.run_id) == after_first
