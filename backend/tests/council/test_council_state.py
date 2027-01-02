"""A council run's state is typed (rd-7-quick-executor acceptance 6; complexity-metrics-7).

- test_council_code_reads_a_runs_configuration_only_through_council_run_state: no module of domain/, deliberation/,
  decision/ or orchestration/council*.py names a ``configuration`` attribute, or holds the text constant
  "configuration", outside the class CouncilRunState of orchestration/council_store.py, and the scan finds each written
  anywhere else.
- test_a_council_meeting_adds_only_its_pin_to_the_configuration_and_keeps_its_state_in_typed_tables: preflight adds the
  spec's pin to the legacy configuration (and names the protocol), the meeting changes nothing in it from Start to its
  end on each of the four paths it runs (it completes, one seat fails, two fail, none answers), and its frame, seats,
  steps, cells, positions, quotes, decision and spec are rows.
- test_the_shared_fences_record_their_flags_for_a_council_run and
  test_the_fence_of_unreadable_saved_state_records_its_flag_for_a_council_run: the legacy fences that a council run
  shares write their flags to its configuration: the quarantine, a clock regression at a receipt and the fence of saved
  state that cannot be read.
- test_each_exact_type_check_refuses_an_instance_of_a_subclass: each check of the item's code that a value is of exactly
  a type refuses an instance of a subclass built from a valid value.
"""

from __future__ import annotations

from decimal import Decimal

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select

from backend.tests.council.code_support import HOLDER, ROOT, configuration_uses, council_modules
from backend.tests.council.documented import pins
from backend.tests.council.meeting_support import (advanced, application, council_run_configuration, drain, legacy_run_configuration, registry, scripts, seed,
                                                   start, steps)
from round_robin.database.council_models import (CouncilCell, CouncilDecision, CouncilFrame, CouncilFrameCriterion, CouncilFrameOption, CouncilPosition,
                                                 CouncilQuote, CouncilSeat, ProtocolSpecRow)
from round_robin.database.models import ReportVersion, Run, Step
from round_robin.deliberation.spec import PIN_KEYS, current_spec
from round_robin.orchestration import council

@pins("one-reader", "adr-one-reader", "adr-no-writer", "doc-operations-effort")
def test_council_code_reads_a_runs_configuration_only_through_council_run_state():
    modules = council_modules()
    assert {"orchestration/council.py", "orchestration/council_store.py", "orchestration/council_steps.py", "domain/frame.py", "deliberation/decide.py"} <= set(modules)
    assert [use for name, path in modules.items() for use in configuration_uses(name, path.read_text(encoding="utf-8"))] == []
    holder = (ROOT / HOLDER[0]).read_text(encoding="utf-8")
    # The holder itself reads the configuration: the same text read as another module's is flagged.
    assert configuration_uses("orchestration/council.py", holder) != []


@pins("one-reader", "adr-one-reader")
@pytest.mark.parametrize("name, source", [
    ("orchestration/council.py", "def advance(session, run):\n    return run.configuration.get('limits')\n"),
    ("orchestration/council_store.py", "class Other:\n    def read(self, run):\n        run.configuration = {}\n"),
    ("deliberation/decide.py", "VALUE = getattr(object(), 'x', None) or object().configuration\n"),
    ("domain/frame.py", "def f(run):\n    del run.configuration['a']\n"),
    ("orchestration/council_steps.py", "def f(run):\n    return getattr(run, 'configuration')\n"),
    ("orchestration/council.py", "from operator import attrgetter\nREAD = attrgetter('configuration')\n"),
    ("orchestration/council_store.py", "def f(run):\n    return vars(run)['configuration']\n"),
])
def test_the_scan_finds_a_configuration_access_outside_council_run_state(name, source):
    assert configuration_uses(name, source) != []


@pins("one-reader", "adr-one-reader")
def test_the_scan_takes_the_one_holder_class():
    source = "class CouncilRunState:\n    def load(self, run):\n        return run.configuration, getattr(run, 'configuration')\n"
    assert configuration_uses("orchestration/council_store.py", source) == []
    assert configuration_uses("orchestration/council.py", source) == ["orchestration/council.py:3", "orchestration/council.py:3"]
    assert configuration_uses("orchestration/council.py", "TEXT = 'the configuration'\nNAME = b'configuration'\n") == []


# --- the configuration and the tables of a meeting -----------------------------------------------------------------------


@pytest.fixture
def app(tmp_path):
    made = application(tmp_path)
    yield made
    made.state.session_factory.kw["bind"].dispose()


