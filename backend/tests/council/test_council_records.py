"""The records a council meeting writes, each compared whole with the value its scenario gives (rd-7-quick-executor): the
rows and events of framing, the frame rows, the stored cells and positions against each opening, each item of openings
whose collections hold several items, the decision record's bytes, the published report content for each status, the
Board view, the kept opening's record and the simulated advisers' openings; the order in which the stored rows are
read; which run's decision the Board view and the report of each run read; the day a meeting's pack, packets and
decision are valued on; and the stored rows that do not decode at each read of the council tables. Each expected value
is written from the scenario: the sample brief (meeting_support.brief), or one edited from it here, with the scripted
seats of meeting_support.scripts, or answers edited from theirs here, whose rankings and readings fix each status, seat
and cell."""

from __future__ import annotations

from collections import Counter
import copy
import dataclasses
from datetime import date, timezone
from decimal import Decimal
from fractions import Fraction
import hashlib
import json
import re
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event, func, inspect as sa_inspect, select

from backend.tests.council.documented import pins
from backend.tests.council.meeting_support import (Answers, advanced, answers, application, attempts, brief, council_run_configuration, drain,
                                                   frame_and_pack, on_v1, over_budget_brief, registry, scripts, seed, start, steps)  # noqa: F401
from round_robin.database.council_models import (CouncilCell, CouncilDecision, CouncilFrame, CouncilFrameCriterion, CouncilFrameOption, CouncilPosition,
                                                 CouncilQuote, CouncilSeat, ProtocolSpecRow)
from round_robin.database.models import BudgetOperation, Event, Outbox, ReportVersion, Run, Step
from round_robin.deliberation.board import Position, board_sha256
from round_robin.deliberation.decide import decide
from round_robin.deliberation.packets import NEUTRAL, opening_packet
from round_robin.deliberation.quotes import VERIFIED, verify
from round_robin.deliberation.salvage import salvage
from round_robin.deliberation.schemas import Opening, dump
from round_robin.deliberation.simulator import Script, ScriptedSeat, Truth
from round_robin.deliberation.spec import SPECS
from round_robin.domain.frame import Unknown
from round_robin.orchestration import council, council_steps, council_store
from round_robin.orchestration.council_store import CouncilRunState, CouncilStateError
from round_robin.providers.base import PROVIDERS, ProviderResult
from round_robin.providers.scripted_council import CouncilRequest, ScriptedCouncilProvider

#: The meetings of this module run council-quick-v1, whose records they compare whole; the clerk's are in test_clerk_contract.py
#: and the decision record's sentences in test_decision_record.py.
pytestmark = pytest.mark.usefixtures("on_v1")
QUICK = SPECS["council-quick-v1"]
LABELS = {"O1": "Option A · lower upfront", "O2": "Option B · lower recurring", "O3": "Keep handwritten labels"}


@pytest.fixture
def app(tmp_path):
    made = application(tmp_path)
    yield made
    made.state.session_factory.kw["bind"].dispose()


def to_json(value: object) -> object:
    """The record's JSON form of a value, as the decision record states it: a dataclass as a mapping of its fields, a tuple
    or list as a list, a Fraction as "numerator/denominator", a Decimal or a date as its text."""
    if dataclasses.is_dataclass(value):
        return {item.name: to_json(getattr(value, item.name)) for item in dataclasses.fields(value)}
    if isinstance(value, (tuple, list)):
        return [to_json(item) for item in value]
    if isinstance(value, Fraction):
        return f"{value.numerator}/{value.denominator}"
    if isinstance(value, (Decimal, date)):
        return str(value)
    return value


def loaded(factory, run_id: str):
    with factory() as session:
        run = session.get(Run, run_id)
        return run, CouncilRunState.load(session, run)


def run_events(factory, run_id: str) -> list[tuple[str, dict]]:
    with factory() as session:
        return [(item.event_type, item.payload) for item in session.scalars(select(Event).where(Event.run_id == run_id).order_by(Event.sequence))]


# --- framing ------------------------------------------------------------------------------------------------------------


@pins("frame-store", "frame-spawn", "record-frame", "opening-stage")
def test_framing_stores_these_rows_intentions_and_event_and_bumps_the_run_once(app):
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    with factory.begin() as session:
        session.get(Run, run_id).recovery_generation = 2
    advanced(factory, run_id)
    run, state = loaded(factory, run_id)
    packet = opening_packet(state.frame, state.pack, NEUTRAL).packet_sha256
    with factory() as session:
        rows = [(bool(re.fullmatch(r"step_[0-9a-f]{32}", step.id)), step.run_id, step.stage, step.round, step.stage_iteration, step.role_slot_id, step.provider,
                 step.status, step.calls, step.infrastructure_claims, step.generation, step.contract_version, step.packet_sha256)
                for step in session.scalars(select(Step).where(Step.run_id == run_id).order_by(Step.role_slot_id))]
        ids = {step.role_slot_id: step.id for step in session.scalars(select(Step).where(Step.run_id == run_id))}
        intents = sorted((item.kind, item.step_id, item.status, item.payload) for item in session.scalars(select(Outbox).where(Outbox.run_id == run_id, Outbox.kind == "execute")))
        seats = [(seat.seat_id, seat.lens_id, seat.lens_version, seat.vendor, seat.model, seat.assignment_seed, seat.duty)
                 for seat in session.scalars(select(CouncilSeat).where(CouncilSeat.run_id == run_id).order_by(CouncilSeat.seat_id))]
        spec = session.get(ProtocolSpecRow, QUICK.spec_id)
        assert (spec.spec_hash, spec.protocol_version, spec.body) == (QUICK.spec_hash, QUICK.protocol_version, QUICK.document)
    assert rows == [(True, run_id, "opening", 1, 0, letter, vendor, "pending", 0, 0, 2, "rr_opening_v1", packet) for letter, vendor in zip("ABC", PROVIDERS)]
    assert intents == sorted(("execute", ids[letter], "pending", {"run_id": run_id, "dispatch_generation": 0}) for letter in "ABC")
    assert seats == [(letter, "neutral", "neutral-v1", vendor, f"simulated-{vendor}-v1", 0, "seat") for letter, vendor in zip("ABC", PROVIDERS)]
    assert run_events(factory, run_id)[-1] == ("stage.started", {"stage": "opening", "roles": ["A", "B", "C"]})
    # Seeded at version 1, admission and framing each bump it once.
    assert (run.status, run.stage, run.version) == ("running", "opening", 3)


