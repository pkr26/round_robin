"""The protocol spec governs a council meeting (rd-7-quick-executor acceptance 5; complexity-metrics-6).

- ``FIELDS`` holds each field of ProtocolSpec and of its parts with how council code reads it: a value it acts on, a
  value it pins and verifies, a value its executor refuses when it does not apply it, or a value the spec type binds to a
  code constant that council code checks where it acts. test_each_spec_field_is_read_by_council_code_through_the_spec
  enumerates the dataclass fields and runs each one's probe.
- test_no_numeric_limit_is_retyped_in_the_council_modules is the lint: orchestration/council*.py hold no number but 0 and
  1, and no module of domain/, deliberation/, decision/ or orchestration/council*.py but deliberation/spec.py states a
  released spec's output cap, time ceiling or active time, or a bound of spec.py, as a literal, but for INDEPENDENT.
- test_a_run_keeps_its_pinned_spec_after_a_new_version_is_registered releases a second version mid-meeting.
"""

from __future__ import annotations

import dataclasses
import json

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from backend.tests.council.code_support import INDEPENDENT, council_modules, limits, lint, numbers
from backend.tests.council.documented import pins
from backend.tests.council.meeting_support import (CLERK_SCRIPT, advanced, application, council_run_configuration, drain, on_v1, registry, scripts,  # noqa: F401
                                                   seed, start, steps)
from round_robin.database.models import Event, Run
from round_robin.deliberation import packets, spec as spec_module
from round_robin.deliberation.simulator import Script, Truth
from round_robin.deliberation.spec import CARDS, SPECS, Gates, ProtocolSpec, SpecSeat, Stage, card_sha256, registry_with, spec_document
from round_robin.domain.frame import DEFER
from round_robin.orchestration import council, council_steps, council_store
from round_robin.providers.scripted_council import CLERK

#: The probes of the opening's fields run variants of council-quick-v1, which has no other stage; those of the minutes' fields add
#: council-quick-v2's minutes stage to it (``with_clerk``).
pytestmark = pytest.mark.usefixtures("on_v1")
QUICK = SPECS["council-quick-v1"]


@pytest.fixture
def app(tmp_path):
    made = application(tmp_path)
    yield made
    made.state.session_factory.kw["bind"].dispose()


def body(**changes) -> dict:
    """council-quick-v1's document as a dict, renamed council-quick-v900, with ``changes`` (a stage key changes its stage)."""
    document = json.loads(QUICK.document)
    stage_keys = set(document["stages"][0])
    stage = {**document["stages"][0], **{key: value for key, value in changes.items() if key in stage_keys}}
    return {**document, "spec_id": "council-quick-v900", "stages": [stage], **{key: value for key, value in changes.items() if key not in stage_keys}}


def variant(**changes) -> ProtocolSpec:
    return ProtocolSpec(spec_document(body(**changes)))


def with_clerk(spec_id: str = "council-quick-v900", **changes) -> ProtocolSpec:
    """council-quick-v1's document under ``spec_id`` with council-quick-v2's minutes stage, ``changes`` made to that stage."""
    minutes = {**json.loads(SPECS["council-quick-v2"].document)["stages"][1], **changes}
    return ProtocolSpec(spec_document({**body(spec_id=spec_id), "stages": [*body()["stages"], minutes]}))


def forged(value, **changes):
    """``value`` with ``changes``, made without the constructor that would refuse them."""
    made = object.__new__(type(value))
    for item in dataclasses.fields(value):
        object.__setattr__(made, item.name, changes.get(item.name, getattr(value, item.name)))
    return made


def released(monkeypatch, spec: ProtocolSpec) -> None:
    if spec.spec_id not in SPECS:
        monkeypatch.setattr(spec_module, "SPECS", registry_with(SPECS, spec))


def meeting_under(app, monkeypatch, spec: ProtocolSpec, *, tops: str = "BBA", suffix: str = "one", clerk: Script = CLERK_SCRIPT):
    """A council meeting seeded with ``spec`` pinned and drained with scripted seats; its run, its steps and its requests."""
    released(monkeypatch, spec)
    factory = app.state.session_factory
    adapters = registry(scripts(tops), clerk=clerk)
    run_id = seed(factory, {**council_run_configuration(), **spec.pin}, suffix=suffix)
    drain(factory, adapters)
    with factory() as session:
        run = session.get(Run, run_id)
        events = list(session.scalars(select(Event.event_type).where(Event.run_id == run_id).order_by(Event.sequence)))
    sent = [request for adapter in adapters.values() for request in adapter.requests]
    return run, steps(factory, run_id), sent, events


