"""Register checks closed by Council-Quick, the first runnable council (rd-7-quick-executor; IMPROVEMENT_PLAN 6, Phase 1).

Each class (b) finding below closes on a council-v1 meeting started through the real preflight and Start routes, or seeded
as Start leaves a run, and run by the real worker, T3 advance and publication with scripted seats and, since
rd-8-record-minutes-replays, a scripted clerk. The legacy code each
finding names is not patched (REGISTER.md, "Superseded findings and their legacy checks"). The item's full acceptance
suites are backend/tests/council/test_quick_e2e.py, test_council_spec_use.py, test_council_state.py and
test_council_contract.py.
"""

from __future__ import annotations

import hashlib
import json
import re

from fastapi.testclient import TestClient
import pytest

from audit_register import assert_corrected, finding
from backend.tests.council.code_support import HOLDER, configuration_uses, council_modules, lint
from backend.tests.council.meeting_support import (answers, application, attempts, copied, council_run_configuration, drain, frame_and_pack,
                                                   legacy_run_configuration, registry, scripts, seed, start, steps)
from round_robin.database.council_models import CouncilCell, CouncilDecision, CouncilPosition
from round_robin.database.models import Run
from round_robin.deliberation import spec as spec_module
from round_robin.deliberation.packets import NEUTRAL
from round_robin.deliberation.quotes import HANDLE
from round_robin.deliberation.schemas import LAST, MINUTES, OPENING, VERDICTS, schema, schema_bytes
from round_robin.deliberation.simulator import ScriptedSeat
from round_robin.deliberation.spec import PIN_KEYS, SPECS, ProtocolSpec, current_spec, pinned_spec, registry_with, spec_document
from round_robin.providers.scripted_council import CLERK


@pytest.fixture
def app(tmp_path):
    made = application(tmp_path)
    yield made
    made.state.session_factory.kw["bind"].dispose()


@finding("complexity-metrics-6")
def test_a_council_meeting_runs_exactly_the_limits_its_pinned_spec_states(app, monkeypatch):
    """The audit's probe tightened the hashed POLICY's request bound to 30 s and saw the worker still send 90 s requests,
    with the policy's limits re-typed as literals in 11 files. A council opening and the clerk's minutes take their effort,
    output cap and time ceiling from the spec their run pins: a released variant with other values is what each is sent
    with, no council module restates a spec limit, and a run keeps its pinned spec when a new version is released."""
    quick = current_spec("quick")
    document = json.loads(quick.document)
    limits = {"opening": {"effort": "medium", "max_output_tokens": 12_345, "ceiling_seconds": 77},
              "minutes": {"effort": "high", "max_output_tokens": 2_345, "ceiling_seconds": 33}}
    variant = ProtocolSpec(spec_document({**document, "spec_id": "council-quick-v901", "stages": [{**stage, **limits[stage["stage"]]} for stage in document["stages"]]}))
    monkeypatch.setattr(spec_module, "SPECS", registry_with(SPECS, variant))
    factory = app.state.session_factory
    adapters = registry(scripts("BBA"))
    run_id = seed(factory, {**council_run_configuration(), **variant.pin})
    drain(factory, adapters)
    sent = [request for adapter in adapters.values() for request in adapter.requests]
    assert sorted(request.stage for request in sent) == ["minutes", "opening", "opening", "opening"]
    assert_corrected(all((request.reasoning_effort, request.max_output_tokens, request.timeout_seconds) == tuple(limits[request.stage].values()) for request in sent),
                     "a request is not sent the effort, output cap and time ceiling its pinned spec states")
    assert_corrected(lint(council_modules()) == [], "a council module restates a numeric limit of the spec")
    with factory() as session:
        configuration = session.get(Run, run_id).configuration
    newer = ProtocolSpec(spec_document({**document, "spec_id": "council-quick-v902"}))
    monkeypatch.setattr(spec_module, "SPECS", registry_with(spec_module.SPECS, newer))
    assert_corrected(pinned_spec(configuration) == variant and pinned_spec(configuration).spec_hash == variant.spec_hash,
                     "a run does not keep its pinned spec once a new version is released")


@finding("complexity-metrics-7")
def test_a_council_meeting_keeps_its_state_in_typed_tables_and_adds_only_its_pin_to_the_configuration(app):
    """The audit counted 63 configuration keys written from 25 files and 74 whole-blob rewrites of the run's untyped JSON
    state. A council meeting's configuration is the legacy one with its spec's pin added and its protocol named
    council-v1; a meeting that completes writes nothing to it from Start to its end; its frame, seats, cells, positions
    and decision are rows; and the council code names a run's configuration only inside CouncilRunState."""
    factory = app.state.session_factory
    with TestClient(app) as client:
        run = start(client)
        with factory() as session:
            at_start = session.get(Run, run["id"]).configuration
        drain(factory, registry(scripts("BBA")))
    with factory() as session:
        at_end = session.get(Run, run["id"]).configuration
        decided = session.get(CouncilDecision, (run["id"], 1))
        position = session.get(CouncilPosition, (run["id"], "A", 1, "O2"))
        cell = session.get(CouncilCell, (run["id"], "A", 1, "O3", "K3"))
    assert decided is not None and position is not None and cell is not None
    legacy = legacy_run_configuration()
    added = set(at_start) - set(legacy) - {"input_manifest", "reuse_manifest"}
    # The one legacy key whose value changes is the protocol's name, council-v1 (api/preflight.py council_configuration).
    changed = {key: at_start[key] for key in set(legacy) & set(at_start) if at_start[key] != legacy[key]}
    assert_corrected(added == set(PIN_KEYS) and changed == {"protocol": "council-v1"} and at_end == at_start,
                     f"a council meeting writes run state into its configuration: {sorted(added)}, {sorted(changed)}")
    uses = [use for name, path in council_modules().items() for use in configuration_uses(name, path.read_text(encoding="utf-8"))]
    assert_corrected(uses == [], f"council code reads a run's configuration outside {HOLDER[1]}: {uses}")
    assert_corrected((decided.status, position.rank, cell.verdict) == ("majority", 1, "fail"), "the meeting's state is not in the council's typed tables")


