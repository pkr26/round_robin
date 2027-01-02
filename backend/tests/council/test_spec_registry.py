"""Protocol specs (deliberation/spec.py; IMPROVEMENT_PLAN 3.5): each released spec keeps its document and hash, a run
keeps the spec it pinned when a new version is released, an unknown or altered pin fails closed, each document of BROKEN
and NOT_CANONICAL is refused with a SpecError whose message holds the word its entry gives and each of EDGES is a valid
spec, arguments that do not match the parameters raise TypeError from the constructors and verify_spec and SpecError
from card_sha256, spec_document, registry_with, current_spec, pinned_spec and ProtocolSpec.stage, and each public call
refuses each value of the shared hostile table with SpecError or takes it. The ``pins`` decorators name the behaviours
of backend/tests/council/test_council_behaviours.py that each test checks.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import FrozenInstanceError
import copy
import hashlib
import inspect
import json
import os
import subprocess
import sys

from hypothesis import HealthCheck, given, settings, strategies as st
import pytest
from sqlalchemy import text, update

from backend.tests.council.documented import pins
from backend.tests.council.schema_support import factory, legacy_run
from backend.tests.council.simulator_support import KeyMapping, Text, hostile_values
from round_robin.database.council_models import ProtocolSpecRow, record_spec, stored_spec
from round_robin.database.models import Run
from round_robin.deliberation import spec
from round_robin.deliberation.packets import NEUTRAL, SeatCard
from round_robin.deliberation.schemas import SCHEMA_SHA256
from round_robin.deliberation.spec import (CURRENT_SPECS, SPECS, Gates, ProtocolSpec, SpecError, SpecSeat, Stage, card_sha256, current_spec, pinned_spec,
                                           registry_with, spec_document, verify_spec)

V1, V2 = "council-quick-v1", "council-quick-v2"
#: A spec of these tests alone: no release takes an id from council-quick-v901 on.
LATER = "council-quick-v901"
#: The SHA-256 of each released spec's document. A release adds its line here on purpose, and no line ever changes.
RELEASED_SPEC_SHA256 = {V1: "51cb3f0a79ff1e618f81056867d2e4b9b637e75cae9061831e64639e8a4db2b3",
                        V2: "2331b36d5104ac4c91854612a30307979ad22314eb3428b521185b9e64bc444f"}
NEUTRAL_CARD_SHA256 = "c8c71e054c08764c6f5c37a4f4ddbd40b58efc96f5724c7a3848f95091411450"
#: council-quick-v1's document, as released.
V1_BODY = {
    "active_seconds": 300, "decision_rule": "board-decision-v2", "depth": "quick", "gates": {"owner_pauses": 0, "quorum": 2}, "protocol_version": "council-v1",
    "seats": [{"card_sha256": NEUTRAL_CARD_SHA256, "lens": "neutral", "lens_version": "neutral-v1", "seat": letter} for letter in "ABC"],
    "spec_id": V1,
    "stages": [{"calls": 3, "ceiling_seconds": 240, "contract": "rr_opening_v1", "contract_sha256": SCHEMA_SHA256["rr_opening_v1"], "effort": "low",
                "failovers": 0, "max_output_tokens": 16000, "repairs": 0, "stage": "opening"}],
}
#: council-quick-v2's document, as released: council-quick-v1's with a minutes stage.
V2_BODY = {**V1_BODY, "spec_id": V2, "stages": [*V1_BODY["stages"], {
    "calls": 1, "ceiling_seconds": 180, "contract": "rr_minutes_v1", "contract_sha256": SCHEMA_SHA256["rr_minutes_v1"], "effort": "low", "failovers": 0,
    "max_output_tokens": 8000, "repairs": 1, "stage": "minutes"}]}
MINUTES_STAGE = {"calls": 1, "ceiling_seconds": 60, "contract": "rr_minutes_v1", "contract_sha256": SCHEMA_SHA256["rr_minutes_v1"], "effort": "low",
                 "failovers": 1, "max_output_tokens": 8000, "repairs": 1, "stage": "minutes"}


def body(**changes) -> dict:
    found = copy.deepcopy(V1_BODY)
    found.update(changes)
    return found


def later() -> ProtocolSpec:
    """A spec as a later item might release it: council-quick-v1's with MINUTES_STAGE added."""
    return ProtocolSpec(spec_document(body(spec_id=LATER, stages=[V1_BODY["stages"][0], MINUTES_STAGE])))