# --- the probes ---------------------------------------------------------------------------------------------------------


def acts_effort(app, monkeypatch):
    _, _, sent, _ = meeting_under(app, monkeypatch, variant(effort="medium"))
    assert sent and {request.reasoning_effort for request in sent} == {"medium"}


def acts_output_cap(app, monkeypatch):
    _, _, sent, _ = meeting_under(app, monkeypatch, variant(max_output_tokens=12_345))
    assert sent and {request.max_output_tokens for request in sent} == {12_345}


def acts_ceiling(app, monkeypatch):
    _, _, sent, _ = meeting_under(app, monkeypatch, variant(ceiling_seconds=77))
    assert sent and {request.timeout_seconds for request in sent} == {77}


def acts_active_time(app, monkeypatch):
    # 120 s of active time, 20 s of them spent once the meeting is framed, leave 75 s after the receipt's 25 s margin: each
    # timeout is that, under the 100 s ceiling. The run's active clock is held still once its time spent is set
    # (orchestration/budget.py utcnow), so each claim reads exactly 20 s spent.
    from round_robin.database.models import utcnow
    from round_robin.orchestration import budget
    spec = variant(active_seconds=120, ceiling_seconds=100)
    released(monkeypatch, spec)
    factory = app.state.session_factory
    adapters = registry(scripts("BBA"))
    run_id = seed(factory, {**council_run_configuration(), **spec.pin})
    advanced(factory, run_id)
    now = utcnow()
    with factory.begin() as session:
        run = session.get(Run, run_id)
        run.active_seconds, run.active_started_at = 20, now
    monkeypatch.setattr(budget, "utcnow", lambda: now)
    drain(factory, adapters)
    assert sorted(request.timeout_seconds for adapter in adapters.values() for request in adapter.requests) == [75, 75, 75]


def acts_active_time_too_short(app, monkeypatch):
    # 80 s leave 55 s after the margin, under an opening's 60 s floor: no opening is sent, and the meeting has no quorum.
    run, openings, sent, _ = meeting_under(app, monkeypatch, variant(active_seconds=80, ceiling_seconds=80))
    assert sent == [] and {step.error_code for step in openings.values()} == {"deadline_infeasible"}
    assert (run.status, run.stop_reason) == ("failed", "insufficient_openings")


def acts_seats(app, monkeypatch):
    # One opening for each seat of the spec, two seats and five: seat i (from 0) sits on PROVIDERS[i % 3].
    seats = json.loads(QUICK.document)["seats"]
    run, openings, sent, _ = meeting_under(app, monkeypatch, variant(seats=seats[:2], calls=2), tops="BB")
    assert sorted(openings) == ["A", "B"] and len(sent) == 2 and run.status == "completed"
    five = variant(seats=[{**seats[0], "seat": letter} for letter in "ABCDE"], calls=5, spec_id="council-quick-v906")
    run, openings, sent, _ = meeting_under(app, monkeypatch, five, tops="BBABB", suffix="five")
    assert {letter: (step.provider, step.status) for letter, step in openings.items()} == {
        letter: (vendor, "succeeded") for letter, vendor in zip("ABCDE", ("openai", "anthropic", "google", "openai", "anthropic"))}
    assert sorted(request.role_slot for request in sent) == list("ABCDE") and run.status == "completed"


def acts_card(app, monkeypatch):
    card = packets.SeatCard("evidence", "evidence-v1", "Your seat tests what the numbers say.", 4)
    cards = {**CARDS, (card.lens, card.version): card}
    monkeypatch.setattr(spec_module, "CARDS", cards)
    monkeypatch.setattr(council_store, "CARDS", cards)
    seats = [{"seat": "A", "lens": "evidence", "lens_version": "evidence-v1", "card_sha256": card_sha256(card)}, *json.loads(QUICK.document)["seats"][1:]]
    _, _, sent, _ = meeting_under(app, monkeypatch, variant(seats=seats))
    by_seat = {request.role_slot: request for request in sent}
    assert by_seat["A"].card == card and "Your seat tests what the numbers say." in by_seat["A"].packet()["task"]
    assert by_seat["B"].card == packets.NEUTRAL


def acts_contract(app, monkeypatch):
    run, openings, sent, _ = meeting_under(app, monkeypatch, QUICK)
    assert {step.contract_version for step in openings.values()} == {QUICK.stage("opening").contract} == {request.contract for request in sent}