@pins("frame-rows")
def test_the_frame_rows_of_the_sample_brief_and_of_a_frame_with_unknowns_are_these_rows():
    payload = copy.deepcopy(brief())
    # A dated quote line, whose date the rows hold as JSON text.
    payload["options"][0]["cost_components"][0]["quote_valid_until"] = "2099-12-31"
    frame, _ = frame_and_pack(payload)
    rows = council_store.frame_rows("run_x", frame)
    head = rows[0]
    facts = [{"id": item.id, "text": item.text, "origin": item.origin, "party": item.party, "source": item.source} for item in frame.facts]
    assert (type(head), head.run_id, head.kind, head.question, head.timezone, head.currency, head.horizon_months, head.facts, head.unknowns) == \
           (CouncilFrame, "run_x", "choose_one", brief()["question"], "America/Phoenix", "USD", 12, facts, [])
    assert len(facts) == 9 and facts[3] == {"id": "F4", "text": "Fictional scenario: both purchased systems meet the stated workflow need.", "origin": "owner",
                                            "party": "owner", "source": None}

    def lines(option) -> dict:
        return {"cost_lines": [line.model_dump(mode="json") for line in option.cost_lines], "tax_rates": [], "exchange_rates": []}

    options = [(type(row), row.run_id, row.option_id, row.ordinal, row.label, row.role, row.quote_lines) for row in rows[1:4]]
    assert options == [(CouncilFrameOption, "run_x", option.id, index, LABELS[option.id], role, lines(option))
                       for index, (option, role) in enumerate(zip(frame.options, ("candidate", "candidate", "baseline")), 1)]
    first = options[0][6]["cost_lines"][0]
    assert (first["quote_valid_until"], first["id"]) == ("2099-12-31", frame.options[0].cost_lines[0].id)
    criteria = [(type(row), row.run_id, row.criterion_id, row.rank, row.label, row.must_have, row.limit_kind, row.limit_value) for row in rows[4:]]
    assert criteria == [(CouncilFrameCriterion, "run_x", "K1", 1, "Total cost at most 2500 USD", True, "budget", "2500"),
                        (CouncilFrameCriterion, "run_x", "K2", 2, "Complete by 2099-12-15", True, "deadline", "2099-12-15"),
                        (CouncilFrameCriterion, "run_x", "K3", 3, "Replace handwritten labels with a repeatable label system.", True, None, None),
                        (CouncilFrameCriterion, "run_x", "K4", 4, "Prefer the lower comparable cost after hard requirements are met.", False, None, None),
                        (CouncilFrameCriterion, "run_x", "K5", 5, "Prefer a smaller initial commitment when costs are otherwise comparable.", False, None, None)]
    known = dataclasses.replace(frame, unknowns=(Unknown("U1", "Whether staff need training.", True, "O1", "K3"), Unknown("U2", "Lead time.", False)))
    assert council_store.frame_rows("run_x", known)[0].unknowns == [{"id": "U1", "text": "Whether staff need training.", "decisive": True, "option": "O1",
                                                                     "criterion": "K3"},
                                                                    {"id": "U2", "text": "Lead time.", "decisive": False, "option": None, "criterion": None}]
    # A Frame whose stored columns hold other values than the sample brief's: a 24-month horizon, a document's fact with a
    # party and a source and a calculation's fact, a lead-time limit, and an option's tax and exchange-rate lines.
    payload = copy.deepcopy(brief())
    payload["options"][0]["tax_rates"] = [{"id": "tax_a_upfront", "label": "Sales tax", "percent": "5", "applies_to": ["cost_a_upfront"], "rate_date": "2026-01-02",
                                           "source_ref": "passage_offer_a"}]
    payload["options"][1]["exchange_rates"] = [{"id": "rate_eur_usd", "label": "EUR to USD", "from_currency": "EUR", "to_currency": "USD", "rate": "1.1",
                                                "rate_date": "2026-01-03", "source_ref": "passage_offer_b"}]
    sample, _ = frame_and_pack(payload, date(2026, 1, 5))
    from round_robin.domain.frame import Fact, LeadTime
    other = dataclasses.replace(sample, horizon_months=24, facts=(Fact("F1", "The supplier states delivery within two weeks.", "document", "O1", "passage_offer_a"),
                                                                  Fact("F2", "Option A's 12-month cost is 1,600 USD.", "calculation", "neutral"), *sample.facts[2:4]),
                                criteria=tuple(dataclasses.replace(item, limit=LeadTime(30)) if item.id == "K4" else item for item in sample.criteria))
    rows = council_store.frame_rows("run_y", other)
    assert (rows[0].horizon_months, rows[0].facts) == (24, [
        {"id": "F1", "text": "The supplier states delivery within two weeks.", "origin": "document", "party": "O1", "source": "passage_offer_a"},
        {"id": "F2", "text": "Option A's 12-month cost is 1,600 USD.", "origin": "calculation", "party": "neutral", "source": None},
        {"id": "F3", "text": sample.facts[2].text, "origin": "owner", "party": "owner", "source": None},
        {"id": "F4", "text": "Fictional scenario: both purchased systems meet the stated workflow need.", "origin": "owner", "party": "owner", "source": None}])
    assert [(row.criterion_id, row.limit_kind, row.limit_value) for row in rows[4:]] == [("K1", "budget", "2500"), ("K2", "deadline", "2099-12-15"), ("K3", None, None),
                                                                                       ("K4", "lead_time", "30"), ("K5", None, None)]
    # A brief in another currency: the Frame's row holds it, and each option's lines hold theirs.
    euros = copy.deepcopy(brief())
    euros["currency"] = "EUR"
    for option in euros["options"]:
        for line in option["cost_components"]:
            line["currency"] = "EUR"
    euro_rows = council_store.frame_rows("run_z", frame_and_pack(euros, date(2026, 1, 5))[0])
    assert (euro_rows[0].currency, {line["currency"] for row in euro_rows[1:4] for line in row.quote_lines["cost_lines"]}) == ("EUR", {"EUR"})
    # A yes_no Frame (one candidate and the baseline): the Frame's row holds its kind, and the option rows its two options.
    yes_no = council_store.frame_rows("run_w", dataclasses.replace(sample, kind="yes_no", options=(sample.options[0], sample.options[2])))
    assert (yes_no[0].kind, [(row.option_id, row.ordinal, row.role) for row in yes_no[1:3]]) == ("yes_no", [("O1", 1, "candidate"), ("O3", 2, "baseline")])
    assert [(row.quote_lines["tax_rates"], row.quote_lines["exchange_rates"]) for row in rows[1:3]] == [
        ([{"id": "tax_a_upfront", "label": "Sales tax", "percent": "5", "applies_to": ["cost_a_upfront"], "rate_date": "2026-01-02", "source_ref": "passage_offer_a"}], []),
        ([], [{"id": "rate_eur_usd", "label": "EUR to USD", "from_currency": "EUR", "to_currency": "USD", "rate": "1.1", "rate_date": "2026-01-03",
               "source_ref": "passage_offer_b"}])]


@pins("load-refuses-frame")
def test_load_refuses_each_frame_column_changed_by_hand(app):
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    advanced(factory, run_id)
    # Each column of the last option's row and of the last criterion's (K5, which has no limit, so its limit columns are
    # changed on K1's budget row): a change that reorders the rows is not what refuses it.
    last_option, last_criterion, first_criterion = CouncilFrameOption.ordinal.desc(), CouncilFrameCriterion.rank.desc(), CouncilFrameCriterion.rank
    changes = [(CouncilFrame, CouncilFrame.run_id, column, value) for column, value in (
        ("kind", "yes_no"), ("question", "Another question."), ("timezone", "Asia/Tokyo"), ("currency", "EUR"), ("horizon_months", 24), ("facts", []),
        ("unknowns", [{"id": "U9", "text": "x", "decisive": False, "option": None, "criterion": None}]))]
    changes += [(CouncilFrameOption, last_option, column, value) for column, value in (
        ("option_id", "O4"), ("ordinal", 4), ("label", "Another label"), ("role", "candidate"), ("quote_lines", {"cost_lines": [], "tax_rates": [], "exchange_rates": []}))]
    changes += [(CouncilFrameCriterion, last_criterion, column, value) for column, value in (("criterion_id", "K9"), ("rank", 6), ("label", "Another label"),
                                                                                              ("must_have", True))]
    changes += [(CouncilFrameCriterion, first_criterion, column, value) for column, value in (("limit_kind", "lead_time"), ("limit_value", "999"))]
    assert len(changes) == 18
    with factory() as session:
        assert CouncilRunState.load(session, session.get(Run, run_id)).framed
    accepted = []
    for model, order, column, value in changes:
        with factory() as session:
            row = session.scalars(select(model).where(model.run_id == run_id).order_by(order)).first()
            assert getattr(row, column) != value, (model.__name__, column)
            setattr(row, column, value)
            try:
                session.flush()
                CouncilRunState.load(session, session.get(Run, run_id))
                accepted.append(f"{model.__name__}.{column}")
            except CouncilStateError:
                pass
            except Exception as error:  # noqa: BLE001 - a column the database refuses before load reads it
                accepted.append(f"{model.__name__}.{column}: {type(error).__name__}")
            session.rollback()
    assert accepted == []


# --- the stored rows and the Board against each opening -------------------------------------------------------------------


def opening_positions(factory, run_id: str) -> dict:
    with factory() as session:
        return {step.role_slot_id: Opening.model_validate_json(step.result_json["contribution"])
                for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.status == "succeeded"))}


@pins("decide-store", "board-compile-rows")
def test_the_stored_cells_and_positions_and_the_boards_positions_are_each_openings(app):
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    _, state = loaded(factory, run_id)
    texts = {letter: ScriptedSeat(letter, script, index).opening(state.frame, state.pack, NEUTRAL)
             for index, (letter, script) in enumerate(sorted(scripts("BBA").items()))}
    # Seat A also holds its O1 cell on K1 decisive, so the seats' decisive cells differ.
    answer = json.loads(texts["A"])
    answer["cells"] = [{**cell, "decisive": True} if (cell["option"], cell["criterion"]) == ("O1", "K1") else cell for cell in answer["cells"]]
    texts["A"] = json.dumps(answer)
    drain(factory, answers(texts))
    openings = opening_positions(factory, run_id)
    with factory() as session:
        board = council.compile_board(session, CouncilRunState.load(session, session.get(Run, run_id)))
        cells = {(row.seat_id, row.option_id, row.criterion_id): (row.verdict, row.reason, row.decisive, row.round, row.step_id)
                 for row in session.scalars(select(CouncilCell).where(CouncilCell.run_id == run_id))}
        positions = {(row.seat_id, row.alternative): (row.rank, row.p, row.option_id, row.round, row.step_id)
                     for row in session.scalars(select(CouncilPosition).where(CouncilPosition.run_id == run_id))}
    ids = {letter: step.id for letter, step in steps(factory, run_id).items()}
    assert cells == {(letter, cell.option, cell.criterion): (cell.verdict, cell.reason, cell.decisive, 1, ids[letter])
                     for letter, opening in openings.items() for cell in opening.cells}
    # The readings make each seat's K3 cell decisive for the status quo (meeting_support.READINGS), and seat A's O1 on K1 too.
    assert {key for key, value in cells.items() if value[2]} == {(letter, "O3", "K3") for letter in "ABC"} | {("A", "O1", "K1")}
    with factory() as session:
        quotes = {row.id: (row.seat_id, row.option_id, row.criterion_id, row.handle, row.text, row.round, row.step_id)
                  for row in session.scalars(select(CouncilQuote).where(CouncilQuote.run_id == run_id, CouncilQuote.option_id.is_not(None)))}
    assert quotes == {f"{ids[letter]}-c{index}-q{place}": (letter, cell.option, cell.criterion, quote.evidence, quote.text, 1, ids[letter])
                      for letter, opening in openings.items() for index, cell in enumerate(opening.cells) for place, quote in enumerate(cell.quotes)}
    assert quotes
    expected = {letter: Position(opening.ranking, tuple(zip(opening.ranking, opening.p_best)), opening.case,
                                 tuple((cell.option, cell.criterion) for cell in opening.cells if cell.decisive)) for letter, opening in openings.items()}
    assert positions == {(letter, alternative): (rank, dict(expected[letter].p_best)[alternative], None if alternative == "DEFER" else alternative, 1, ids[letter])
                         for letter, opening in openings.items() for rank, alternative in enumerate(opening.ranking, 1)}
    assert {seat.letter: seat.position for seat in board.seats} == expected and all(position.p_best for position in expected.values())