# --- released specs keep their documents -------------------------------------------------------------------------


@pins("spec-identity", "spec-type", "hash", "pin-keys", "released", "specs", "never-edit", "quick-v1", "quick-v2", "current", "current-specs",
      "canonical")
def test_each_released_spec_keeps_its_document_and_its_hash():
    assert {spec_id: item.spec_hash for spec_id, item in SPECS.items()} == RELEASED_SPEC_SHA256
    released = SPECS[V1]
    assert json.loads(released.document) == V1_BODY and released.document == spec_document(V1_BODY)
    assert released.spec_hash == hashlib.sha256(released.document.encode()).hexdigest()
    assert released.pin == {"protocol_version": "council-v1", "spec_id": V1, "spec_hash": RELEASED_SPEC_SHA256[V1]}
    assert card_sha256(NEUTRAL) == NEUTRAL_CARD_SHA256 and CURRENT_SPECS == {"quick": V2} and current_spec("quick") is SPECS[V2]
    assert (released.depth, released.decision_rule, released.active_seconds, [seat.seat for seat in released.seats]) == ("quick", "board-decision-v2", 300,
                                                                                                                          ["A", "B", "C"])
    assert (released.gates, released.stage("opening").calls, [stage.stage for stage in released.stages]) == (Gates(2, 0), 3, ["opening"])
    assert json.loads(SPECS[V2].document) == V2_BODY and SPECS[V2].document == spec_document(V2_BODY)
    assert SPECS[V2].stage("opening") == released.stage("opening") and [stage.stage for stage in SPECS[V2].stages] == ["opening", "minutes"]


