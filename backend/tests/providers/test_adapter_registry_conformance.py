"""The worker's adapter-registry conformance check (adapter_conformance.py) on the scripted council adapter
(providers/scripted_council.py), on the legacy simulated adapter, and on adapters broken one way each, which it must
report; the scripted council adapter's failures for seats it cannot answer with; and the scripted council adapter in a
real worker's registry (worker/tasks.py execute_step). Tests here mark with ``pins`` behaviours of
backend/tests/council/test_simulator.py BEHAVIOURS that they check."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from evals import driver
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Run, Step
from round_robin.deliberation.minutes import ClerkPacket
from round_robin.deliberation.packets import NEUTRAL, opening_packet
from round_robin.deliberation.salvage import salvage
from round_robin.deliberation.schemas import MINUTES, OPENING
from round_robin.deliberation.scripts import SimulatorError, minutes_scope
from round_robin.deliberation.simulator import PERSONAS, Script, ScriptedSeat
from round_robin.fixtures import sample_brief
from round_robin.providers.base import PROVIDERS, REASONING_EFFORTS, ProviderFailure, ProviderRequest, ProviderResult, validate_output
from round_robin.providers.scripted_council import CLERK, FAULTS, LABEL, STAGES, CouncilRequest, ScriptedCouncilProvider
from round_robin.providers.simulated import SimulatedProvider
from round_robin.schemas.briefs import DraftBrief

from backend.tests.council import meeting_support
from backend.tests.council.documented import pins
from backend.tests.council.record_support import clerk_request, golden_records
from backend.tests.council.simulator_support import (GOLDEN_MEETINGS, NUMBERS, KeyMapping, Text, golden_decision, hostile_values, misfit_scripts,
                                                     persona_scripts, subclassed_decisions)
from backend.tests.providers.adapter_conformance import problems


def council_request(stage: str = "opening", slot: str = "A", meeting: int = 1, **changes) -> CouncilRequest:
    case, frame, pack = GOLDEN_MEETINGS[meeting]
    decision = golden_decision(case, frame, pack) if stage == "minutes" else None
    fields = {"run_id": "run_council", "step_id": f"step_{stage}_{slot}", "stage": stage, "role_slot": slot if stage == "opening" else CLERK,
              "frame": frame, "pack": pack, "max_output_tokens": 16_000, "timeout_seconds": 240.0, "decision": decision}
    return CouncilRequest(**{**fields, **changes})


def answered(request: CouncilRequest):
    """A council answer meets its contract when salvage keeps it as usable against the request's scope."""
    def check(result: ProviderResult) -> list[str]:
        if type(result.raw_text) is not str:
            return ["the answer is not text"]
        return [] if salvage(request.contract, request.scope, result.raw_text).usable else ["salvage does not keep the answer as usable"]
    return check


def adapter(provider: str = "openai", meeting: int = 1, **changes) -> ScriptedCouncilProvider:
    case, frame, pack = GOLDEN_MEETINGS[meeting]
    scripts = persona_scripts(case, frame, pack)
    seats = {letter: ScriptedSeat(letter, scripts[persona], 3) for letter, persona in zip("ABCDE", ("oracle", "wrong_pick", "natural_length",
                                                                                                    "stray_fields", "injection_follower"))}
    return ScriptedCouncilProvider(provider, **{"seats": seats, "clerk": ScriptedSeat("A", scripts["oracle"], 3), **changes})


@pins("adapter-members", "adapter-answers", "adapter-generate")
def test_the_scripted_council_adapter_meets_the_workers_registry_contract_for_every_persona_stage_and_provider():
    failures = []
    for meeting in (0, 1, 12, 37):
        case, frame, pack = GOLDEN_MEETINGS[meeting]
        for persona, script in persona_scripts(case, frame, pack).items():
            for provider in PROVIDERS:
                registry = ScriptedCouncilProvider(provider, {"B": ScriptedSeat("B", script, 1)}, ScriptedSeat("D", script, 1))
                for request in (council_request("opening", "B", meeting), council_request("minutes", meeting=meeting)):
                    failures += [(case.id, persona, provider, request.stage, problem) for problem in problems(registry, request, answered(request))]
    assert failures == []