@pins("decide-store", "board-compile-rows")
def test_an_opening_kept_without_its_lean_votes_with_no_lean_on_the_board(app):
    # Seat B's lean sums to 0.8: salvage leaves it out (lean_flagged) and keeps the ranking (deliberation/salvage.py), so
    # B's positions are stored with no lean, its position on the Board has none, and it still votes.
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    _, state = loaded(factory, run_id)
    texts = {letter: ScriptedSeat(letter, script, index).opening(state.frame, state.pack, NEUTRAL)
             for index, (letter, script) in enumerate(sorted(scripts("BBA").items()))}
    answer = json.loads(texts["B"])
    answer["p_best"] = [0.5, 0.2, 0.1, 0.0][:len(answer["p_best"])]
    texts["B"] = json.dumps(answer)
    drain(factory, answers(texts))
    by = steps(factory, run_id)
    assert (by["B"].status, by["B"].result_json["salvage"]["rules"].get("lean_flagged")) == ("succeeded", 1)
    with factory() as session:
        run = session.get(Run, run_id)
        stored = [(row.alternative, row.p) for row in session.scalars(select(CouncilPosition).where(CouncilPosition.run_id == run_id, CouncilPosition.seat_id == "B")
                                                                      .order_by(CouncilPosition.rank))]
        board = council.compile_board(session, CouncilRunState.load(session, run))
        decided = session.get(CouncilDecision, (run_id, 1))
    position = next(seat.position for seat in board.seats if seat.letter == "B")
    assert stored == [(alternative, None) for alternative in answer["ranking"]] and (position.ranking, position.p_best) == (tuple(answer["ranking"]), ())
    assert (run.status, decided.agreement) == ("completed", "2-1") and "B" in {seat.letter for seat in board.voters}


@pins("board-compile-openings")
def test_an_unknown_names_its_option_and_criterion_and_a_step_edited_after_the_decision_drops_its_position(app):
    frame, pack = frame_and_pack()
    texts = {}
    for index, (letter, script) in enumerate(sorted(scripts("BBA").items())):
        answer = json.loads(ScriptedSeat(letter, script, index).opening(frame, pack, NEUTRAL))
        answer["unknowns"] = [{"options": ["O1"], "criteria": ["K3"], "text": f"Seat {letter}: whether staff need training.", "decisive": True},
                              {"options": [], "criteria": [], "text": "Lead time.", "decisive": False}]
        texts[letter] = json.dumps(answer)
    factory = app.state.session_factory
    with TestClient(app) as client:
        run = start(client)
        drain(factory, answers(texts))
        with factory() as session:
            board = council.compile_board(session, CouncilRunState.load(session, session.get(Run, run["id"])))
        assert [dataclasses.astuple(item) for item in board.unknowns] == [
            item for letter in "ABC" for item in ((f"{letter}-U1", f"Seat {letter}: whether staff need training.", letter, "O1", "K3"),
                                                  (f"{letter}-U2", "Lead time.", letter, None, None))]
        decided = client.get(f"/api/runs/{run['id']}/board").json()
        with factory.begin() as session:
            session.scalar(select(Step).where(Step.run_id == run["id"], Step.role_slot_id == "B")).status = "failed"
        edited = client.get(f"/api/runs/{run['id']}/board").json()
    assert [seat["position"] is None for seat in edited["board"]["seats"]] == [False, True, False]
    assert decided["board_sha256"] == decided["decision_board_sha256"] == edited["decision_board_sha256"] != edited["board_sha256"]


@pins("cell-calculation", "cell-unverified")
def test_cells_that_name_calculations_and_quote_nothing_count_on_a_preference_and_never_on_a_must_have(app):
    # Seats A and B pass O1 on the budget (K1), the deadline (K2) and the preference for the lower cost (K4): each of these
    # cells quotes nothing and names both calculations. K1 and K2 are must-haves, so those verdicts settle neither.
    texts = scripted(*frame_and_pack())
    for letter in "AB":
        for criterion in ("K1", "K2", "K4"):
            texts[letter]["cells"][place(texts[letter], "O1", criterion)].update(verdict="pass", quotes=[], calculations=["C1", "C2"])
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    drain(factory, answers({letter: json.dumps(answer) for letter, answer in texts.items()}))
    with factory() as session:
        cells = {(letter, criterion): session.get(CouncilCell, (run_id, letter, 1, "O1", criterion)) for letter in "AB" for criterion in ("K1", "K2", "K4")}
        decided = json.loads(session.get(CouncilDecision, (run_id, 1)).record)["decision"]
        assert session.get(Run, run_id).status == "completed"
    unsupported = ("unverified", "unbound", ["C1", "C2"], "pass")
    assert {key: (cell.evidence, cell.party, list(cell.handles), cell.verdict) for key, cell in cells.items()} == {
        (letter, criterion): ("calculation", "neutral", ["C1", "C2"], "pass") if criterion == "K4" else unsupported for letter, criterion in cells}
    assert {item["criterion"]: (item["value"], item["basis"]) for item in decided["matrix"] if item["option"] == "O1" and item["criterion"] in ("K1", "K2", "K4")} == {
        "K1": ("unknown", "none"), "K2": ("unknown", "none"), "K4": ("pass", "agreement")}


# --- each item of each collection an opening holds ------------------------------------------------------------------------

FACT = "Fictional scenario: both purchased systems meet the stated workflow need."
NOT_HELD = "A sentence the fact does not hold."
ABSENT = {"evidence": "E99", "text": "Installation is included at no extra cost."}
# Two numbers: the calculation C1 holds the first and not the second, and C2 the second and not the first.
TWO_NUMBERS = "Option A costs at least 1,600.00 USD and Option B at least 1,840.00 USD over the horizon."


def scripted(frame, pack) -> dict:
    """Each seat's opening by meeting_support.scripts("BBA"), as a JSON object, by letter."""
    return {letter: json.loads(ScriptedSeat(letter, script, index).opening(frame, pack, NEUTRAL))
            for index, (letter, script) in enumerate(sorted(scripts("BBA").items()))}


def place(answer: dict, option: str, criterion: str) -> int:
    return next(index for index, cell in enumerate(answer["cells"]) if (cell["option"], cell["criterion"]) == (option, criterion))