def acts_calls(app, monkeypatch):
    # The stage's calls bound the openings' calls: with the stage's calls already made, the worker sends none.
    released(monkeypatch, QUICK)
    factory = app.state.session_factory
    run_id = seed(factory, {**council_run_configuration(), **QUICK.pin})
    drain(factory, registry(scripts("BBA")))
    with factory() as session:
        run = session.get(Run, run_id)
        state = council_store.CouncilRunState.load(session, run)
        step = state.steps[0]
    with pytest.raises(council.BudgetDenied, match="^step_call_limit$"):
        council_steps.opening_request(state, run, step, margin=25, floor=60)


def pin_probe(app, monkeypatch):
    # An altered pin (here its hash) names no released spec: the run is refused before any call.
    factory = app.state.session_factory
    run_id = seed(factory, {**council_run_configuration(), **QUICK.pin, "spec_hash": "0" * 64})
    adapters = registry(scripts("BBA"))
    drain(factory, adapters)
    with factory() as session:
        run = session.get(Run, run_id)
    assert (run.status, run.stop_reason) == ("failed", "protocol_spec_incompatible")
    assert not [request for adapter in adapters.values() for request in adapter.requests]


def refused(**changes):
    def probe(app, monkeypatch):
        run, openings, sent, events = meeting_under(app, monkeypatch, variant(**changes))
        assert (run.status, run.stop_reason) == ("failed", "protocol_spec_unsupported") and openings == {} and sent == [] and events[-1] == "run.stopped"
    return probe


def acts_minutes(app, monkeypatch):
    # The clerk is asked once, under the minutes stage's own contract, effort, output cap and time ceiling.
    run, by, sent, _ = meeting_under(app, monkeypatch, with_clerk(effort="medium", max_output_tokens=4_321, ceiling_seconds=66))
    assert [(request.stage, request.contract, request.reasoning_effort, request.max_output_tokens, request.timeout_seconds) for request in sent if request.role_slot == CLERK] == [
        ("minutes", "rr_minutes_v1", "medium", 4_321, 66)]
    assert (by[CLERK].stage, by[CLERK].contract_version, by[CLERK].status, run.status, len(sent)) == ("minutes", "rr_minutes_v1", "succeeded", "completed", 4)
    # No spec holds a third stage yet (deliberation/spec.py STAGES): the executor refuses one all the same.
    assert council.refusal(forged(QUICK, stages=(QUICK.stages[0], forged(QUICK.stages[0], stage="exchange")))) == "the exchange stage"


def acts_repairs(app, monkeypatch):
    # A clerk's answer that is refused is asked for once more when the minutes stage states a repair, and not otherwise; an
    # opening's repair is refused.
    refused(repairs=1)(app, monkeypatch)
    overruling, asked = Script("wrong_pick", Truth((DEFER,)), pick="O1"), {}
    for repairs, spec_id in ((0, "council-quick-v907"), (1, "council-quick-v908")):
        run, _, sent, _ = meeting_under(app, monkeypatch, with_clerk(spec_id, repairs=repairs), suffix=f"repairs{repairs}", clerk=overruling)
        asked[repairs] = (sum(request.role_slot == CLERK for request in sent), run.status)
    assert asked == {0: (1, "completed"), 1: (2, "completed")}


def bound_rule(app, monkeypatch):
    # The decision must follow the pinned rule: a decision under another rule stops its run (quarantined).
    real = council.decide

    def other_rule(frame, board, **dates):
        return dataclasses.replace(real(frame, board, **dates), rule_version="board-decision-v9")

    monkeypatch.setattr(council, "decide", other_rule)
    run, _, _, events = meeting_under(app, monkeypatch, QUICK)
    assert run.stop_reason == "report_publication_blocked" and "run.report_publication_blocked" in events
    from round_robin.deliberation.decide import RULE_VERSION
    assert QUICK.decision_rule == RULE_VERSION