@pins("adapter-answers", "adapter-result", "adapter-unvalidated", "adapter-label", "adapter-bound", "adapter-scope", "request-scope", "request-packet", "request-stage-contracts", "request-clerk", "adapter-generate")
def test_its_results_are_simulated_free_and_labelled_and_carry_the_seats_answer_unvalidated():
    registry, request = adapter(), council_request("opening", "D")
    result = registry.generate(request)
    case, frame, pack = GOLDEN_MEETINGS[1]
    assert result.raw_text == registry.seats["D"].opening(frame, pack) and result.output is None
    assert (result.simulated, result.cost_usd, result.usage, result.actual_provider, result.actual_model) == (
        True, Decimal("0"), {"input_tokens": 0, "output_tokens": 0}, "openai", "scripted-council-openai-v1")
    assert registry.label == LABEL == "simulated advisers" and registry.conservative_bound(request) == Decimal("0") and registry.calls == 1
    # The stray fields stay in the answer; salvage (deliberation/salvage.py) drops them.
    assert '"reasoning"' in result.raw_text and {item.rule for item in salvage(request.contract, request.scope, result.raw_text).actions} == {"stray_field"}
    assert request.packet() == opening_packet(frame, pack, NEUTRAL).view() and request.contract == STAGES["opening"]
    minutes = council_request("minutes")
    assert minutes.packet() == {"stage": "minutes", "contract": "rr_minutes_v1", "rule_version": minutes.decision.rule_version,
                                "status": minutes.decision.status, "recommended": minutes.decision.recommended}
    # The scope salvage checks an answer against, and the stages with their contracts.
    assert request.scope == opening_packet(frame, pack, NEUTRAL).scope and minutes.scope == minutes_scope(frame, pack, minutes.decision)
    assert STAGES == {"opening": OPENING, "minutes": MINUTES} and minutes.contract == MINUTES and (minutes.role_slot, CLERK) == ("clerk", "clerk")


@pins("request-clerk-packet", "request-scope", "request-packet", "adapter-answers")
def test_the_worker_gives_the_clerk_its_packet_from_which_the_request_takes_its_text_and_its_scope(tmp_path):
    app = meeting_support.application(tmp_path)
    factory = app.state.session_factory
    try:
        registry = meeting_support.registry(meeting_support.scripts())
        run_id = meeting_support.seed(factory, meeting_support.council_run_configuration())
        meeting_support.drain(factory, registry)
        packets = [attempt.request_json for attempt in meeting_support.attempts(factory, run_id)]
    finally:
        factory.kw["bind"].dispose()
    (clerk, request), = [(entry.council, request) for entry in registry.values() for request in entry.requests if request.stage == "minutes"]
    assert type(request.clerk_packet) is ClerkPacket and request.scope == request.clerk_packet.scope
    assert request.packet() == request.clerk_packet.view() == packets[-1] and problems(clerk, request, answered(request)) == []