def many_answers(frame, pack) -> tuple[dict, dict]:
    """Each seat's answer, edited as the comments below say, and each seat's unsupported paths and unassessed pairs,
    written from those edits."""
    texts = scripted(frame, pack)
    line = {handle: pack.item(handle).text.splitlines()[0] for handle in ("E1", "E2")}
    # Seat A: three cells quote E99, an item its packet does not hold, beside a quote of an item it holds (E99 first in the
    # second of them); the first of them also quotes E4; a cell's reason states a number its one quote does not hold, and
    # it cites no calculation; its first cell, decisive, is repeated, so the answer's places and the kept contribution's
    # differ; and its first finding quotes an item.
    a = texts["A"]
    for option in ("O1", "O2", "O3"):
        cell = a["cells"][place(a, option, "K3")]
        cell["quotes"] = [ABSENT, *cell["quotes"]] if option == "O2" else [*cell["quotes"], ABSENT]
    a["cells"][place(a, "O1", "K3")]["quotes"].insert(1, {"evidence": "E4", "text": "Replace handwritten labels with a repeatable label system"})
    # That first marked cell also cites both calculations: a marked cell keeps each of them among its handles.
    a["cells"][place(a, "O1", "K3")]["calculations"] = ["C1", "C2"]
    a["cells"][place(a, "O2", "K1")].update(quotes=[{"evidence": "E7", "text": FACT}], reason="The purchased systems cost 9,999.00 USD.")
    first = a["cells"][0]
    first.update(quotes=[{"evidence": "E1", "text": line["E1"]}, {"evidence": "E7", "text": FACT}], decisive=True)
    a["cells"].insert(1, dict(first))
    a["findings"][0]["quotes"] = [{"evidence": "E7", "text": FACT}]
    # Seat B: three pairs left unassessed, none of them the first; a cell whose second and third quotes verify, and of
    # those only the third's item may bind the cell's option; a cell with two quotes, neither verifying; and a cell whose
    # one quote does not verify and that cites two calculations.
    b = texts["B"]
    for option, criterion in (("O1", "K4"), ("O2", "K5"), ("O3", "K4")):
        del b["cells"][place(b, option, criterion)]
    b["cells"][place(b, "O2", "K3")]["quotes"] = [{"evidence": "E7", "text": NOT_HELD}, {"evidence": "E1", "text": line["E1"]},
                                                 {"evidence": "E2", "text": line["E2"]}]
    b["cells"][place(b, "O1", "K3")]["quotes"] = [{"evidence": "E7", "text": "short"}, {"evidence": "E9", "text": NOT_HELD}]
    b["cells"][place(b, "O1", "K1")].update(quotes=[{"evidence": "E7", "text": NOT_HELD}], calculations=["C1", "C2"], verdict="pass")
    # Seat C: four findings, the first with no quote and the others with quotes of mixed outcomes, one of them stating
    # TWO_NUMBERS with both calculations and another a number its quote does not hold, citing no calculation; a cell
    # stating TWO_NUMBERS with both calculations; its cell on O3 and K5 decisive; and its cells listed last first.
    c = texts["C"]
    c["findings"] = [c["findings"][0],
                     {"options": ["O2"], "quotes": [{"evidence": "E7", "text": NOT_HELD}, {"evidence": "E7", "text": FACT}], "calculations": ["C1", "C2"],
                      "text": TWO_NUMBERS},
                     {"options": ["O3"], "quotes": [{"evidence": "E9", "text": pack.item("E9").text}, {"evidence": "E9", "text": "short"},
                                                    {"evidence": "E12", "text": pack.item("E12").text}],
                      "calculations": [], "text": "Keeping the current workflow does not achieve the replacement goal."},
                     {"options": ["O1"], "quotes": [{"evidence": "E7", "text": FACT}], "calculations": [], "text": "Option A costs 9,999.00 USD over the horizon."}]
    c["cells"][place(c, "O1", "K1")].update(quotes=[{"evidence": "E7", "text": FACT}], calculations=["C1", "C2"], reason=TWO_NUMBERS)
    c["cells"][place(c, "O3", "K5")]["decisive"] = True
    c["cells"].reverse()
    for letter, answer in texts.items():
        answer["unknowns"] = [{"options": ["O1"], "criteria": ["K3"], "text": f"Seat {letter}: whether staff need training.", "decisive": True},
                              {"options": [], "criteria": [], "text": f"Seat {letter}: the lead time.", "decisive": False}]
    records = {"A": {"unsupported": ["$.cells[2]", "$.cells[7]", "$.cells[12]"], "not_assessed": []},
               "B": {"unsupported": [], "not_assessed": [["O1", "K4"], ["O2", "K5"], ["O3", "K4"]]},
               "C": {"unsupported": [], "not_assessed": []}}
    return {letter: json.dumps(answer) for letter, answer in texts.items()}, records


def oracle_cell(frame, pack, cell, marked: bool) -> tuple:
    """The evidence, party and handles to store for a kept cell, and its quotes' outcomes (deliberation/quotes.py verify):
    the evidence and party by the rule of orchestration/council.py's module docstring, and the handles (EvidencePack
    cell_handles) of the quotes that verify for verified evidence, of the calculations for a calculation, and otherwise of
    each quote's item and each calculation."""
    texts = tuple(pack.item(handle).text for handle in cell.calculations)
    outcomes = [verify(quote.text, pack.item(quote.evidence).text, cell.reason, texts) for quote in cell.quotes]
    verified = [quote for quote, outcome in zip(cell.quotes, outcomes) if outcome == VERIFIED]
    if marked:
        return ("unverified", "unbound", pack.cell_handles(frame, tuple(quote.evidence for quote in cell.quotes) + cell.calculations)), outcomes
    if verified:
        bound = [quote for quote in verified if pack.item(quote.evidence).binds(cell.option)]
        return ("verified", pack.item((bound or verified)[0].evidence).party, pack.cell_handles(frame, tuple(quote.evidence for quote in verified))), outcomes
    if cell.calculations and not cell.quotes and cell.criterion not in frame.must_haves:
        return ("calculation", "neutral", pack.cell_handles(frame, cell.calculations)), outcomes
    return ("unverified", "unbound", pack.cell_handles(frame, tuple(quote.evidence for quote in cell.quotes) + cell.calculations)), outcomes


@pins("decide-verify", "decide-store", "cell-marked", "cell-verified", "cell-party", "cell-calculation", "cell-unverified", "kept-records", "board-compile-rows",
      "board-compile-openings", "board-view", "stored-rows", "adr-unsupported-cell")
def test_each_item_of_each_collection_an_opening_holds_is_recorded_stored_and_shown(app):
    factory = app.state.session_factory
    with TestClient(app) as client:
        # Another council meeting is decided first, in the same database.
        start(client)
        drain(factory, registry(scripts("BBA")))
        run_id = start(client)["id"]
        _, state = loaded(factory, run_id)
        frame, pack = state.frame, state.pack
        texts, records = many_answers(frame, pack)
        drain(factory, answers(texts))
        view, set_aside = client.get(f"/api/runs/{run_id}/board").json(), client.get(f"/api/runs/{run_id}/decision").json()["sections"]["set_aside"]
    by = steps(factory, run_id)
    assert {letter: step.status for letter, step in by.items()} == {letter: "succeeded" for letter in "ABC"}
    # Each seat's salvage record is the one deliberation/salvage.py gives its text; each unsupported path and each
    # unassessed pair is in it, in order.
    for letter in "ABC":
        kept = salvage("rr_opening_v1", CouncilRequest(run_id, by[letter].id, "opening", letter, frame, pack, 16_000, 60).scope, texts[letter])
        assert by[letter].result_json["salvage"] == {"rules": dict(sorted(Counter(item.rule for item in kept.actions).items())), "repair": kept.repair(),
                                                     "unsupported": list(kept.unsupported), "not_assessed": [list(pair) for pair in kept.not_assessed],
                                                     "tokens": kept.tokens, "target": kept.target}, letter
    assert {letter: {key: by[letter].result_json["salvage"][key] for key in ("unsupported", "not_assessed")} for letter in "ABC"} == records
    assert by["A"].result_json["salvage"]["rules"] == {"duplicate": 1, "unknown_handle": 3}
    # Each stored cell and quote of the run, against the oracle.
    openings = {letter: Opening.model_validate_json(by[letter].result_json["contribution"]) for letter in "ABC"}
    cells, quotes = {}, {}
    for letter, opening in openings.items():
        step_id = by[letter].id
        for index, cell in enumerate(opening.cells):
            (evidence, party, handles), outcomes = oracle_cell(frame, pack, cell, f"$.cells[{index}]" in records[letter]["unsupported"])
            cells[(letter, cell.option, cell.criterion)] = (cell.verdict, evidence, party, list(handles), cell.reason, cell.decisive, step_id)
            for spot, (quote, outcome) in enumerate(zip(cell.quotes, outcomes)):
                quotes[f"{step_id}-c{index}-q{spot}"] = (letter, cell.option, cell.criterion, quote.evidence, quote.text, outcome)
        for index, finding in enumerate(opening.findings):
            calculations = tuple(pack.item(handle).text for handle in finding.calculations)
            for spot, quote in enumerate(finding.quotes):
                quotes[f"{step_id}-f{index}-q{spot}"] = (letter, None, None, quote.evidence, quote.text,
                                                         verify(quote.text, pack.item(quote.evidence).text, finding.text, calculations))
    with factory() as session:
        stored_cells = {(row.seat_id, row.option_id, row.criterion_id): (row.verdict, row.evidence, row.party, list(row.handles), row.reason, row.decisive,
                                                                          row.step_id)
                        for row in session.scalars(select(CouncilCell).where(CouncilCell.run_id == run_id))}
        stored_quotes = {row.id: (row.seat_id, row.option_id, row.criterion_id, row.handle, row.text, row.outcome)
                         for row in session.scalars(select(CouncilQuote).where(CouncilQuote.run_id == run_id))}
        rows, positions, stored = council_store.stored_rows(session, run_id)
    assert stored_cells == cells
    assert stored_quotes == quotes
    # The oracle, anchored to the edits.
    c_id, b_id = by["C"].id, by["B"].id
    assert [cells[("A", option, "K3")][1:3] for option in ("O1", "O2", "O3")] == [("unverified", "unbound")] * 3
    # The marked cell's handles are its quotes' items and both of its calculations; a verified cell resting on two quote
    # lines items of two options holds both items and each one's quote source (deliberation/agenda.py cell_handles).
    assert (cells[("A", "O1", "K3")][3], cells[("B", "O2", "K3")][3]) == (["C1", "C2", "E4", "E7"], ["E1", "E2", "passage_offer_a", "passage_offer_b"])
    assert cells[("A", "O1", "K1")][1:4] == ("verified", "O1", list(pack.cell_handles(frame, ("E1", "E7"))))
    assert cells[("A", "O2", "K1")][1:3] == ("unverified", "unbound")
    assert (cells[("B", "O2", "K3")][1:3], cells[("B", "O1", "K3")][1:4]) == (("verified", "O2"), ("unverified", "unbound", ["E7", "E9"]))
    assert cells[("B", "O1", "K1")][1:4] == ("unverified", "unbound", ["C1", "C2", "E7"])
    assert {key for key in cells if key[0] == "B"} == {("B", option, criterion) for option in ("O1", "O2", "O3") for criterion in ("K1", "K2", "K3", "K4", "K5")} - \
           {("B", "O1", "K4"), ("B", "O2", "K5"), ("B", "O3", "K4")}
    assert cells[("C", "O1", "K1")][1:3] == ("verified", "owner")
    assert [quotes[f"{c_id}-f{index}-q{spot}"][5] for index, spot in ((1, 0), (1, 1), (2, 0), (2, 1), (2, 2), (3, 0))] == \
           ["mismatch", "verified", "verified", "too_short", "verified", "numbers_missing"]
    b_place = next(index for index, cell in enumerate(openings["B"].cells) if (cell.option, cell.criterion) == ("O2", "K3"))
    assert [quotes[f"{b_id}-c{b_place}-q{spot}"][5] for spot in range(3)] == ["mismatch", "verified", "verified"]
    # The Board view shows each stored cell, in the order of the stored rows, and each stored quote, by ID.
    assert [(item["seat"], item["option"], item["criterion"], item["verdict"], item["reason"], item["handles"], item["evidence"], item["party"])
            for item in view["board"]["cells"]] == [(*key, value[0], value[4], value[3], value[1], value[2]) for key, value in sorted(cells.items())]
    assert [(item["seat"], item["option"], item["criterion"], item["handle"], item["text"], item["outcome"]) for item in view["quotes"]] == \
           [quotes[key] for key in sorted(quotes)]
    # The decision record tells each reading that does not count with the quotes its opening gave, in their order.
    told = {(item["seat"], item["option"], item["criterion"]): [(quote["handle"], quote["text"], quote["outcome"]) for quote in item["quotes"]] for item in set_aside}
    assert told == {key: [quote[3:] for quote in quotes.values() if quote[:3] == key] for key in told} and len(told[("B", "O1", "K3")]) > 1
    # stored_rows reads only this run's rows, in the orders its docstring names.
    assert [(row.seat_id, row.round, row.option_id, row.criterion_id) for row in rows] == [(key[0], 1, key[1], key[2]) for key in sorted(cells)]
    assert [(row.seat_id, row.round, row.rank, row.alternative) for row in positions] == \
           [(letter, 1, rank, alternative) for letter in "ABC" for rank, alternative in enumerate(openings[letter].ranking, 1)]
    assert [row.id for row in stored] == sorted(quotes)
    # Each seat's position on the Board: its ranking, its lean and its decisive cells, from its opening.
    expected = {letter: Position(opening.ranking, tuple(zip(opening.ranking, opening.p_best)), opening.case,
                                 tuple((cell.option, cell.criterion) for cell in opening.cells if cell.decisive)) for letter, opening in openings.items()}
    shown = {item["letter"]: item["position"] for item in view["board"]["seats"]}
    assert {letter: (position["ranking"], position["p_best"], position["decisive"]) for letter, position in shown.items()} == \
           {letter: (list(position.ranking), [[name, str(value)] for name, value in position.p_best], [list(pair) for pair in position.decisive])
            for letter, position in expected.items()}
    assert ["O3", "K5"] in shown["C"]["decisive"]
    assert [tuple(item[key] for key in ("id", "text", "raised_by", "option", "criterion")) for item in view["board"]["unknowns"]] == [
        item for letter in "ABC" for item in ((f"{letter}-U1", f"Seat {letter}: whether staff need training.", letter, "O1", "K3"),
                                              (f"{letter}-U2", f"Seat {letter}: the lead time.", letter, None, None))]