@finding("real-llm-robustness-9")
def test_a_seat_citing_an_absent_handle_keeps_its_contribution_and_packets_hold_no_decoys(app):
    """The audit's probe found an 'evidence_'-shaped decoy and user aliases in the packet it dumped, no enum on any ID,
    and one unknown reference rejecting the whole contribution. A council seat that cites E99, a well-formed handle its packet does
    not hold, keeps its opening: that cell's basis is unsupported and the salvage is recorded; and the packets, the clerk's
    among them, hold no long hex string and no handle-shaped text that is not one of their own handles."""
    frame, pack = frame_and_pack()
    texts = {letter: ScriptedSeat(letter, script, index).opening(frame, pack, NEUTRAL) for index, (letter, script) in enumerate(sorted(scripts("BBA").items()))}
    answer = json.loads(texts["A"])
    index = next(place for place, cell in enumerate(answer["cells"]) if (cell["option"], cell["criterion"]) == ("O1", "K3"))
    answer["cells"][index]["quotes"].append({"evidence": "E99", "text": "Installation is included at no extra cost."})
    texts["A"] = json.dumps(answer)
    factory = app.state.session_factory
    with TestClient(app) as client:
        run = start(client)
        drain(factory, answers(texts))
    opening = steps(factory, run["id"])["A"]
    with factory() as session:
        cell = session.get(CouncilCell, (run["id"], "A", 1, "O1", "K3"))
    assert_corrected(opening.status == "succeeded" and opening.result_json["salvage"]["rules"].get("unknown_handle") == 1
                     and f"$.cells[{index}]" in opening.result_json["salvage"]["unsupported"] and cell.evidence == "unverified",
                     "a seat that cites a handle its packet does not hold loses its contribution, or that basis is not marked unsupported")
    scope, sent = {*frame.alternatives, *frame.criterion_ids, *(item.handle for item in pack.items)}, attempts(factory, run["id"])
    assert [attempt.request_json["contract"] for attempt in sent] == [OPENING] * 3 + [MINUTES]
    for attempt in sent:
        text = " ".join(attempt.request_json.values())
        assert_corrected(re.search(r"[0-9a-f]{32,}", text) is None and {match.group() for match in HANDLE.finditer(text)} <= scope,
                         "a packet holds a long hex ID or a handle-shaped decoy")


@finding("prompt-context-engineering-7")
def test_each_seat_is_sent_one_described_analysis_first_contract_that_the_worker_enforces(app):
    """The audit's probe counted one semantic description among 43 properties, and verdicts before analysis. Each council
    seat is sent rr_opening_v1 and the clerk rr_minutes_v1, each pinned by its hash in the spec, each of whose fields
    describes its effect and whose verdicts come after the analysis; and the worker, not the adapter, salvages the answer:
    a field the contract does not have is dropped and recorded."""
    for name, contract_name in (("opening", OPENING), ("minutes", MINUTES)):
        stage, contract = current_spec("quick").stage(name), schema(contract_name)
        nodes = [contract, *(value for value in contract["$defs"].values() if value.get("type") == "object")]
        described = all(isinstance(item.get("description"), str) and item["description"].strip() for node in nodes for item in node["properties"].values())
        ordered = all(list(value["properties"])[-len(VERDICTS[key]):] == list(VERDICTS[key]) for key, value in contract["$defs"].items() if key in VERDICTS)
        assert_corrected(described and ordered and list(contract["properties"])[-len(LAST[contract_name]):] == list(LAST[contract_name])
                         and stage.contract == contract_name and hashlib.sha256(schema_bytes(contract_name)).hexdigest() == stage.contract_sha256,
                         f"the {name} contract lacks a field's description, puts a verdict before its analysis, or is not pinned in the spec")
    frame, pack = frame_and_pack()
    texts = {letter: json.dumps({**json.loads(ScriptedSeat(letter, script, index).opening(frame, pack, NEUTRAL)), "confidence_percent": 80})
             for index, (letter, script) in enumerate(sorted(scripts("BBA").items()))}
    texts[CLERK] = lambda request: json.dumps({**json.loads(copied(request)), "confidence_percent": 80})
    factory = app.state.session_factory
    with TestClient(app) as client:
        run = start(client)
        drain(factory, answers(texts))
    sent = attempts(factory, run["id"])
    assert_corrected([attempt.request_json["contract"] for attempt in sent] == [OPENING] * 3 + [MINUTES],
                     "a seat is sent another contract than rr_opening_v1, or the clerk another than rr_minutes_v1")
    assert_corrected(all(step.result_json["salvage"]["rules"].get("stray_field") == 1 for step in steps(factory, run["id"]).values()),
                     "the worker does not enforce the contract on an adapter's answer")