@pins("adapter-faults", "adapter-fault-codes", "adapter-unscripted", "adapter-refuses", "adapter-not-sent", "adapter-members")
def test_its_faults_unscripted_slots_and_other_requests_fail_as_the_worker_expects():
    # The legacy simulated adapter's semantics (providers/simulated.py): timeouts, rate limits and transient errors are
    # retried, and of these faults only before_send is proven not sent.
    assert dict(FAULTS) == {"timeout": (True, True), "rate_limit": (True, True), "transient": (True, True), "refusal": (False, True),
                            "provider_unavailable": (False, True), "before_send": (False, False)}
    failures = []
    for code, (retryable, sent) in FAULTS.items():
        for slot in ("A", CLERK):
            request = council_request("opening" if slot == "A" else "minutes", slot)
            registry = adapter(faults={slot: code})
            failures += [(code, slot, problem) for problem in problems(registry, request, answered(request))]
            try:
                registry.generate(request)
            except ProviderFailure as failure:
                if (failure.code, failure.retryable, failure.may_have_sent, failure.cost_usd) != (code, retryable, sent, Decimal("0")):
                    failures.append((code, slot, vars(failure)))
            else:
                failures.append((code, slot, "no failure"))
    assert failures == []
    empty = ScriptedCouncilProvider("google")
    # Seats but no clerk: the minutes have no seat. A clerk but no seats: an opening has no seat.
    clerkless, seatless = ScriptedCouncilProvider("openai", adapter().seats), ScriptedCouncilProvider("openai", {}, adapter().clerk)
    legacy = ProviderRequest("run", "step", "intake", "intake", sample_brief().model_dump(mode="json"), [], [], frozenset(), 4096, 20)
    for registry, request, code in ((empty, council_request(), "unscripted_seat"), (empty, council_request("minutes"), "unscripted_seat"),
                                    (clerkless, council_request("minutes"), "unscripted_seat"), (seatless, council_request("opening", "A"), "unscripted_seat"),
                                    (adapter(), legacy, "unsupported_request"), (adapter(), None, "unsupported_request")):
        for call in (registry.conservative_bound, registry.generate) if code == "unsupported_request" else (registry.generate,):
            try:
                call(request)
            except ProviderFailure as failure:
                assert (failure.code, failure.retryable, failure.may_have_sent, failure.cost_usd) == (code, False, False, Decimal("0"))
            else:
                raise AssertionError((code, call))
    assert clerkless.calls == 1 and seatless.calls == 1


def refused(registry, request) -> object:
    """The failure ``registry.generate(request)`` raises, as (code, retryable, may_have_sent, cost), or what it did instead."""
    try:
        registry.generate(request)
    except ProviderFailure as failure:
        return failure.code, failure.retryable, failure.may_have_sent, failure.cost_usd
    except Exception as error:  # noqa: BLE001 - the test reports any other exception
        return type(error).__name__
    return "answered"


@pins("adapter-unscripted", "adapter-not-sent")
def test_a_seat_whose_script_does_not_fit_fails_as_unscripted_proven_not_sent_for_every_persona_in_both_stages():
    case, frame, pack = GOLDEN_MEETINGS[1]
    requests, found = {stage: council_request(stage, "A", 1) for stage in STAGES}, []
    for knob, fields in misfit_scripts(frame, pack).items():
        for persona in PERSONAS:
            seat = ScriptedSeat("A", Script(persona, **fields), 1)
            registry = ScriptedCouncilProvider("openai", {"A": seat}, seat)
            for stage, request in requests.items():
                outcome, listed = refused(registry, request), problems(registry, request, answered(request))
                if outcome != ("unscripted_seat", False, False, Decimal("0")) or listed:
                    found.append((knob, persona, stage, outcome, listed))
    assert found == []