@pins("cell-marked", "decide-store", "adr-unsupported-cell")
def test_a_cell_is_stored_unverified_for_its_own_unsupported_path_and_not_for_a_near_miss_of_it(app):
    # By seat: the cells and the findings that also quote E99, an item the packet does not hold, so that salvage marks them,
    # and the cells that quote only the owner's fact. Seat A's marked $.cells[12] shares its beginning with cell 1's path and
    # its end with cell 2's, and its marked $.findings[0] shares its end with cell 0's. Seat B holds the reverse: a marked
    # cell 1 beside cells 11 and 12.
    rows = {"A": ((12,), (0,), (0, 1, 2)), "B": ((1,), (), (11, 12))}
    fact = {"evidence": "E7", "text": FACT}
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    _, state = loaded(factory, run_id)
    texts = scripted(state.frame, state.pack)
    for letter, (cells, findings, sound) in rows.items():
        for name, indexes, quotes in (("cells", cells, [fact, ABSENT]), ("findings", findings, [fact, ABSENT]), ("cells", sound, [fact])):
            for index in indexes:
                texts[letter][name][index]["quotes"] = quotes
    drain(factory, answers({letter: json.dumps(answer) for letter, answer in texts.items()}))
    by = steps(factory, run_id)
    with factory() as session:
        stored = {(row.seat_id, row.option_id, row.criterion_id): (row.evidence, row.party, list(row.handles))
                  for row in session.scalars(select(CouncilCell).where(CouncilCell.run_id == run_id))}
    for letter, (cells, findings, sound) in rows.items():
        kept = Opening.model_validate_json(by[letter].result_json["contribution"]).cells
        assert by[letter].result_json["salvage"]["unsupported"] == [f"$.findings[{index}]" for index in findings] + [f"$.cells[{index}]" for index in cells]
        assert {index: stored[(letter, kept[index].option, kept[index].criterion)] for index in cells + sound} == {
            **dict.fromkeys(cells, ("unverified", "unbound", ["E7"])), **dict.fromkeys(sound, ("verified", "owner", ["E7"]))}, letter


@pins("kept-records", "decide-store")
def test_an_opening_with_no_cells_records_every_pair_unassessed_and_still_votes(app):
    factory = app.state.session_factory
    with TestClient(app) as client:
        run_id = start(client)["id"]
        _, state = loaded(factory, run_id)
        texts = scripted(state.frame, state.pack)
        texts["B"]["cells"] = []
        drain(factory, answers({letter: json.dumps(answer) for letter, answer in texts.items()}))
        decision = client.get(f"/api/runs/{run_id}/decision").json()
    by = steps(factory, run_id)
    assert by["B"].status == "succeeded"
    assert by["B"].result_json["salvage"]["not_assessed"] == [[option, criterion] for option in ("O1", "O2", "O3") for criterion in ("K1", "K2", "K3", "K4", "K5")]
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(CouncilCell).where(CouncilCell.run_id == run_id, CouncilCell.seat_id == "B")) == 0
    assert [(seat["seat"], seat["voted"]) for seat in decision["seats"]] == [("A", True), ("B", True), ("C", True)]


# --- the order of the stored rows -----------------------------------------------------------------------------------------


def rewritten(factory, run_id: str, models) -> None:
    """Each row of ``models`` for the run deleted, then written again in the reverse of the order a read gave them."""
    with factory.begin() as session:
        for model in models:
            rows = list(session.scalars(select(model).where(model.run_id == run_id)))
            values = [{column.key: getattr(row, column.key) for column in sa_inspect(model).column_attrs} for row in rows]
            for row in rows:
                session.delete(row)
            session.flush()
            for value in reversed(values):
                session.add(model(**value))
            session.flush()


@pins("stored-rows", "board-compile-rows", "load-refuses-frame")
def test_the_stored_rows_are_read_in_their_documented_order_whatever_order_the_database_holds_them_in(app):
    # The frame rows are written again last first right after framing, and the positions after the decision: the meeting
    # still loads and completes, the Board view is unchanged, and its hash is the decision's.
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    advanced(factory, run_id)
    rewritten(factory, run_id, (CouncilFrameOption, CouncilFrameCriterion))
    drain(factory, registry(scripts("BBA")))
    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stop_reason) == ("completed", "protocol_complete")
        before = council.board_view(session, CouncilRunState.load(session, run))
    rewritten(factory, run_id, (CouncilPosition,))
    with factory() as session:
        after = council.board_view(session, CouncilRunState.load(session, session.get(Run, run_id)))
        _, positions, _ = council_store.stored_rows(session, run_id)
    assert [(row.seat_id, row.rank) for row in positions] == [(letter, rank) for letter in "ABC" for rank in range(1, 5)]
    assert after == before and before["board_sha256"] == before["decision_board_sha256"]


@pins("stored-rows", "run-state")
def test_stored_rows_and_load_order_each_read_by_its_keys(app):
    """The ORDER BY of each read that stored_rows and CouncilRunState.load make: cells by seat, round, option and
    criterion, positions by seat, round and rank, and quotes by ID (stored_rows); frame options by ordinal and frame
    criteria by rank, the order in which frame_rows lists the Frame load builds (domain/frame.py frame_from_brief) and
    compares them with; and opening steps by letter and the clerk's by round (load)."""
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    drain(factory, registry(scripts("BBA")))
    sent = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        sent.append(" ".join(statement.split()))

    engine = factory.kw["bind"]
    event.listen(engine, "before_cursor_execute", capture)
    try:
        with factory() as session:
            council_store.stored_rows(session, run_id)
            CouncilRunState.load(session, session.get(Run, run_id))
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    def order(table: str) -> list[str]:
        return [statement.partition(" ORDER BY ")[2] for statement in sent if statement.startswith("SELECT") and f" FROM {table} " in f"{statement} "]

    assert {table: order(table) for table in ("cells", "positions", "quotes", "frame_options", "frame_criteria", "steps")} == {
        "cells": ["cells.seat_id, cells.round, cells.option_id, cells.criterion_id"], "positions": ["positions.seat_id, positions.round, positions.rank"],
        "quotes": ["quotes.id"], "frame_options": ["frame_options.ordinal"], "frame_criteria": ["frame_criteria.rank"],
        "steps": ["steps.role_slot_id, steps.round"]}