def bound_quorum(app, monkeypatch):
    # The decision must follow the pinned quorum: a one-voter decision forged as a consensus, and a three-voter decision
    # forged as insufficient_openings, each stop their run (quarantined). Each forged decision passes the decisions table's
    # checks (a recommendation and an agreement exactly for a consensus or a majority), so it is the quorum that refuses it.
    real = council.decide
    factory = app.state.session_factory
    found = {}
    for suffix, faults, (status, recommended, agreement) in (("one", {"A": "refusal", "B": "refusal"}, ("consensus", "O1", "1-0")),
                                                              ("all", {}, ("insufficient_openings", None, None))):
        def forging(frame, board, **dates):
            return dataclasses.replace(real(frame, board, **dates), status=status, recommended=recommended, agreement=agreement)

        monkeypatch.setattr(council, "decide", forging)
        run_id = seed(factory, council_run_configuration(), suffix=suffix)
        drain(factory, registry(scripts("BBA"), faults=faults))
        monkeypatch.setattr(council, "decide", real)
        with factory() as session:
            # The quarantine's event names the error that refused the decision (orchestration/controller.py quarantine_run).
            blocked = session.scalar(select(Event.payload).where(Event.run_id == run_id, Event.event_type == "run.report_publication_blocked"))
            found[suffix] = (session.get(Run, run_id).stop_reason, blocked["error_type"])
    assert found == {"one": ("report_publication_blocked", "CouncilStateError"), "all": ("report_publication_blocked", "CouncilStateError")}
    from round_robin.deliberation.vote import QUORUM
    assert QUICK.gates.quorum == QUORUM == 2


def bound_contract_hash(app, monkeypatch):
    monkeypatch.setattr(council_steps, "schema_bytes", lambda name: b"{}")
    run, openings, sent, _ = meeting_under(app, monkeypatch, QUICK)
    assert sent == [] and run.stop_reason == "invalid_frozen_inputs"


def bound_card_hash(app, monkeypatch):
    changed = packets.SeatCard("neutral", "neutral-v1", "Another text under the neutral card's name.", 6)
    monkeypatch.setattr(council_store, "CARDS", {("neutral", "neutral-v1"): changed})
    run, openings, sent, _ = meeting_under(app, monkeypatch, QUICK)
    assert sent == [] and run.stop_reason == "report_publication_blocked"


def bound_depth(app, monkeypatch):
    # The spec type takes only quick, and the executor runs a quick spec; refusal() reads the depth it is given.
    assert spec_module.DEPTHS == ("quick",) and council.refusal(QUICK) is None
    with pytest.raises(spec_module.SpecError):
        variant(depth="standard")
    assert council.refusal(forged(QUICK, depth="standard")) == "the standard depth"


#: Each field, by its dataclass and name, with how council code reads it and the probe that shows it.
FIELDS = {
    ("ProtocolSpec", "document"): ("pinned and verified: pinned_spec and record_spec read the spec from it", pin_probe),
    ("ProtocolSpec", "spec_id"): ("pinned and verified", pin_probe),
    ("ProtocolSpec", "protocol_version"): ("pinned and verified", pin_probe),
    ("ProtocolSpec", "spec_hash"): ("pinned and verified", pin_probe),
    ("ProtocolSpec", "depth"): ("refused unless quick (council.refusal)", bound_depth),
    ("ProtocolSpec", "decision_rule"): ("bound to RULE_VERSION; the executor checks the decision follows it", bound_rule),
    ("ProtocolSpec", "seats"): ("acted on: one opening per seat", acts_seats),
    ("ProtocolSpec", "gates"): ("its fields below", bound_quorum),
    ("ProtocolSpec", "stages"): ("acted on: the openings, then the clerk's minutes; its fields below", acts_minutes),
    ("ProtocolSpec", "active_seconds"): ("acted on: each opening's timeout", acts_active_time),
    ("SpecSeat", "seat"): ("acted on: the step's role slot", acts_seats),
    ("SpecSeat", "lens"): ("acted on: the card sent", acts_card),
    ("SpecSeat", "lens_version"): ("acted on: the card sent", acts_card),
    ("SpecSeat", "card_sha256"): ("bound to the card's hash; the state checks it", bound_card_hash),
    ("Gates", "quorum"): ("bound to vote.QUORUM; the executor checks the decision follows it", bound_quorum),
    ("Gates", "owner_pauses"): ("refused above 0", refused(gates={"quorum": 2, "owner_pauses": 1})),
    ("Stage", "stage"): ("acted on: each step's stage; refused but for the opening and the minutes", acts_minutes),
    ("Stage", "contract"): ("acted on: the steps' contract and the one the worker salvages", acts_contract),
    ("Stage", "contract_sha256"): ("bound to the schema's hash; the worker checks it", bound_contract_hash),
    ("Stage", "calls"): ("acted on: the openings' call budget", acts_calls),
    ("Stage", "effort"): ("acted on: each request's effort", acts_effort),
    ("Stage", "max_output_tokens"): ("acted on: each request's cap; refused above the worker's", acts_output_cap),
    ("Stage", "ceiling_seconds"): ("acted on: each request's timeout; refused above the worker's", acts_ceiling),
    ("Stage", "repairs"): ("acted on at the minutes; refused above 0 at the opening", acts_repairs),
    ("Stage", "failovers"): ("refused above 0", refused(failovers=1)),
}
EXTRA_PROBES = (acts_active_time_too_short, refused(max_output_tokens=30_000), refused(ceiling_seconds=241))