def configurations(factory, run_id):
    with factory() as session:
        return session.get(Run, run_id).configuration


PATHS = {"completed": {}, "one seat failing": {"C": "refusal"}, "two seats failing": {"A": "refusal", "B": "refusal"},
         "no seat answering": {"A": "refusal", "B": "refusal", "C": "refusal"}}


@pins("fail-opening-configuration", "adr-no-writer", "doc-operations-tables", "doc-adr0028")
@pytest.mark.parametrize("path", sorted(PATHS))
def test_a_council_meeting_adds_only_its_pin_to_the_configuration_and_keeps_its_state_in_typed_tables(app, path):
    factory = app.state.session_factory
    with TestClient(app) as client:
        run = start(client)
        at_start = configurations(factory, run["id"])
        drain(factory, registry(scripts("BBA"), faults=PATHS[path]))
    spec = current_spec("quick")
    legacy = legacy_run_configuration()
    assert set(at_start) == set(legacy) | set(PIN_KEYS) | {"input_manifest", "reuse_manifest"}
    assert {key: at_start[key] for key in PIN_KEYS} == spec.pin and at_start["protocol"] == spec.protocol_version
    assert configurations(factory, run["id"]) == at_start
    with factory() as session:
        saved = session.get(Run, run["id"])
        assert saved.status in council.TERMINAL
        counts = {model.__tablename__: session.scalar(select(func.count()).select_from(model).where(model.run_id == run["id"]))
                  for model in (CouncilFrame, CouncilFrameOption, CouncilFrameCriterion, CouncilSeat, CouncilCell, CouncilPosition, CouncilQuote, CouncilDecision)}
        answered = 3 - len(PATHS[path])
        assert counts["frames"] == 1 and counts["frame_options"] == 3 and counts["frame_criteria"] == 5 and counts["seats"] == 3
        assert counts["cells"] == 15 * answered and counts["positions"] == 4 * answered and counts["decisions"] == 1
        assert session.get(ProtocolSpecRow, spec.spec_id).spec_hash == spec.spec_hash
        # Three openings and, when two advisers or more voted, the clerk's step: each with its contract and its packet's hash.
        kept = list(session.scalars(select(Step).where(Step.run_id == run["id"])))
        assert sorted(step.contract_version for step in kept) == ["rr_minutes_v1"] * (answered >= 2) + ["rr_opening_v1"] * 3
        assert all(len(step.packet_sha256) == 64 for step in kept)


FLAGS = ("report_publication_blocked", "saved_state_unavailable", "active_clock_invalid")


def flags(factory, run_id) -> tuple:
    with factory() as session:
        run = session.get(Run, run_id)
        return run.status, run.stop_reason, {key: value for key, value in run.configuration.items() if key in FLAGS}


@pins("fences-flags", "adr-state-fences")
def test_the_shared_fences_record_their_flags_for_a_council_run(app, monkeypatch):
    from datetime import timedelta
    from round_robin.database.models import utcnow
    from round_robin.worker.tasks import execute_step
    factory = app.state.session_factory
    found = {}
    # The quarantine (orchestration/controller.py quarantine_run): an error in decide stops the run.
    quarantined = seed(factory, council_run_configuration(), suffix="quarantined")

    def broken(*arguments, **keywords):
        raise RuntimeError("decide broke")

    monkeypatch.setattr(council, "decide", broken)
    drain(factory, registry(scripts("BBA")))
    monkeypatch.undo()
    found["quarantine"] = flags(factory, quarantined)
    # A clock regression at a receipt: the run's clock starts an hour ahead while seat A's call is out.
    regressed = seed(factory, council_run_configuration(), suffix="regressed")
    advanced(factory, regressed)
    adapters = registry(scripts("BBA"))
    real = adapters["openai"].generate

    def regressing(request):
        with factory.begin() as session:
            session.get(Run, regressed).active_started_at = utcnow() + timedelta(hours=1)
        return real(request)

    adapters["openai"].generate = regressing
    execute_step(steps(factory, regressed)["A"].id, session_factory=factory, adapter_registry=adapters)
    found["clock"] = flags(factory, regressed)
    assert found == {"quarantine": ("failed", "report_publication_blocked", {"report_publication_blocked": True}),
                     "clock": ("failed", "clock_regression", {"active_clock_invalid": True})}