# --- the decision and its publication -------------------------------------------------------------------------------------


@pins("decide-decision", "decide-compile", "decide-verify")
def test_the_decision_record_is_these_bytes_and_its_events_and_row_name_what_it_decided(app):
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    drain(factory, registry(scripts("BBA")))
    ids = sorted(step.id for step in steps(factory, run_id).values())
    run, state = loaded(factory, run_id)
    with factory() as session:
        board = council.compile_board(session, state)
        row = session.get(CouncilDecision, (run_id, 1))
        quotes = {item.outcome for item in session.scalars(select(CouncilQuote).where(CouncilQuote.run_id == run_id))}
    decision = decide(state.frame, board, valuation_date=state.valuation_date)
    # The sections, one for each that decision/build.py builds, are pinned by test_decision_record.py.
    sections = json.loads(row.record)["sections"]
    assert set(sections) == {"headline", "positions", "lean", "minority", "eliminated", "conditions", "cruxes", "set_aside", "attestations", "reasons", "what_would_change",
                             "next_actions", "questions", "sources"} and None not in sections.values()
    expected = json.dumps({"record_schema": "decision-record-v1", "spec": dict(QUICK.pin), "valuation_date": state.valuation_date.isoformat(),
                           "valuation_timezone": "America/Phoenix", "decision": to_json(decision), "board_sha256": board_sha256(board), "computed_from_step_ids": ids,
                           "sections": sections, "degraded": []}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert row.record == expected and hashlib.sha256(expected.encode("utf-8")).hexdigest() == row.record_sha256
    record = json.loads(row.record)["decision"]
    assert (record["status"], record["recommended"], record["agreement"], record["borda"]) == ("majority", "O2", "2-1", [["O1", 4], ["O2", 5], ["DEFER", 0]])
    assert "Option A · lower upfront" in row.record and all("/" in weight for _, weight in record["weights"])
    assert (row.spec_id, row.spec_hash, row.rule_version, row.status, row.recommended_option_id, row.agreement, row.readiness, row.board_sha256,
            list(row.computed_from_step_ids)) == (QUICK.spec_id, QUICK.spec_hash, "board-decision-v2", "majority", "O2", "2-1", decision.readiness,
                                                  board_sha256(board), ids)
    assert quotes == {"verified"}
    assert run_events(factory, run_id)[-3:-1] == [("stage.settled", {"stage": "opening", "succeeded": 3, "scheduled": 3}),
                                                  ("decision.recorded", {"status": "majority", "recommended": "O2", "board_sha256": board_sha256(board),
                                                                         "record_sha256": row.record_sha256})]


def test_the_records_json_form_is_the_decisions_fields_with_fractions_decimals_and_dates_as_text():
    @dataclasses.dataclass(frozen=True)
    class Part:
        share: Fraction
        cost: Decimal
        on: date
        names: list

    assert council._plain((Part(Fraction(2, 3), Decimal("1.50"), date(2026, 12, 21), ["a", ("b",)]), 7, "x", None)) == \
           [{"share": "2/3", "cost": "1.50", "on": "2026-12-21", "names": ["a", ["b"]]}, 7, "x", None]


def headline_meeting(app, suffix: str, adapters, payload=None):
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration(), payload=payload, suffix=suffix)
    drain(factory, adapters)
    with factory() as session:
        content = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id)).content
    return run_id, content


@pins("publish-store", "publish-validity", "publish-minutes", "publish-end", "kind", "recorded-no-clerk", "adr-no-usage")
def test_the_published_content_is_this_record_and_each_status_has_its_headline(app):
    factory = app.state.session_factory
    run_id, content = headline_meeting(app, "majority", registry(scripts("BBA")))
    with factory() as session:
        run = session.get(Run, run_id)
        row = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id))
        decided = session.get(CouncilDecision, (run_id, 1))
        published = session.scalar(select(Event).where(Event.run_id == run_id, Event.event_type == "report.published"))
        finish = session.get(BudgetOperation, f"finish_{run_id}")
        assert (run.report_version, run.version, finish.status, finish.reserved_usd) == (1, 4, "released", "0")
        # The run's valuation date: its first admission's day in the brief's timezone, America/Phoenix.
        valued = run.first_admitted_at.replace(tzinfo=run.first_admitted_at.tzinfo or timezone.utc).astimezone(ZoneInfo("America/Phoenix")).date()
    ids = sorted(step.id for step in steps(factory, run_id).values())
    seats = [{"seat": letter, "lens": "neutral", "vendor": vendor, "model": f"simulated-{vendor}-v1", "status": "succeeded", "error_code": None, "voted": True}
             for letter, vendor in zip("ABC", PROVIDERS)]
    record = json.loads(decided.record)
    sections = record["sections"]
    assert content == {"kind": "council-decision-v1", "id": row.id, "run_id": run_id, "version": 1, "event_cutoff": published.sequence, "simulated": True,
                       "valuation_date": valued.isoformat(), "valuation_timezone": "America/Phoenix", "execution_status": "completed", "stop_reason": "protocol_complete", "spec": dict(QUICK.pin),
                       "record_schema": "decision-record-v1", "decision": record["decision"], "sections": sections, "degraded": [],
                       "record_sha256": decided.record_sha256, "board_sha256": decided.board_sha256,
                       "computed_from_step_ids": ids, "seats": seats, "single_position": None,
                       # council-quick-v1 asks no clerk: the minutes are the first sentences of each of the record's lists.
                       "minutes": {"template": True, "why": "no_clerk_call", "headline": "Majority 2-1 for O2: Option B · lower recurring", "readiness": "conditional",
                                   "because": record["decision"]["conditions"][0], "record_sha256": decided.record_sha256, "clerk": None,
                                   "reasons": sections["reasons"][:3], "what_would_change": sections["what_would_change"][:3], "next_steps": sections["next_actions"][:3],
                                   "questions_for_owner": sections["questions"][:2],
                                   "template_lists": ["reasons", "what_would_change", "next_steps", "questions_for_owner"]}}
    assert [len(sections[name]) for name in ("reasons", "what_would_change", "next_actions", "questions")] == [5, 4, 5, 2]
    assert (row.version, row.event_cutoff, row.content_sha256) == (1, published.sequence, published.payload["content_sha256"])
    assert re.fullmatch(r"report_[0-9a-f]{32}", row.id)
    assert published.payload == {"report_id": row.id, "version": 1, "kind": "council-decision-v1", "execution_status": "completed", "status": "majority",
                                 "readiness": decided.readiness, "simulated": True, "content_sha256": row.content_sha256}
    found = {}
    for suffix, adapters, payload in (("consensus", registry(scripts("BBB")), None), ("split", registry(scripts("ABD")), None), ("needs_evidence", None, None),
                                      ("no_feasible_option", registry(scripts("BBA")), over_budget_brief()),
                                      ("insufficient_openings", registry(scripts("BBA"), faults={"A": "refusal", "B": "refusal"}), None)):
        run_id, content = headline_meeting(app, suffix, adapters, payload)
        found[suffix] = (content["decision"]["status"], content["minutes"]["headline"], content["single_position"])
    single = found["insufficient_openings"][2]
    opening = opening_positions(factory, "run_insufficient_openings")["C"]
    assert single == {"seat": "C", "lens": "neutral", "ranking": list(opening.ranking), "statement": opening.case,
                      "label": "One adviser's position only: it is shown, but it is not a decision."} and opening.ranking[0] == "O1"
    assert found == {"consensus": ("consensus", "Consensus 3-0 for O2: Option B · lower recurring", None), "split": ("split", "Split", None),
                     "needs_evidence": ("needs_evidence", "Needs evidence", None),
                     "no_feasible_option": ("no_feasible_option", "No option meets the must-haves", None),
                     "insufficient_openings": ("insufficient_openings", "Too few advisers' openings", single)}


@pins("board-view", "board-route", "adr-council-routes")
def test_the_board_view_is_this_record(app):
    factory = app.state.session_factory
    with TestClient(app) as client:
        run = start(client)
        drain(factory, registry(scripts("BBA")))
        view = client.get(f"/api/runs/{run['id']}/board").json()
    _, state = loaded(factory, run["id"])
    with factory() as session:
        board = council.compile_board(session, state)
        decided = session.get(CouncilDecision, (run["id"], 1))
        quotes = [{"seat": item.seat_id, "option": item.option_id, "criterion": item.criterion_id, "handle": item.handle, "text": item.text,
                   "outcome": item.outcome} for item in session.scalars(select(CouncilQuote).where(CouncilQuote.run_id == run["id"]).order_by(CouncilQuote.id))]
    assert view == {"run_id": run["id"], "spec": dict(QUICK.pin), "board_sha256": board_sha256(board), "decided": True,
                    "decision_board_sha256": decided.board_sha256, "board": to_json(board), "quotes": quotes}
    assert quotes and {(item["option"], item["criterion"]) for item in quotes} == {("O1", "K3"), ("O2", "K3"), ("O3", "K3")}
    assert view["board"]["seats"][1] == {"letter": "B", "lens": "neutral", "vendor": "anthropic", "model": "simulated-anthropic-v1", "duty": "seat",
                                         "peer_order": [], "position": to_json(board.seats[1].position)}