def test_the_field_table_names_each_field_of_the_spec_and_its_parts():
    named = {(kind.__name__, item.name) for kind in (ProtocolSpec, SpecSeat, Gates, Stage) for item in dataclasses.fields(kind)}
    assert named == set(FIELDS)


@pins("frame-refused", "refusal-depth", "refusal-stage", "load-refuses-pin", "seat-plans-card", "request", "request-timeout", "request-contract",
      "request-calls", "adr-request-limits", "adr-request-timeout", "adr-decision-follows-spec", "adr-quorum", "doc-adr0012-read", "doc-operations-protocol-runs", "doc-operations-effort")
@pytest.mark.parametrize("field", sorted(FIELDS), ids=lambda key: ".".join(key))
def test_each_spec_field_is_read_by_council_code_through_the_spec(app, monkeypatch, field):
    FIELDS[field][1](app, monkeypatch)


@pins("skipped-stages", "request-floor", "refusal-cap", "refusal-ceiling", "adr-send-floor")
@pytest.mark.parametrize("probe", EXTRA_PROBES, ids=lambda probe: getattr(probe, "__name__", "refused"))
def test_the_active_time_and_the_worker_limits_bound_each_opening(app, monkeypatch, probe):
    probe(app, monkeypatch)


# --- the lint -----------------------------------------------------------------------------------------------------------


def test_no_numeric_limit_is_retyped_in_the_council_modules():
    modules = council_modules()
    assert {"orchestration/council.py", "orchestration/council_store.py", "orchestration/council_steps.py", "deliberation/spec.py"} <= set(modules)
    assert lint(modules) == []
    for name, value in INDEPENDENT:
        assert value in limits() and any(found == value for _, found in numbers(modules[name])), (name, value)


def test_the_lint_finds_a_restated_limit_and_a_number_in_a_council_module(tmp_path):
    council_module = tmp_path / "council_x.py"
    council_module.write_text("TIMEOUT = 240\nHALF = 0.5\n", encoding="utf-8")
    other = tmp_path / "other.py"
    other.write_text("CAP = 16_000\nACTIVE = 300\nFINE = 17\n", encoding="utf-8")
    found = lint({"orchestration/council_x.py": council_module, "deliberation/other.py": other})
    assert found == ["orchestration/council_x.py:1: 240 in a council module", "orchestration/council_x.py:2: 0.5 in a council module",
                     "deliberation/other.py:1: 16000 restates a spec limit", "deliberation/other.py:2: 300 restates a spec limit"]


# --- a new version mid-meeting --------------------------------------------------------------------------------------------


def test_a_run_keeps_its_pinned_spec_after_a_new_version_is_registered(app, monkeypatch):
    factory = app.state.session_factory
    with TestClient(app) as client:
        first = start(client)
        newer = ProtocolSpec(spec_document({**json.loads(QUICK.document), "spec_id": "council-quick-v909",
                                            "stages": [{**json.loads(QUICK.document)["stages"][0], "effort": "medium"}]}))
        monkeypatch.setattr(spec_module, "SPECS", registry_with(SPECS, newer))
        monkeypatch.setattr(spec_module, "CURRENT_SPECS", {"quick": newer.spec_id})
        adapters = registry(scripts("BBA"))
        drain(factory, adapters)
        second = start(client)
        drain(factory, adapters)
    efforts = {}
    for adapter in adapters.values():
        for request in adapter.requests:
            efforts.setdefault(request.run_id, set()).add(request.reasoning_effort)
    assert efforts == {first["id"]: {"low"}, second["id"]: {"medium"}}
    with factory() as session:
        assert session.get(Run, first["id"]).configuration["spec_id"] == QUICK.spec_id
        assert session.get(Run, second["id"]).configuration["spec_id"] == newer.spec_id
        assert {session.get(Run, run_id).status for run_id in (first["id"], second["id"])} == {"completed"}