@pins("fences-flags", "adr-state-fences")
def test_the_fence_of_unreadable_saved_state_records_its_flag_for_a_council_run(app):
    # An opening's saved result that does not decode (meeting_support.py unreadable_json, on either database).
    from sqlalchemy import text
    from backend.tests.council.meeting_support import unreadable_json
    from round_robin.orchestration.admission import lock_work_run
    from round_robin.orchestration.controller import advance_run, isolate_transition
    from round_robin.worker.tasks import execute_step
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    advanced(factory, run_id)
    execute_step(steps(factory, run_id)["A"].id, session_factory=factory, adapter_registry=registry(scripts("BBA")))
    value, parameters = unreadable_json(factory)
    with factory.begin() as session:
        session.execute(text(f"UPDATE steps SET result_json = {value} WHERE run_id = :run AND role_slot_id = 'A'"), {"run": run_id, **parameters})
    with factory() as session, session.begin():
        outcome = isolate_transition(session, lock_work_run(session, run_id), advance_run, where="test")
    assert (outcome, flags(factory, run_id)) == ("fenced", ("failed", "saved_state_integrity_failed", {"saved_state_unavailable": True}))


# --- each exact-type check, against an instance of a subclass (rd-7 round 6) --------------------------------------------


class _Str(str):
    pass


class _Dict(dict):
    pass


class _List(list):
    pass


class _Tuple(tuple):
    pass


def subclassed(value: object) -> object:
    """An instance of a new subclass of ``value``'s type holding ``value``'s attributes, made without its constructor."""
    made = object.__new__(type(f"Sub{type(value).__name__}", (type(value),), {}))
    for name, item in vars(value).items():
        object.__setattr__(made, name, item)
    return made


def refusal_of(call) -> str:
    """The name of the error ``call()`` raises, or its value's repr when it returns."""
    try:
        return repr(call())
    except Exception as error:  # noqa: BLE001 - the table records each call's error
        return type(error).__name__


@pins("refusal-type", "next-action-type", "board-type", "checked-row-refuses", "is-council", "seat-plan-exact", "frame-rows-type", "seat-plans-model",
      "run-state-type", "simulated-run-type", "seat-plans-type", "seat-lookup", "request-type", "kept-type", "kept-empty", "council-validity-exact",
      "council-reader-contributions", "council-configuration-refused", "configuration-for-refused", "clerk-vendor-type", "kept-minutes-type",
      "minutes-request-type")