# --- the worker's records -------------------------------------------------------------------------------------------------


@pins("kept-records", "receipt-error")
def test_the_kept_opening_and_an_empty_salvage_record_are_these_records(app, monkeypatch):
    frame, pack = frame_and_pack()
    request = CouncilRequest("run_x", "step_x", "opening", "A", frame, pack, 16_000, 60)
    text = ScriptedSeat("A", scripts("BBA")["A"], 0).opening(frame, pack, NEUTRAL)
    result = ProviderResult(None, Decimal("0.0012"), {"input_tokens": 3000, "output_tokens": 400}, False, "openai", "gpt-x", "req_1", text)
    kept = salvage("rr_opening_v1", request.scope, text)
    record, salvaged = council_steps.kept_opening(request, result)
    expected_salvage = {"rules": {}, "repair": kept.repair(), "unsupported": [], "not_assessed": [], "tokens": kept.tokens, "target": request.scope.target}
    assert salvaged == expected_salvage and kept.kept and not kept.actions
    assert record == {"contract": "rr_opening_v1", "contribution": dump(kept.contribution), "salvage": expected_salvage,
                      "usage": {"input_tokens": 3000, "output_tokens": 400}, "simulated": False, "actual_provider": "openai", "actual_model": "gpt-x"}
    from round_robin.worker import tasks
    monkeypatch.setattr(tasks, "kept_opening", lambda *arguments: (_ for _ in ()).throw(RuntimeError("salvage raised")))
    empty = {"rules": {}, "repair": "", "unsupported": [], "not_assessed": [], "tokens": 0, "target": 0}
    assert tasks.council_receipt(request, result) == (None, empty)
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    drain(factory, registry(scripts("BBA")))
    assert [attempt.response_json for attempt in attempts(factory, run_id)] == [{"error_code": "answer_not_kept", "salvage": empty}] * 3
    with factory() as session:
        stored = {step.role_slot_id: step.result_json for step in session.scalars(select(Step).where(Step.run_id == run_id))}
    assert stored == {letter: None for letter in "ABC"}


@pins("receipt-record", "claim-adapter")
def test_the_worker_commits_the_kept_record_with_its_attempt_for_each_seat(app):
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    adapters = registry(scripts("BBA"))
    drain(factory, adapters)
    frame, pack = frame_and_pack()
    sent = {attempt.step_id: attempt for attempt in attempts(factory, run_id)}
    # Each seat's request went to the given registry's adapter for its vendor.
    assert {provider: [request.role_slot for request in adapter.requests] for provider, adapter in adapters.items()} == {"openai": ["A"], "anthropic": ["B"], "google": ["C"]}
    for letter, step in steps(factory, run_id).items():
        attempt = sent[step.id]
        assert set(step.result_json) == {"contract", "contribution", "salvage", "usage", "simulated", "actual_provider", "actual_model", "attempt_id"}
        assert (step.result_json["attempt_id"], step.result_json["simulated"], step.result_json["actual_provider"]) == (attempt.id, True, step.provider)
        assert attempt.response_json == step.result_json and step.result_json["actual_model"].startswith("scripted-council-")


@pins("simulated-advisers-defer", "simulated-advisers-outcome", "simulated-advisers", "claim-adapter")
def test_simulated_advisers_recommend_no_option_on_the_sample_brief_or_on_one_whose_options_are_all_over_budget(app):
    factory = app.state.session_factory
    found = {}
    for suffix, payload in (("sample", None), ("over", over_budget_brief())):
        run_id, content = headline_meeting(app, suffix, None, payload)
        found[suffix] = (content["decision"]["status"], content["decision"]["recommended"], content["simulated"])
        for step in steps(factory, run_id).values():
            opening = Opening.model_validate_json(step.result_json["contribution"])
            assert opening.ranking[0] == "DEFER" and len(opening.cells) == 15
            assert {(cell.verdict, cell.quotes, cell.calculations) for cell in opening.cells} == {("unknown", (), ())}
            assert step.result_json["actual_model"].startswith("scripted-council-")
    assert found == {"sample": ("needs_evidence", None, True), "over": ("no_feasible_option", None, True)}
    assert council_steps.DEFERRING == Truth(("DEFER",))


@pins("kept")
def test_the_worker_salvages_each_adapters_text_once_per_seat_with_the_scripted_seats_stray_fields(app, monkeypatch):
    from collections import Counter
    factory = app.state.session_factory
    real = council_steps.salvage
    calls = []

    def spy(contract, scope, text):
        calls.append((contract, text))
        return real(contract, scope, text)

    monkeypatch.setattr(council_steps, "salvage", spy)
    run_id = seed(factory, council_run_configuration(), suffix="stray")
    _, state = loaded(factory, run_id)
    seats = {letter: ScriptedSeat(letter, Script("stray_fields", script.truth), index) for index, (letter, script) in enumerate(sorted(scripts("BBA").items()))}
    drain(factory, {provider: ScriptedCouncilProvider(provider, seats=seats) for provider in PROVIDERS})
    _, state = loaded(factory, run_id)
    texts = {letter: seat.opening(state.frame, state.pack, NEUTRAL) for letter, seat in seats.items()}
    assert sorted(calls) == sorted(("rr_opening_v1", text) for text in texts.values())
    for letter, step in steps(factory, run_id).items():
        kept = real("rr_opening_v1", CouncilRequest(run_id, step.id, "opening", letter, state.frame, state.pack, 16_000, 60).scope, texts[letter])
        assert step.result_json["salvage"]["rules"] == dict(sorted(Counter(item.rule for item in kept.actions).items()))
        assert step.result_json["salvage"]["rules"]["stray_field"] == 5, letter


# --- which run's decision, and which day (rd-7 round 6) -----------------------------------------------------------------


@pins("board-view", "publish-store")
def test_the_board_view_and_the_report_of_each_run_read_that_runs_own_decision(app):
    factory = app.state.session_factory
    with TestClient(app) as client:
        first = start(client)["id"]
        drain(factory, registry(scripts("BBA")))
        second = start(client)["id"]
        advanced(factory, second)
        # The second run is framed and undecided beside the first, decided.
        undecided = client.get(f"/api/runs/{second}/board").json()
        drain(factory, registry(scripts("ABA")))
        views = {run_id: client.get(f"/api/runs/{run_id}/board").json() for run_id in (first, second)}
    with factory() as session:
        decisions = {run_id: (session.get(CouncilDecision, (run_id, 1)).board_sha256, session.get(CouncilDecision, (run_id, 1)).record_sha256)
                     for run_id in (first, second)}
        reports = {run_id: session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id)).content for run_id in (first, second)}
        statuses = {run_id: session.get(Run, run_id).status for run_id in (first, second)}
    assert (undecided["decided"], undecided["decision_board_sha256"]) == (False, None)
    assert decisions[first][0] != decisions[second][0] and statuses == {first: "completed", second: "completed"}
    assert {run_id: (view["decided"], view["decision_board_sha256"], view["board_sha256"]) for run_id, view in views.items()} == \
           {run_id: (True, decisions[run_id][0], decisions[run_id][0]) for run_id in (first, second)}
    assert {run_id: (content["board_sha256"], content["record_sha256"]) for run_id, content in reports.items()} == decisions


def dated_brief(day: date, zone: str) -> dict:
    """The over-budget brief (no option meets its must-have budget) in ``zone``, whose first quote line of Option A is valid
    until ``day`` and whose Option A states a tax rate dated ``day``: its evidence pack on ``day`` is that of no other day,
    since the line has expired the day after and the calculator refuses the rate the day before (research/calculator.py)."""
    payload = over_budget_brief()
    payload["timezone"] = zone
    option = payload["options"][0]
    option["cost_components"][0]["quote_valid_until"] = day.isoformat()
    option["tax_rates"] = [{"id": "tax_a_upfront", "label": "Sales tax on the purchase", "percent": "5", "applies_to": [option["cost_components"][0]["id"]],
                            "rate_date": day.isoformat(), "source_ref": option["cost_components"][0]["source_ref"]}]
    return payload