@pins("adapter-failure", "adapter-not-sent")
def test_any_other_exception_of_a_seat_fails_as_simulator_failure_proven_not_sent(monkeypatch):
    # The requests are built first: a minutes request's Decision comes from scripted openings.
    requests, registry, found = {stage: council_request(stage, "A") for stage in STAGES}, adapter(), []
    for error in (RuntimeError("seat"), KeyError("seat"), RecursionError(), MemoryError(), ZeroDivisionError()):
        def fail(*arguments, error=error):
            raise error
        monkeypatch.setattr(ScriptedSeat, "opening", fail)
        monkeypatch.setattr(ScriptedSeat, "minutes", fail)
        for stage, request in requests.items():
            outcome, listed = refused(registry, request), problems(registry, request, answered(request))
            if outcome != ("simulator_failure", False, False, Decimal("0")) or listed:
                found.append((type(error).__name__, stage, outcome, listed))
    assert found == []
    # A seat's own ProviderFailure, even a retryable one, fails as simulator_failure too.
    def provider_failure(*arguments):
        raise ProviderFailure("timeout", retryable=True, may_have_sent=True)
    monkeypatch.setattr(ScriptedSeat, "opening", provider_failure)
    assert refused(registry, requests["opening"]) == ("simulator_failure", False, False, Decimal("0"))
    # An Exception raised while the adapter answers, outside its seat's call: a request made with object.__new__.
    assert refused(adapter(), object.__new__(CouncilRequest)) == ("simulator_failure", False, False, Decimal("0"))
    # KeyboardInterrupt and SystemExit are not caught: the worker re-raises them too (worker/tasks.py:547-551).
    for interrupt in (KeyboardInterrupt, SystemExit):
        def stop(*arguments, interrupt=interrupt):
            raise interrupt()
        monkeypatch.setattr(ScriptedSeat, "opening", stop)
        with pytest.raises(interrupt):
            registry.generate(requests["opening"])


def test_the_legacy_simulated_adapter_meets_the_same_contract():
    request = ProviderRequest("run_legacy", "step_legacy", "intake", "intake", sample_brief().model_dump(mode="json"), [], [], frozenset(), 4096, 90)

    def legacy(result: ProviderResult) -> list[str]:
        validate_output(result.output, request)
        return []
    assert problems(SimulatedProvider("anthropic"), request, legacy) == []
    assert problems(SimulatedProvider("anthropic", "before_send"), request, legacy) == []


class Broken(ScriptedCouncilProvider):
    """The scripted council adapter, broken one way: ``bound`` or ``result`` replaces what it returns, ``error`` is raised."""

    def __init__(self, *, bound=None, result=None, error=None, mutate=False, flaky=False, **fields) -> None:
        super().__init__("openai", adapter().seats, adapter().clerk)
        self.broken = {"bound": bound, "result": result, "error": error, "mutate": mutate, "flaky": flaky}
        for name, value in fields.items():
            setattr(self, name, value)

    def conservative_bound(self, request):
        value = super().conservative_bound(request)
        return value if self.broken["bound"] is None else self.broken["bound"]

    def generate(self, request):
        if self.broken["error"] is not None:
            raise self.broken["error"]
        if self.broken["mutate"]:
            object.__setattr__(request, "step_id", "step_changed")
        result = super().generate(request)
        if self.broken["flaky"]:
            result = replace(result, raw_text=result.raw_text + " " * self.calls)
        return result if self.broken["result"] is None else self.broken["result"](result)