def test_each_exact_type_check_refuses_an_instance_of_a_subclass(app):
    """Each check of the item's code that a value is of exactly a type (``type(x) is T`` or ``is not T``), given an
    instance of a subclass of T built from a valid value, refuses it as its docstring states. (checked_row's own subclass
    is a mapped class of a registry of this test's own, so the application's mapping is left as it is.)"""
    from dataclasses import replace
    from sqlalchemy import String
    from sqlalchemy.orm import DeclarativeBase, mapped_column
    from backend.tests.council.meeting_support import copied, frame_and_pack, sealed
    from round_robin.api import events, preflight
    from round_robin.configuration import Settings
    from round_robin.decision.record import DecisionRecord
    from round_robin.deliberation.decide import decide
    from round_robin.deliberation.minutes import clerk_packet
    from round_robin.deliberation.packets import NEUTRAL
    from round_robin.deliberation.simulator import ScriptedSeat
    from round_robin.deliberation.spec import SpecError
    from round_robin.domain.capacity import SIMULATED
    from round_robin.orchestration import council_steps, council_store
    from round_robin.orchestration.council_store import CouncilRunState, SeatPlan
    from round_robin.providers.base import PROVIDERS, ProviderResult
    from round_robin.providers.scripted_council import CouncilRequest
    from round_robin.reports.read_adapters import read_council_report

    class Base(DeclarativeBase):
        pass

    class Row(Base):
        __tablename__ = "rows"
        id = mapped_column(String(8), primary_key=True)

    class SubRow(Row):
        pass

    factory = app.state.session_factory
    QUICK = current_spec("quick")
    run_id = seed(factory, council_run_configuration())
    drain(factory, registry(scripts("BBA")))
    frame, pack = frame_and_pack()
    text = ScriptedSeat("A", scripts("BBA")["A"], 0).opening(frame, pack, NEUTRAL)
    found = {}
    with factory() as session:
        run = session.get(Run, run_id)
        state = CouncilRunState.load(session, run)
        step = session.scalar(select(Step).where(Step.run_id == run_id, Step.role_slot_id == "A"))
        request = CouncilRequest(run_id, step.id, "opening", "A", state.frame, state.pack, 16000, 60, card=NEUTRAL)
        record = council.stored_record(session, state)
        decision = decide(state.frame, council.compile_board(session, state), valuation_date=state.valuation_date)
        clerks = CouncilRequest(run_id, "step_x", "minutes", "clerk", state.frame, state.pack, 8000, 60, decision=decision, clerk_packet=clerk_packet(state.frame, record))
        minutes = ProviderResult(None, Decimal("0"), {}, True, "openai", "m", None, copied(clerks))
        result = ProviderResult(None, Decimal("0"), {}, True, "openai", "m", None, text)
        configuration, seat = run.configuration, state.seats[0]
        content = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id)).content
        named = content["computed_from_step_ids"]
        calls = {
            "council.refusal": lambda: council.refusal(subclassed(QUICK)),
            "council.next_action": lambda: council.next_action(subclassed(state)),
            "council.compile_board": lambda: council.compile_board(session, subclassed(state)),
            "council_store.checked_row": lambda: council_store.checked_row(SubRow(id="x"), Row),
            "council_store.is_council": lambda: council_store.is_council(_Dict(configuration)),
            "SeatPlan letter": lambda: SeatPlan(_Str("A"), NEUTRAL, "openai", "m", SIMULATED),
            "SeatPlan card": lambda: SeatPlan("A", subclassed(NEUTRAL), "openai", "m", SIMULATED),
            "SeatPlan vendor": lambda: SeatPlan("A", NEUTRAL, _Str("openai"), "m", SIMULATED),
            "SeatPlan capacity": lambda: SeatPlan("A", NEUTRAL, "openai", "m", subclassed(SIMULATED)),
            "council_store.frame_rows": lambda: council_store.frame_rows(_Str(run_id), state.frame),
            "seat_plans models": lambda: CouncilRunState.seat_plans(QUICK, {**configuration, "models": _Dict(configuration["models"])}),
            "CouncilRunState field": lambda: replace(state, run_id=_Str(run_id)),
            "CouncilRunState steps": lambda: replace(state, steps=_Tuple(state.steps)),
            "CouncilRunState seat": lambda: replace(state, seats=(subclassed(seat), *state.seats[1:])),
            "simulated_run": lambda: CouncilRunState.simulated_run(Run(id="run_x", configuration=_Dict(configuration))),
            "seat_plans spec": lambda: CouncilRunState.seat_plans(subclassed(QUICK), configuration),
            "seat_plans configuration": lambda: CouncilRunState.seat_plans(QUICK, _Dict(configuration)),
            "CouncilRunState.seat": lambda: state.seat(_Str("A")),
            "council_steps.opening_request": lambda: council_steps.opening_request(subclassed(state), run, step, margin=1, floor=1),
            "CouncilRunState minutes": lambda: replace(state, minutes=_Tuple(state.minutes)),
            "council_store.clerk_vendor": lambda: council_store.clerk_vendor(subclassed(state)),
            "council_steps.minutes_request": lambda: council_steps.minutes_request(session, subclassed(state), run, step, margin=1, floor=1),
            "DecisionRecord": lambda: DecisionRecord(_Str(record.document)),
            "clerk_packet record": lambda: clerk_packet(state.frame, subclassed(record)),
            "clerk_packet repair": lambda: clerk_packet(state.frame, record, _Str("")),
            "CouncilRequest clerk_packet": lambda: replace(clerks, clerk_packet=subclassed(clerks.clerk_packet)),
            "an opening with a clerk's packet": lambda: replace(request, clerk_packet=clerks.clerk_packet),
            "kept_minutes request": lambda: council_steps.kept_minutes(subclassed(clerks), minutes),
            "kept_minutes without a packet": lambda: council_steps.kept_minutes(replace(clerks, clerk_packet=None), minutes),
            "kept_minutes result": lambda: council_steps.kept_minutes(clerks, subclassed(minutes)),
            # A str subclass holding valid minutes is salvaged as empty text: no minutes are kept.
            "kept_minutes raw_text": lambda: council_steps.kept_minutes(clerks, replace(minutes, raw_text=_Str(minutes.raw_text)))[0],
            "kept_opening request": lambda: council_steps.kept_opening(subclassed(request), result),
            "kept_opening result": lambda: council_steps.kept_opening(request, subclassed(result)),
            # A str subclass holding a valid opening is salvaged as empty text: no opening is kept.
            "kept_opening raw_text": lambda: council_steps.kept_opening(request, replace(result, raw_text=_Str(text)))[0],
            "council_validity content": lambda: events.council_validity(_Dict(content)),
            "council_validity decision": lambda: events.council_validity({**content, "decision": _Dict(content["decision"])}),
            "council_validity readiness": lambda: events.council_validity({**content, "decision": {**content["decision"], "readiness": _Str("conditional")}}),
            "council_validity zone": lambda: events.council_validity({**content, "valuation_timezone": _Str(content["valuation_timezone"])}),
            "council_validity expiry": lambda: events.council_validity({**content, "decision": {**content["decision"],
                                                                                              "decision_valid_through": _Str(content["decision"]["decision_valid_through"])}}),
            "preflight.council_configuration": lambda: preflight.council_configuration(Settings(), _Str("simulated"), "quick"),
            "configuration_for mode": lambda: preflight.configuration_for(Settings(), _Str("simulated"), None, None),
            "configuration_for protocol": lambda: preflight.configuration_for(Settings(), "simulated", _Str("council-v1"), "quick"),
        }
        found = {name: refusal_of(call) for name, call in calls.items()}
        # The reader's named list, and its first and its last item, each of a subclass: sealed in this session, so that the
        # content read is the one written (stored JSON gives back plain lists and text).
        for version, (name, value) in enumerate((("read_council_report list", _List(named)), ("read_council_report first item", [_Str(named[0]), *named[1:]]),
                                                 ("read_council_report last item", [*named[:-1], _Str(named[-1])])), 2):
            row = sealed(session, run_id, version, {"computed_from_step_ids": value})
            found[name] = refusal_of(lambda: read_council_report(session, row))
        unchanged = sealed(session, run_id, 5)
        found["read_council_report as published"] = refusal_of(lambda: read_council_report(session, unchanged)["computed_from_step_ids"] == named)
        session.rollback()
    refused = "CouncilStateError"
    assert found == {"council.refusal": refused, "council.next_action": refused, "council.compile_board": refused, "council_store.checked_row": refused,
                     "council_store.is_council": "False", "SeatPlan letter": refused, "SeatPlan card": refused, "SeatPlan vendor": refused,
                     "SeatPlan capacity": refused, "council_store.frame_rows": refused, "seat_plans models": refused, "CouncilRunState field": refused, "CouncilRunState steps": refused,
                     "CouncilRunState seat": refused, "simulated_run": refused, "seat_plans spec": refused, "seat_plans configuration": refused,
                     "CouncilRunState minutes": refused, "council_store.clerk_vendor": refused, "council_steps.minutes_request": refused, "DecisionRecord": "InvalidRecord",
                     "clerk_packet record": "ContractError", "clerk_packet repair": "ContractError", "CouncilRequest clerk_packet": "ProviderFailure",
                     "an opening with a clerk's packet": "ProviderFailure", "kept_minutes request": refused, "kept_minutes without a packet": refused,
                     "kept_minutes result": refused, "kept_minutes raw_text": "None",
                     "CouncilRunState.seat": refused, "council_steps.opening_request": refused, "kept_opening request": refused,
                     "kept_opening result": refused, "kept_opening raw_text": "None", "council_validity content": "(None, None, None)",
                     "council_validity decision": "(None, None, None)", "council_validity readiness": "(None, None, None)",
                     "council_validity zone": "(None, None, None)", "council_validity expiry": "(None, None, None)",
                     "preflight.council_configuration": "SpecError", "configuration_for mode": "SpecError", "configuration_for protocol": "SpecError",
                     "read_council_report list": "UnreadableReport", "read_council_report first item": "UnreadableReport",
                     "read_council_report last item": "UnreadableReport", "read_council_report as published": "True"}
    # The same values of exactly their types are taken: the subclass is what each check refuses.
    with factory() as session:
        run = session.get(Run, run_id)
        state = CouncilRunState.load(session, run)
        assert council.refusal(QUICK) is None and council.next_action(state) == "publish" and council_store.is_council(run.configuration)
        assert council_steps.kept_opening(CouncilRequest(run_id, "step_x", "opening", "A", state.frame, state.pack, 16000, 60, card=NEUTRAL),
                                          ProviderResult(None, Decimal("0"), {}, True, "openai", "m", None, text))[0] is not None
        assert council_store.checked_row(Row(id="x"), Row).id == "x" and SpecError is not None
        assert council_steps.kept_minutes(clerks, minutes)[0]["record_sha256"] == DecisionRecord(record.document).record_sha256 == record.record_sha256
        assert council_store.clerk_vendor(state) in PROVIDERS