@pins("hash")
def test_the_hash_is_the_same_in_processes_with_other_hash_seeds():
    script = "from round_robin.deliberation.spec import SPECS; print(SPECS['council-quick-v1'].spec_hash)"
    for seed in ("0", "1", "4242"):
        environment = {**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": os.pathsep.join(sys.path)}
        printed = subprocess.run([sys.executable, "-c", script], env=environment, capture_output=True, text=True, timeout=120, check=True).stdout.strip()
        assert printed == RELEASED_SPEC_SHA256[V1], seed


@pins("spec-identity", "spec-type", "spec-equal")
def test_a_spec_cannot_change_after_it_is_built_and_equals_a_spec_of_the_same_document():
    released = SPECS[V1]
    for name in ("document", "spec_id", "stages", "spec_hash"):
        with pytest.raises(FrozenInstanceError):
            setattr(released, name, None)
    again = ProtocolSpec(released.document)
    assert again == released and hash(again) == hash(released) and again != later() and {released: 1}[again] == 1


# --- a run keeps the spec it pinned -------------------------------------------------------------------------------


@pins("pin", "pinned", "current", "stored-spec", "record-spec", "spec-rows", "current-specs")
def test_registering_a_new_version_leaves_an_in_flight_run_on_its_pinned_spec(tmp_path, monkeypatch):
    made = factory(f"sqlite:///{tmp_path / 'runs.sqlite'}", "migrated")
    released = SPECS[V1]
    with made.begin() as session:
        legacy_run(session, "run_in_flight", configuration={"mode": "simulated", **released.pin})
        record_spec(session, released)
    successor = later()
    # The release: LATER is added, and is what a run of depth quick started now pins.
    monkeypatch.setattr(spec, "SPECS", registry_with(SPECS, successor))
    monkeypatch.setattr(spec, "CURRENT_SPECS", {"quick": successor.spec_id})
    with made.begin() as session:
        run = session.get(Run, "run_in_flight")
        assert spec.pinned_spec(run.configuration) == released and spec.pinned_spec(run.configuration).spec_hash == RELEASED_SPEC_SHA256[V1]
        assert spec.current_spec("quick") == successor and successor.pin != released.pin
        legacy_run(session, "run_started_now", configuration={"mode": "simulated", **spec.current_spec("quick").pin})
        record_spec(session, successor)
    with made() as session:
        assert spec.pinned_spec(session.get(Run, "run_started_now").configuration) == successor
        assert stored_spec(session, V1) == released and stored_spec(session, LATER) == successor
        assert session.query(ProtocolSpecRow).count() == 2
    made.kw["bind"].dispose()


@pins("released", "registry-with", "record-spec", "never-edit", "verify", "verify-spec")
def test_editing_a_released_spec_in_place_is_refused_and_a_run_pinned_to_it_fails_closed(tmp_path):
    released = SPECS[V1]
    edited = ProtocolSpec(spec_document(body(active_seconds=301)))
    assert edited.spec_id == V1 and edited.spec_hash != released.spec_hash
    with pytest.raises(SpecError, match="already released"):
        registry_with(SPECS, edited)
    # A registry built around the edited document: the run that pinned the released one fails closed.
    assert not verify_spec(released.pin, registry_with({}, edited)) and verify_spec(released.pin)
    made = factory(f"sqlite:///{tmp_path / 'edited.sqlite'}", "migrated")
    with made.begin() as session:
        record_spec(session, released)
    with made.begin() as session:
        with pytest.raises(SpecError, match="stored with another document"):
            record_spec(session, edited)
    with made() as session:
        assert stored_spec(session, V1) == released
    made.kw["bind"].dispose()


@pins("stored-spec", "record-spec")
def test_a_stored_spec_that_was_altered_or_is_missing_is_refused(tmp_path):
    made = factory(f"sqlite:///{tmp_path / 'altered.sqlite'}", "migrated")
    with made.begin() as session:
        record_spec(session, SPECS[V1])
    # The last alteration is one the CHECK constraint refuses, made as an operator could with SQLite's checks turned off.
    alterations = {"its document": {"body": SPECS[V1].document.replace("300", "301")}, "its hash": {"spec_hash": "0" * 64},
                   "its protocol version": {"protocol_version": "council-v2"}}
    outcomes = {}
    for name, values in alterations.items():
        with made.begin() as session:
            session.execute(text("PRAGMA ignore_check_constraints = ON"))
            session.execute(update(ProtocolSpecRow).where(ProtocolSpecRow.spec_id == V1).values(values))
            try:
                stored_spec(session, V1)
                outcomes[name] = "read"
            except SpecError:
                outcomes[name] = "refused"
            session.rollback()
    assert outcomes == dict.fromkeys(alterations, "refused")
    with made() as session:
        for missing in ("council-quick-v9", "Council", "", None, Text(V1), "a" * 70):
            with pytest.raises(SpecError):
                stored_spec(session, missing)
        with pytest.raises(SpecError):
            record_spec(session, SPECS[V1].document)
    made.kw["bind"].dispose()


@pins("stored-spec")
def test_a_stored_document_that_names_another_spec_is_refused(tmp_path):
    made = factory(f"sqlite:///{tmp_path / 'renamed.sqlite'}", "migrated")
    other = later()
    with made.begin() as session:
        session.add(ProtocolSpecRow(spec_id=V1, spec_hash=other.spec_hash, protocol_version="council-v1", body=other.document))
    with made() as session:
        with pytest.raises(SpecError, match="names another id"):
            stored_spec(session, V1)
    made.kw["bind"].dispose()


PINS = {
    "no pin (a legacy run)": {"discussion_policy": {"version": "bounded-independent-review-v2"}},
    "an unknown id": {**SPECS[V1].pin, "spec_id": "council-quick-v9"},
    "another hash": {**SPECS[V1].pin, "spec_hash": "0" * 64},
    "another protocol version": {**SPECS[V1].pin, "protocol_version": "council-v2"},
    "no hash": {key: value for key, value in SPECS[V1].pin.items() if key != "spec_hash"},
    "a hash of another type": {**SPECS[V1].pin, "spec_hash": None},
    "an id of a str subclass": {**SPECS[V1].pin, "spec_id": Text(V1)},
    "not a mapping": [("spec_id", V1)],
    "a mapping whose get raises": KeyMapping(("spec_id",), V1),
}


@pins("pin", "pinned", "pinned-fails-closed", "verify", "verify-spec", "pin-keys-tuple")
def test_an_unknown_or_altered_pin_fails_closed():
    outcomes = {}
    for name, configuration in PINS.items():
        with pytest.raises(SpecError):
            pinned_spec(configuration)
        outcomes[name] = verify_spec(configuration)
    assert outcomes == dict.fromkeys(PINS, False)
    assert verify_spec({"mode": "simulated", **SPECS[V1].pin}) is True and pinned_spec(dict(SPECS[V1].pin)) is SPECS[V1]
    for registry in ({"council-quick-v1": SPECS[V1].document}, {"other-v1": SPECS[V1]}, [SPECS[V1]], {Text(V1): SPECS[V1]}):
        with pytest.raises(SpecError, match="registry"):
            pinned_spec(SPECS[V1].pin, registry)


# --- each rule of a spec's document -------------------------------------------------------------------------------


def _seats(*letters, **changes):
    return [{**V1_BODY["seats"][0], "seat": letter, **changes} for letter in letters]


def _stage(**changes):
    return [{**V1_BODY["stages"][0], **changes}]


#: Each rule, broken by one change to council-quick-v1's body, with a word of the refusal it gives.
BROKEN = {
    "an id with capitals": (body(spec_id="Council-quick-v1"), "id is"), "an id without a version": (body(spec_id="council-quick"), "id is"),
    "version 0": (body(spec_id="council-quick-v0"), "id is"), "an id past 64 characters": (body(spec_id="c" * 62 + "-v1"), "id is"),
    "an id that is a number": (body(spec_id=1), "id is"),
    "another protocol": (body(protocol_version="council-v2"), "protocol_version"), "Standard depth": (body(depth="standard"), "depth"),
    "another rule": (body(decision_rule="board-decision-v1"), "decision_rule"),
    "no seats": (body(seats=[]), "seats"), "six seats": (body(seats=_seats(*"ABCDEA")), "seats"), "seats out of order": (body(seats=_seats("B", "A", "C")),
                                                                                                                         "lettered"),
    "a seat F": (body(seats=_seats("A", "B", "F")), "seat is one of"), "an unknown lens": (body(seats=_seats("A", "B", "C", lens="skeptic")), "CARDS"),
    "a card of another hash": (body(seats=_seats("A", "B", "C", card_sha256="0" * 64)), "card_sha256"),
    "a seat with an extra key": (body(seats=[{**seat, "vendor": "openai"} for seat in V1_BODY["seats"]]), "exactly the keys"),
    "seats that are not a list": (body(seats={"A": 1}), "seats"),
    "a quorum of 3": (body(gates={"owner_pauses": 0, "quorum": 3}), "quorum"), "a quorum of 1": (body(gates={"owner_pauses": 0, "quorum": 1}), "quorum"),
    "two owner pauses": (body(gates={"owner_pauses": 2, "quorum": 2}), "owner_pauses"), "gates with an extra key": (body(gates={"owner_pauses": 0, "quorum": 2,
                                                                                                                                 "exchange": 1}), "keys"),
    "one seat under a quorum of 2": (body(seats=_seats("A"), stages=_stage(calls=1)), "quorum"),
    "no stages": (body(stages=[]), "stages"), "three stages": (body(stages=[*_stage(), MINUTES_STAGE, MINUTES_STAGE]), "stages"),
    "the minutes first": (body(stages=[MINUTES_STAGE, *_stage()]), "in order"), "the opening twice": (body(stages=[*_stage(), *_stage()]), "in order"),
    "only minutes": (body(stages=[MINUTES_STAGE]), "in order"), "an unknown stage": (body(stages=_stage(stage="cross_exam")), "stage is one of"),
    "another contract": (body(stages=_stage(contract="rr_minutes_v1")), "pinned"), "another contract hash": (body(stages=_stage(contract_sha256="0" * 64)),
                                                                                                            "pinned"),
    "two calls for three seats": (body(stages=_stage(calls=2)), "one call"), "two minutes calls": (body(stages=[*_stage(), {**MINUTES_STAGE, "calls": 2}]),
                                                                                                  "one call"),
    "effort max": (body(stages=_stage(effort="max")), "effort"), "no output": (body(stages=_stage(max_output_tokens=0)), "max_output_tokens"),
    "past 1,000,000 tokens": (body(stages=_stage(max_output_tokens=1_000_001)), "max_output_tokens"),
    "no ceiling": (body(stages=_stage(ceiling_seconds=0)), "ceiling_seconds"), "a ceiling past an hour": (body(stages=_stage(ceiling_seconds=3601)),
                                                                                                         "ceiling_seconds"),
    "two repairs": (body(stages=_stage(repairs=2)), "repairs"), "two failovers": (body(stages=_stage(failovers=2)), "failovers"),
    "calls that are true": (body(stages=_stage(calls=True)), "calls"), "a stage without its effort": (body(stages=[{key: value for key, value in
                                                                                                                  V1_BODY["stages"][0].items()
                                                                                                                  if key != "effort"}]), "keys"),
    "a meeting shorter than its opening's ceiling": (body(active_seconds=239), "active_seconds"),
    "a meeting shorter than its minutes' ceiling": (body(stages=[*_stage(ceiling_seconds=60), {**MINUTES_STAGE, "ceiling_seconds": 240}], active_seconds=239),
                                                    "active_seconds"), "no active time": (body(active_seconds=0), "active_seconds"),
    "more than a day": (body(active_seconds=86_401), "active_seconds"), "a huge active time": (body(active_seconds=10**400), "active_seconds"),
    "a missing key": ({key: value for key, value in V1_BODY.items() if key != "gates"}, "exactly the keys"), "an extra key": (body(chair="A"), "exactly the keys"),
}


@pins("keys", "spec-id", "words", "seats", "gates", "stages", "active", "cards", "stage-order", "maxima", "spec-seat", "spec-stage", "spec-error")
def test_each_rule_refuses_a_document_that_breaks_it():
    outcomes = {}
    for name, (broken, word) in BROKEN.items():
        try:
            ProtocolSpec(spec_document(broken))
            outcomes[name] = "accepted"
        except SpecError as error:
            outcomes[name] = "refused" if word in str(error) else f"refused for another rule: {error}"
    assert outcomes == dict.fromkeys(BROKEN, "refused")


#: Documents at the edges of the rules, each a valid spec.
EDGES = {
    "an id of 64 characters": body(spec_id="c" * 61 + "-v1"), "version 9999": body(spec_id="council-quick-v9999"),
    "two seats": body(seats=_seats("A", "B"), stages=_stage(calls=2)), "five seats": body(seats=_seats(*"ABCDE"), stages=_stage(calls=5)),
    "an owner pause": body(gates={"owner_pauses": 1, "quorum": 2}), "effort medium": body(stages=_stage(effort="medium")),
    "effort high": body(stages=_stage(effort="high")), "an output cap of 1": body(stages=_stage(max_output_tokens=1)),
    "an output cap of 1,000,000": body(stages=_stage(max_output_tokens=1_000_000)),
    "a ceiling of 1 second": body(stages=_stage(ceiling_seconds=1), active_seconds=1),
    "a ceiling of an hour": body(stages=_stage(ceiling_seconds=3600), active_seconds=3600), "a day of active time": body(active_seconds=86_400),
    "a repair and a failover": body(stages=_stage(repairs=1, failovers=1)),
    "the minutes after the opening": body(stages=[*_stage(), MINUTES_STAGE], active_seconds=300),
    "an active time that holds each ceiling and not both": body(stages=[*_stage(), {**MINUTES_STAGE, "ceiling_seconds": 240}], active_seconds=240),
}


@pins("spec-id", "seats", "gates", "stages", "active", "maxima", "keys", "spec-seat", "spec-stage", "spec-error")
def test_these_documents_at_the_rules_edges_are_valid_specs():
    outcomes = {}
    for name, edge in EDGES.items():
        try:
            outcomes[name] = ProtocolSpec(spec_document(edge)).spec_hash == hashlib.sha256(spec_document(edge).encode()).hexdigest()
        except SpecError as error:
            outcomes[name] = f"refused: {error}"
    assert outcomes == dict.fromkeys(EDGES, True)


@pins("numbers")
def test_each_number_of_a_spec_is_checked_by_whole(monkeypatch):
    checked = []
    real = spec._whole

    def recorded(value, low, high, name):
        checked.append(value)
        return real(value, low, high, name)
    monkeypatch.setattr(spec, "_whole", recorded)
    document = spec_document(body(stages=[*_stage(), MINUTES_STAGE], active_seconds=300))
    ProtocolSpec(document)

    def numbers(value):
        if type(value) is int:
            yield value
        for item in (value.values() if type(value) is dict else value if type(value) is list else ()):
            yield from numbers(item)
    assert sorted(checked) == sorted(numbers(json.loads(document)))


@pins("depths", "stage-order")
def test_the_depths_are_those_whose_stages_have_contracts():
    from round_robin.deliberation import schemas
    assert spec.DEPTHS == ("quick",) and schemas.CONTRACTS == ("rr_opening_v1", "rr_minutes_v1") and tuple(spec.STAGES.items()) == (
        ("opening", "rr_opening_v1"), ("minutes", "rr_minutes_v1"))


@pins("card-hash")
def test_a_cards_hash_is_the_sha256_of_its_lens_version_text_and_findings():
    fields = {"lens": NEUTRAL.lens, "version": NEUTRAL.version, "text": NEUTRAL.text, "findings": NEUTRAL.findings}
    assert card_sha256(NEUTRAL) == hashlib.sha256(json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    changed = {"lens": "neutrals", "version": "neutral-v2", "text": NEUTRAL.text + " More.", "findings": NEUTRAL.findings + 1}
    assert {name: card_sha256(SeatCard(**{**fields, name: value})) != card_sha256(NEUTRAL) for name, value in changed.items()} == dict.fromkeys(changed, True)


@pins("stages", "stage-of", "registry-with", "stage-order", "released")
def test_a_spec_with_a_minutes_stage_is_a_valid_new_version():
    successor = later()
    assert [stage.stage for stage in successor.stages] == ["opening", "minutes"] and successor.stage("minutes").repairs == 1
    assert registry_with(SPECS, successor)[LATER] is successor and {V1, V2} <= set(registry_with(SPECS, successor))
    with pytest.raises(SpecError, match="no stage"):
        SPECS[V1].stage("minutes")
    with pytest.raises(SpecError):
        registry_with({}, successor, successor)


#: Documents that are not a spec's canonical JSON, with a word of the refusal each gives.
NOT_CANONICAL = {
    "spaces": (json.dumps(V1_BODY, sort_keys=True), "canonical"),
    "unsorted keys": (json.dumps({"spec_id": V1, **{key: value for key, value in V1_BODY.items() if key != "spec_id"}}, separators=(",", ":")), "canonical"),
    "an escaped letter": (spec_document(V1_BODY).replace('"quick"', '"\\u0071uick"'), "canonical"),
    "a repeated key": (spec_document(V1_BODY)[:-1] + ',"depth":"quick"}', "repeats"), "NaN": (spec_document(V1_BODY).replace("300", "NaN"), "NaN"),
    "a float": (spec_document(V1_BODY).replace("300", "300.0"), "whole"), "an exponent": (spec_document(V1_BODY).replace("300", "3e2"), "whole"),
    "not ASCII": (spec_document(V1_BODY).replace("neutral-v1", "neutral-v\u00b9"), "ASCII"), "past 16,384 characters": (" " * 16_385, "ASCII"),
    "empty": ("", "ASCII"), "an array": ("[]", "canonical"), "bytes": (spec_document(V1_BODY).encode(), "ASCII"),
    "a str subclass": (Text(spec_document(V1_BODY)), "ASCII"), "a list nested 8,000 deep": ("[" * 8000 + "]" * 8000, "canonical"),
    "an object holding a list nested 8,000 deep": ('{"active_seconds":' + "[" * 8000 + "]" * 8000 + "}", ""),
    "an int of 5,000 digits": (spec_document(V1_BODY).replace("300", "9" * 5000), "refused"), "not JSON": ("{", "refused"),
}


@pins("document", "canonical", "numbers", "spec-error")
def test_a_document_that_is_not_a_specs_canonical_json_is_refused():
    outcomes = {}
    for name, (document, word) in NOT_CANONICAL.items():
        try:
            ProtocolSpec(document)
            outcomes[name] = "accepted"
        except SpecError as error:
            outcomes[name] = "refused" if word in str(error) else f"refused otherwise: {error}"
    assert outcomes == dict.fromkeys(NOT_CANONICAL, "refused")


# --- the shared hostile table -------------------------------------------------------------------------------------

VALID = {"document": SPECS[V1].document, "body": V1_BODY, "registry": SPECS, "specs": (later(),), "depth": "quick", "configuration": SPECS[V1].pin,
         "card": NEUTRAL, "name": "opening"}
PARTS = {SpecSeat: V1_BODY["seats"][0], Gates: V1_BODY["gates"], Stage: V1_BODY["stages"][0]}
CALLS = {"ProtocolSpec": ProtocolSpec, "card_sha256": card_sha256, "spec_document": spec_document, "registry_with": registry_with,
         "current_spec": current_spec, "pinned_spec": pinned_spec, "verify_spec": verify_spec, "ProtocolSpec.stage": SPECS[V1].stage}


def _arguments(call, parameter: str, value):
    signature = inspect.signature(call)
    arguments = {name: VALID[name] for name in signature.parameters if name in VALID and signature.parameters[name].kind != inspect.Parameter.VAR_POSITIONAL}
    if parameter == "specs":
        return (VALID["registry"], value), {}
    arguments[parameter] = value
    return (), arguments


@pins("spec-fails-closed", "verify", "spec-error")
def test_each_public_call_and_part_takes_or_refuses_each_hostile_value_with_spec_error():
    """The shared hostile table over each argument of each public call (found by inspection, so a new one fails until it
    is swept) and each field of each part: each raises SpecError or returns, and verify_spec returns a bool."""
    public = {name for name in spec.__all__ if callable(getattr(spec, name)) and not isinstance(getattr(spec, name), type)}
    assert public | {"ProtocolSpec", "ProtocolSpec.stage"} == set(CALLS) and set(PARTS) | {ProtocolSpec, SpecError} == {
        getattr(spec, name) for name in spec.__all__ if isinstance(getattr(spec, name), type)}
    swept, problems = set(), []
    for label, value in hostile_values().items():
        for name, call in CALLS.items():
            for parameter in (item for item in inspect.signature(call).parameters if item not in ("self",)):
                swept.add((name, parameter))
                arguments, keywords = _arguments(call, parameter, value)
                try:
                    result = call(*arguments, **keywords)
                    if name == "verify_spec" and type(result) is not bool:
                        problems.append(f"verify_spec gave {type(result).__name__} for {label}")
                except SpecError:
                    pass
                except Exception as error:  # noqa: BLE001 - reported to the test
                    problems.append(f"{name}({parameter}=<{label}>) raised {type(error).__name__}")
        for part, fields in PARTS.items():
            for field in fields:
                try:
                    part(**{**fields, field: value})
                except SpecError:
                    pass
                except Exception as error:  # noqa: BLE001 - reported to the test
                    problems.append(f"{part.__name__}({field}=<{label}>) raised {type(error).__name__}")
    assert problems == []
    assert swept == {(name, parameter) for name, call in CALLS.items() for parameter in inspect.signature(call).parameters}


@pins("arity", "spec-fails-closed")
def test_arguments_that_do_not_match_raise_type_error_from_the_constructors_and_verify_spec_and_spec_error_from_the_wrapped_calls():
    released = SPECS[V1]
    mismatched = {"ProtocolSpec()": lambda: ProtocolSpec(), "ProtocolSpec(document, spec_id=...)": lambda: ProtocolSpec(released.document, spec_id=V1),
                  "ProtocolSpec(document, document)": lambda: ProtocolSpec(released.document, released.document), "SpecSeat('A')": lambda: SpecSeat("A"),
                  "Gates(quorum=2)": lambda: Gates(quorum=2), "Gates(2, 0, 1)": lambda: Gates(2, 0, 1), "Gates(2, quorum=2)": lambda: Gates(2, quorum=2),
                  "Stage()": lambda: Stage(), "verify_spec()": lambda: verify_spec(), "verify_spec(pin, SPECS, SPECS)": lambda: verify_spec(released.pin, SPECS, SPECS),
                  "verify_spec(pin, mode=...)": lambda: verify_spec(released.pin, mode="simulated")}
    wrapped = {"card_sha256()": lambda: card_sha256(), "card_sha256(card, card)": lambda: card_sha256(NEUTRAL, NEUTRAL), "spec_document()": lambda: spec_document(),
               "registry_with()": lambda: registry_with(), "current_spec()": lambda: current_spec(), "current_spec(depth, depth)": lambda: current_spec("quick", "quick"),
               "pinned_spec()": lambda: pinned_spec(), "pinned_spec(pin, mode=...)": lambda: pinned_spec(released.pin, mode="simulated"),
               "ProtocolSpec.stage()": lambda: released.stage(), "ProtocolSpec.stage(name, name)": lambda: released.stage("opening", "opening")}
    outcomes = {}
    for label, call in {**mismatched, **wrapped}.items():
        try:
            call()
            outcomes[label] = "returned"
        except Exception as error:  # noqa: BLE001 - the exception's type is the finding
            outcomes[label] = type(error).__name__
    assert outcomes == {**dict.fromkeys(mismatched, "TypeError"), **dict.fromkeys(wrapped, "SpecError")}


@pins("card-hash", "registry-with", "current")
def test_a_lens_card_of_another_type_or_a_changed_card_is_refused():
    changed = SeatCard(NEUTRAL.lens, NEUTRAL.version, NEUTRAL.text + " More.", NEUTRAL.findings)
    assert card_sha256(changed) != NEUTRAL_CARD_SHA256
    with pytest.raises(SpecError):
        card_sha256(object.__new__(SeatCard))

    class CardShaped:
        lens, version, text, findings = NEUTRAL.lens, NEUTRAL.version, NEUTRAL.text, NEUTRAL.findings
    with pytest.raises(SpecError):
        card_sha256(CardShaped())
    with pytest.raises(SpecError):
        current_spec("standard")
    assert isinstance(SPECS, Mapping) and isinstance(CURRENT_SPECS, Mapping)
    with pytest.raises(TypeError):
        SPECS["x"] = SPECS[V1]


@pins("document", "canonical", "spec-fails-closed")
@settings(max_examples=300, derandomize=True, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(st.data())
def test_any_edit_of_a_released_document_is_refused_with_spec_error_or_is_a_valid_document(data):
    document = SPECS[V1].document
    start = data.draw(st.integers(0, len(document)))
    end = data.draw(st.integers(start, min(len(document), start + 12)))
    edited = document[:start] + data.draw(st.text(st.sampled_from('{}[]":,0123456789-abcdeftrunlsAEQ \\u\ud800'), max_size=8)) + document[end:]
    try:
        built = ProtocolSpec(edited)
    except SpecError:
        return
    assert built.document == edited == spec_document(json.loads(edited)) and verify_spec(built.pin, registry_with({}, built))