def test_the_check_reports_each_adapter_broken_one_way():
    request = council_request("opening", "A")
    broken = {
        "a float bound": (Broken(bound=0.0), "conservative_bound returned"), "a NaN bound": (Broken(bound=Decimal("NaN")), "conservative_bound returned"),
        "a negative bound": (Broken(bound=Decimal("-1")), "conservative_bound returned"),
        "a bound that raises ValueError": (Broken(bound=None, error=None, conservative_bound=lambda request: (_ for _ in ()).throw(ValueError("x"))),
                                           "conservative_bound raised ValueError"),
        "no model": (Broken(model=None), "its model is not nonblank text"), "another provider": (Broken(provider="acme"), "its provider is not one of"),
        "a model the worker cannot save": (Broken(model=float("nan")), "its model is not nonblank text"),
        "an output cap the worker cannot save": (Broken(output_tokens=lambda request: float("nan")), "the worker cannot save its request or its configuration"),
        "generate raises RuntimeError": (Broken(error=RuntimeError("x")), "generate raised RuntimeError"),
        "a failure with a float cost": (Broken(error=ProviderFailure("timeout", cost_usd=0.5)), "its failure's cost"),
        "a failure that is not boolean": (Broken(error=ProviderFailure("timeout", retryable="yes")), "retryable, may_have_sent"),
        "a failure with a bad request ID": (Broken(error=ProviderFailure("timeout", provider_request_id="a b")), "provider request ID"),
        "a failure with no code": (Broken(error=ProviderFailure(" ")), "its failure's code is not text"),
        "a failure's may_have_sent that is not boolean": (Broken(error=ProviderFailure("timeout", may_have_sent=None)), "retryable, may_have_sent"),
        "a failure's not_billed that is not boolean": (Broken(error=ProviderFailure("timeout", not_billed=1)), "retryable, may_have_sent"),
        "a failure's retry_declined that is not boolean": (Broken(error=ProviderFailure("timeout", retryable=True, retry_declined="no")), "retry_declined are not"),
        "a failure's retry_after of text": (Broken(error=ProviderFailure("timeout", retryable=True, retry_after="soon")), "its failure's retry_after"),
        "a failure's retry_after of NaN": (Broken(error=ProviderFailure("timeout", retryable=True, retry_after=float("nan"))), "its failure's retry_after"),
        "a negative retry_after": (Broken(error=ProviderFailure("timeout", retryable=True, retry_after=-1)), "its failure's retry_after"),
        "a retry_after that is true": (Broken(error=ProviderFailure("timeout", retryable=True, retry_after=True)), "its failure's retry_after"),
        "a retry_after past a float": (Broken(error=ProviderFailure("timeout", retryable=True, retry_after=10**400)), "its failure's retry_after"),
        "diagnostics that are not JSON": (Broken(error=ProviderFailure("timeout", diagnostics=({"code": object()},))), "its failure's diagnostics"),
        "a truncation that is a list": (Broken(error=ProviderFailure("truncated", truncation=[1])), "its failure's truncation"),
        "a truncation that is not JSON": (Broken(error=ProviderFailure("truncated", truncation={"x": object()})), "its failure's truncation"),
        "a stop reason that is not text": (Broken(error=ProviderFailure("refusal", stop_reason=object())), "stop reason and vendor message"),
        "a vendor message that is not text": (Broken(error=ProviderFailure("provider_schema_rejected", vendor_message=5)), "stop reason and vendor message"),
        "a result with a float cost": (Broken(result=lambda result: replace(result, cost_usd=0.0)), "its cost is not None"),
        "usage with NaN": (Broken(result=lambda result: replace(result, usage={"input_tokens": float("nan")})), "its usage"),
        "another actual provider": (Broken(result=lambda result: replace(result, actual_provider="acme")), "its actual provider"),
        "a simulated flag that is not boolean": (Broken(result=lambda result: replace(result, simulated="yes")), "its simulated flag"),
        "a blank actual model": (Broken(result=lambda result: replace(result, actual_model=" ")), "its actual model"),
        "raw text that is not text": (Broken(result=lambda result: replace(result, raw_text=5)), "its raw text is not text"),
        "a bad request ID": (Broken(result=lambda result: replace(result, provider_request_id="a b")), "its provider request ID"),
        "no answer": (Broken(result=lambda result: replace(result, raw_text=None)), "the answer is not text"),
        "an answer salvage cannot use": (Broken(result=lambda result: replace(result, raw_text='{"ranking": []}')), "salvage does not keep"),
        "a result of another type": (Broken(result=lambda result: {"raw_text": result.raw_text}), "not a ProviderResult"),
        "a flaky simulation": (Broken(flaky=True), "changed when the call was repeated"),
        "a mutated request": (Broken(mutate=True), "changed the request"),
    }
    missed = {name: problems(registry, request, answered(request)) for name, (registry, expected) in broken.items()
              if not any(expected in problem for problem in problems(registry, request, answered(request)))}
    assert missed == {}
    # A request whose timeout is shorter than its stage's sending floor is reported too.
    short = council_request("opening", "A", timeout_seconds=1.0)
    assert any("sending floor" in problem for problem in problems(adapter(), short, answered(short)))