@pins("valuation-date", "state-pack", "publish-validity", "certified-expiry", "report-readiness-certified")
def test_a_meeting_first_admitted_on_another_day_values_its_pack_packets_and_decision_on_that_day(app, monkeypatch):
    from datetime import datetime, time as clock_time, timedelta
    from round_robin.api import events
    factory = app.state.session_factory
    phoenix, tokyo = "America/Phoenix", "Asia/Tokyo"
    # Each case: the zone, the instant of the first admission (None for a run never admitted, which is valued on the day it
    # was created, the third item), and the day that instant or that creation is in the zone, which no clock reading gives.
    cases = {"Phoenix, the UTC day after": (phoenix, datetime(2026, 6, 15, 3, 30, tzinfo=timezone.utc), None, date(2026, 6, 14)),
             "Tokyo, the UTC and Phoenix day before": (tokyo, datetime(2026, 6, 15, 16, 0, tzinfo=timezone.utc), None, date(2026, 6, 16)),
             "Phoenix, the last second of its day": (phoenix, datetime(2026, 6, 15, 6, 59, 59, tzinfo=timezone.utc), None, date(2026, 6, 14)),
             "Phoenix, the first second of its day": (phoenix, datetime(2026, 6, 15, 7, 0, 0, tzinfo=timezone.utc), None, date(2026, 6, 15)),
             "never admitted": (phoenix, None, datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc), date(2026, 6, 10))}
    found, unique = {}, {}
    for index, (label, (zone, admitted, created, day)) in enumerate(cases.items()):
        payload = dated_brief(day, zone)
        frame, pack = frame_and_pack(payload, day)
        unique[label] = all(frame_and_pack(payload, other)[1] != pack for other in (day - timedelta(days=1), day + timedelta(days=1)))
        run_id = seed(factory, council_run_configuration(), payload=payload, suffix=f"dated{index}")
        with factory.begin() as session:
            run = session.get(Run, run_id)
            if admitted is not None:
                run.first_admitted_at = admitted
            else:
                run.created_at = created
        if admitted is not None:
            drain(factory, registry(scripts("BBA")))
        with factory() as session:
            run = session.get(Run, run_id)
            state = CouncilRunState.load(session, run)
            packets = {step.role_slot_id: step.packet_sha256 for step in session.scalars(select(Step).where(Step.run_id == run_id))}
            report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id))
            content = report.content if report is not None else None
            found[label] = (state.valuation_date, state.pack == pack, run.status,
                            packets == {plan.letter: opening_packet(frame, pack, plan.card).packet_sha256 for plan in state.seats} if packets else None,
                            None if content is None else (content["valuation_date"], content["valuation_timezone"], content["decision"]["status"],
                                                          content["decision"]["readiness"], content["decision"]["decision_valid_through"]))
            if content is not None:
                # The run view certifies the decision through the last second of its validity date in its zone, and no longer.
                through = date.fromisoformat(content["decision"]["decision_valid_through"])
                readiness = []
                for instant in (datetime.combine(through, clock_time(23, 59, 59), ZoneInfo(zone)), datetime.combine(through + timedelta(days=1), clock_time(0, 0, 0), ZoneInfo(zone))):
                    monkeypatch.setattr(events, "utcnow", lambda instant=instant: instant.astimezone(timezone.utc))
                    readiness.append(events.run_view(session, run)["readiness"])
                found[label] += (tuple(readiness),)
    certified = ("no_feasible_option", None)
    assert unique == {label: True for label in cases}
    assert found == {"Phoenix, the UTC day after": (date(2026, 6, 14), True, "completed", True,
                                                    ("2026-06-14", phoenix, "no_feasible_option", "no_feasible_option", "2026-06-14"), certified),
                     "Tokyo, the UTC and Phoenix day before": (date(2026, 6, 16), True, "completed", True,
                                                               ("2026-06-16", tokyo, "no_feasible_option", "no_feasible_option", "2026-06-16"), certified),
                     "Phoenix, the last second of its day": (date(2026, 6, 14), True, "completed", True,
                                                             ("2026-06-14", phoenix, "no_feasible_option", "no_feasible_option", "2026-06-14"), certified),
                     "Phoenix, the first second of its day": (date(2026, 6, 15), True, "completed", True,
                                                              ("2026-06-15", phoenix, "no_feasible_option", "no_feasible_option", "2026-06-15"), certified),
                     "never admitted": (date(2026, 6, 10), True, "queued", None, None)}


# --- the read boundary of the council tables (rd-7 round 6) --------------------------------------------------------------


class Raising:
    """A session whose reads of ``model`` raise ``kind``, and which hands every other call to ``session``."""

    def __init__(self, session, model, kind):
        self.session, self.model, self.kind = session, model, kind

    def get(self, model, key):
        if model is self.model:
            raise self.kind("a stored value that does not decode")
        return self.session.get(model, key)

    def scalars(self, statement):
        if statement.column_descriptions[0]["entity"] is self.model:
            raise self.kind("a stored value that does not decode")
        return self.session.scalars(statement)


def raised(call) -> str:
    try:
        call()
    except Exception as error:  # noqa: BLE001 - the table records the type each read raises
        return type(error).__name__
    return "read"


@pins("undecodable", "undecodable-cases", "load-refuses-undecodable", "stored-rows-undecodable")
def test_each_read_of_a_council_runs_stored_rows_refuses_what_does_not_decode(app):
    from sqlalchemy import text
    from backend.tests.council.meeting_support import TOO_DEEP
    factory = app.state.session_factory
    sqlite = factory.kw["bind"].dialect.name == "sqlite"
    cast = ":value" if sqlite else "CAST(:value AS json)"
    run_id = seed(factory, council_run_configuration())
    drain(factory, registry(scripts("BBA")))
    # Stored damage, each restored after it is read: text cut short and JSON nested too deep (on PostgreSQL, whose JSON
    # columns hold only valid JSON, only the second), and on SQLite a number in a date-and-time column, which SQLite stores
    # as given.
    damage = {"frames.facts": ("frames", "facts", "run_id = :run", cast), "frames.unknowns": ("frames", "unknowns", "run_id = :run", cast),
              "frame_options.quote_lines": ("frame_options", "quote_lines", "run_id = :run AND option_id = 'O3'", cast),
              "decisions.computed_from_step_ids": ("decisions", "computed_from_step_ids", "run_id = :run", cast),
              "cells.handles": ("cells", "handles", "run_id = :run AND seat_id = 'C'", cast)}
    values = {"text cut short": "{", "nested too deep": TOO_DEEP} if sqlite else {"nested too deep": TOO_DEEP}
    found = {}
    for column, (table, name, where, bind) in damage.items():
        with factory() as session:
            original = session.execute(text(f"SELECT {name} FROM {table} WHERE {where}"), {"run": run_id}).scalars().all()
        for shape, value in values.items():
            with factory.begin() as session:
                session.execute(text(f"UPDATE {table} SET {name} = {bind} WHERE {where}"), {"run": run_id, "value": value})
            with factory() as session:
                found[(column, shape)] = (raised(lambda: CouncilRunState.load(session, session.get(Run, run_id))), raised(lambda: council_store.stored_rows(session, run_id)))
            with factory.begin() as session:
                for item in original:
                    session.execute(text(f"UPDATE {table} SET {name} = {bind} WHERE {where}"), {"run": run_id, "value": item if isinstance(item, str) else json.dumps(item)})
    if sqlite:
        # A number in the decision's date-and-time column (the CHECK constraint of positions.p keeps text out of the
        # tables' one decimal column, so a TypeError reaches stored_rows only through the stand-ins below).
        with factory() as session:
            saved = session.execute(text("SELECT created_at FROM decisions WHERE run_id = :run"), {"run": run_id}).scalar_one()
        with factory.begin() as session:
            session.execute(text("UPDATE decisions SET created_at = 5 WHERE run_id = :run"), {"run": run_id})
        with factory() as session:
            found[("decisions.created_at", "a number")] = (raised(lambda: CouncilRunState.load(session, session.get(Run, run_id))),
                                                           raised(lambda: council_store.stored_rows(session, run_id)))
        with factory.begin() as session:
            session.execute(text("UPDATE decisions SET created_at = :saved WHERE run_id = :run"), {"run": run_id, "saved": saved})
    # Each read the boundary covers, made to raise each error of UNDECODABLE, and one outside it, which passes unchanged.
    reads = {CouncilFrame: "load", CouncilFrameOption: "load", CouncilFrameCriterion: "load", CouncilDecision: "load", CouncilCell: "stored_rows",
             CouncilPosition: "stored_rows", CouncilQuote: "stored_rows"}
    with factory() as session:
        run = session.get(Run, run_id)
        for model, reader in reads.items():
            for kind in (ValueError, TypeError, RecursionError, ZeroDivisionError):
                stand_in = Raising(session, model, kind)
                call = (lambda: CouncilRunState.load(stand_in, run)) if reader == "load" else (lambda: council_store.stored_rows(stand_in, run_id))
                found[(model.__tablename__, kind.__name__)] = raised(call)
        assert raised(lambda: CouncilRunState.load(session, run)) == raised(lambda: council_store.stored_rows(session, run_id)) == "read"
    refused = "CouncilStateError"
    expected = {(column, shape): (refused, "read") for column in ("frames.facts", "frames.unknowns", "frame_options.quote_lines", "decisions.computed_from_step_ids")
                for shape in values}
    expected.update({("cells.handles", shape): ("read", refused) for shape in values})
    if sqlite:
        expected[("decisions.created_at", "a number")] = (refused, "read")
    expected.update({(model.__tablename__, kind): refused if kind != "ZeroDivisionError" else "ZeroDivisionError" for model in reads
                     for kind in ("ValueError", "TypeError", "RecursionError", "ZeroDivisionError")})
    assert found == expected and council_store.UNDECODABLE == (ValueError, TypeError, RecursionError)