@pins("adapter-members", "adapter-refuses")
def test_the_worker_settles_the_council_adapters_refusal_of_a_legacy_step_before_authorizing_it(tmp_path):
    engine, factory = driver.new_database(tmp_path)
    try:
        configuration = run_configuration(Settings(), "simulated")
        run_id = driver.seed(factory, brief=DraftBrief.model_validate(GOLDEN_MEETINGS[0][0].brief), configuration=configuration, suffix="council")
        registry = {name: adapter(name) for name in PROVIDERS}
        driver.drain(factory, registry)
        with factory() as session:
            run, steps = session.get(Run, run_id), list(session.scalars(select(Step).where(Step.run_id == run_id)))
            attempts = list(session.scalars(select(Attempt).where(Attempt.run_id == run_id)))
            ledger = list(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id)))
        assert steps and {(step.status, step.error_code, step.calls) for step in steps} == {("failed", "unsupported_request", 0)}
        # Nothing was authorized or sent: no attempt, no model reservation in the ledger (only the run's finish hold).
        assert attempts == [] and {operation.kind for operation in ledger} <= {"finish_hold"} and registry["openai"].calls == 0
        assert run.status in ("failed", "completed_with_limitations")
    finally:
        engine.dispose()


@pins("request-stages", "request-card", "request-bounds", "request-ids", "request-clerk-packet", "request-errors", "adapter-arguments", "simulator-error")
def test_a_council_request_and_the_adapter_refuse_hostile_values_with_their_own_errors():
    found = []
    base, minutes = council_request(), council_request("minutes")

    def shown(value: object) -> str:
        # The repr of an object made with object.__new__ raises AttributeError.
        try:
            return repr(value)[:40]
        except AttributeError:
            return f"an unbuilt {type(value).__name__}"

    def refused_with(request, values: dict, code: str) -> None:
        for name, cases in values.items():
            for value in cases:
                try:
                    replace(request, **{name: value})
                except ProviderFailure as failure:
                    if (failure.code, failure.retryable, failure.may_have_sent) != (code, False, False):
                        found.append((name, shown(value), failure.code))
                except Exception as error:  # noqa: BLE001 - the sweep reports any other exception
                    found.append((name, shown(value), type(error).__name__))
                else:
                    found.append((name, shown(value), "accepted"))
    refused_with(base, {"run_id": [None, "", " ", "x" * 201, "run\x00", "r\ud800", 1, Text("run")], "step_id": [None, "", 5, ["s"]],
                        "stage": ["Opening", "proposal", None, 1, "minutes", Text("opening")], "role_slot": ["F", "a", CLERK, None, 1, "AB", Text("A")],
                        "frame": [None, {}], "pack": [None, ()], "card": [None, "neutral"], "decision": [golden_decision(*GOLDEN_MEETINGS[1]), {}],
                        "max_output_tokens": [0, -1, 24_577, 1.5, True, "16000", None],
                        "timeout_seconds": [0, -1.0, 240.5, float("nan"), float("inf"), True, "240", None, Decimal("240")],
                        "reasoning_effort": ["max", "", 1, "LOW"]}, "invalid_request")
    refused_with(base, {"frame": [GOLDEN_MEETINGS[20][1]], "pack": [GOLDEN_MEETINGS[20][2]]}, "invalid_packet")
    # An opening has no clerk's packet, and the clerk's is a ClerkPacket.
    _, frame, pack, record, decision = golden_records()[1]
    packet = clerk_request(frame, pack, record, decision).clerk_packet
    refused_with(base, {"clerk_packet": [packet, {}]}, "invalid_request")
    refused_with(minutes, {"clerk_packet": [{}, "packet", packet.view(), opening_packet(frame, pack, NEUTRAL)]}, "invalid_request")
    # Each number of the shared table (backend/tests/council/simulator_support.py hostile_values) in the output cap and the
    # timeout, but those the rules take; and a Frame, pack, card or Decision made with object.__new__.
    table = hostile_values()
    takes = {"max_output_tokens": {"1"}, "timeout_seconds": {"1", "1.5", "the smallest float"}}
    for request in (base, minutes):
        refused_with(request, {name: [table[row] for row in NUMBERS if row not in takes[name]] for name in takes}, "invalid_request")
        refused_with(request, {"decision": [table["an unbuilt Decision"]]}, "invalid_request")
        refused_with(request, {"frame": [table["an unbuilt Frame"]], "pack": [table["an unbuilt EvidencePack"]]}, "invalid_packet")
    refused_with(base, {"card": [table["an unbuilt SeatCard"]]}, "invalid_packet")
    # G3's decision names O4 and O5, which this meeting's Frame does not hold.
    subclassed = subclassed_decisions(minutes.frame, minutes.decision)
    refused_with(minutes, {"decision": [None, replace(minutes.decision, rule_version=None)], "card": [None, "neutral"], "role_slot": ["A", None]},
                 "invalid_request")
    refused_with(minutes, {"decision": [golden_decision(*GOLDEN_MEETINGS[24]), replace(minutes.decision, status="maybe"),
                                        *(refused_decision for _, refused_decision in subclassed.values())]}, "invalid_packet")
    # The bounds a request takes, and each subclassed decision with an exact str in place of its Text.
    accepted = [(base, {"run_id": "x" * 200}), (base, {"step_id": "y" * 200}), (base, {"max_output_tokens": 1}), (base, {"max_output_tokens": 24_576}),
                (base, {"timeout_seconds": 0.001}), (base, {"timeout_seconds": 240}), *((base, {"reasoning_effort": effort}) for effort in REASONING_EFFORTS),
                *((request, {name: hostile_values()[row]}) for request in (base, minutes) for name, rows in (("max_output_tokens", ("1",)),
                                                                                                             ("timeout_seconds", ("1", "1.5", "the smallest float")))
                  for row in rows),
                *((base, {"role_slot": letter}) for letter in "BCDE"), (minutes, {"reasoning_effort": None}), (minutes, {"clerk_packet": packet}),
                *((minutes, {"decision": plain}) for plain, _ in subclassed.values())]
    for request, change in accepted:
        try:
            replace(request, **change)
        except ProviderFailure as failure:
            found.append((repr(change)[:40], failure.code))
    seats = adapter().seats
    for arguments in ({"provider": "acme"}, {"provider": None}, {"provider": 1}, {"seats": 5}, {"seats": ["A"]}, {"seats": {"A": seats["B"]}},
                      {"seats": {"F": seats["A"]}}, {"seats": {"A": "seat"}}, {"seats": {Text("A"): seats["A"]}}, {"clerk": "clerk"}, {"faults": {"A": "boom"}},
                      {"faults": {"Z": "timeout"}}, {"seats": KeyMapping(("A", "A"), seats["A"])}, {"faults": KeyMapping(("A", "A"), "timeout")},
                      {"faults": [("A", "timeout")]}, {"seats": SimpleNamespace(items=lambda: [("A", seats["A"])])}):
        try:
            ScriptedCouncilProvider(**{"provider": "openai", **arguments})
        except SimulatorError:
            continue
        except Exception as error:  # noqa: BLE001
            found.append((arguments, type(error).__name__))
        else:
            found.append((arguments, "accepted"))
    assert found == []


class Counted:
    """A key that counts the calls of its hash."""

    calls = 0

    def __hash__(self) -> int:
        Counted.calls += 1
        return 1


@pins("adapter-arguments")
def test_the_adapter_checks_that_each_key_of_its_mappings_is_text_before_it_hashes_one():
    Counted.calls = 0
    for name in ("seats", "faults"):
        with pytest.raises(SimulatorError):
            ScriptedCouncilProvider("openai", **{name: KeyMapping((Counted(),), adapter().clerk if name == "seats" else "timeout")})
    assert Counted.calls == 0
