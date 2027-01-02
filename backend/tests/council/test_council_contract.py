"""Each seat, and the clerk, answers one pinned contract, and the worker enforces it whatever adapter answers
(rd-7-quick-executor acceptance 7 and 8; real-llm-robustness-9, prompt-context-engineering-7): among them, each seat's
claim is refused alone when its packet, vendor or letter was changed, and a request's own output cap and effort reach each
vendor's body. The meetings run the current spec, council-quick-v2."""

from __future__ import annotations

import hashlib
import json
import re

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from backend.tests.council.documented import pins
from backend.tests.council.meeting_support import (Vendors, answers, application, attempts, brief, council_run_configuration, drain, frame_and_pack,
                                                   fund, live_configuration, registry, scripts, seed, start, steps)
from round_robin.database.council_models import CouncilCell
from round_robin.database.models import BudgetOperation, ReportVersion, Run, Step
from round_robin.deliberation.packets import NEUTRAL
from round_robin.deliberation.quotes import HANDLE
from round_robin.deliberation.schemas import LAST, MINUTES, OPENING, VERDICTS, schema, schema_bytes
from round_robin.deliberation.simulator import ScriptedSeat
from round_robin.deliberation.spec import current_spec
from round_robin.orchestration import configuration as frozen_configuration
from round_robin.providers.base import PROVIDERS

QUICK = current_spec("quick")


@pytest.fixture
def app(tmp_path):
    made = application(tmp_path)
    yield made
    made.state.session_factory.kw["bind"].dispose()


def seat_texts(tops: str = "BBA") -> dict[str, str]:
    """What the scripted seats of scripts(tops) write on the sample brief, by letter."""
    frame, pack = frame_and_pack()
    return {letter: ScriptedSeat(letter, script, index).opening(frame, pack, NEUTRAL) for index, (letter, script) in enumerate(sorted(scripts(tops).items()))}


def with_absent_handle(text: str) -> tuple[str, int]:
    """``text`` with a quote of E99, a well-formed handle the sample brief's packet does not hold, added to its first cell
    on O1 and K3 (which also quotes a verifiable owner's fact); and that cell's index."""
    answer = json.loads(text)
    index = next(place for place, cell in enumerate(answer["cells"]) if (cell["option"], cell["criterion"]) == ("O1", "K3"))
    answer["cells"][index]["quotes"].append({"evidence": "E99", "text": "Installation is included at no extra cost."})
    return json.dumps(answer), index


@pins("adr-unsupported-cell")
def test_a_seat_citing_a_handle_absent_from_its_packet_keeps_its_contribution_with_that_basis_unsupported_and_the_salvage_recorded(app):
    factory = app.state.session_factory
    texts = seat_texts()
    texts["A"], index = with_absent_handle(texts["A"])
    with TestClient(app) as client:
        run = start(client)
        drain(factory, answers(texts))
        content = client.get(f"/api/runs/{run['id']}/decision").json()
    opening = steps(factory, run["id"])["A"]
    assert opening.status == "succeeded"
    salvaged = opening.result_json["salvage"]
    assert salvaged["rules"].get("unknown_handle") == 1 and f"$.cells[{index}]" in salvaged["unsupported"]
    assert "E99" in salvaged["repair"]
    with factory() as session:
        cell = session.get(CouncilCell, (run["id"], "A", 1, "O1", "K3"))
        other = session.get(CouncilCell, (run["id"], "B", 1, "O1", "K3"))
    assert (cell.evidence, cell.party) == ("unverified", "unbound") and other.evidence == "verified"
    assert ["A", "O1", "K3", "raised without evidence"] in content["decision"]["set_aside"]
    assert content["decision"]["status"] == "majority" and content["seats"][0]["voted"] is True


def test_the_packets_carry_no_long_hex_ids_and_no_id_shaped_decoys(app):
    factory = app.state.session_factory
    with TestClient(app) as client:
        run = start(client)
        drain(factory, registry(scripts("BBA")))
    with factory() as session:
        saved = session.get(Run, run["id"])
        identities = {saved.id, saved.meeting_id, saved.owner_id, saved.preflight_id}
    frame, pack = frame_and_pack()
    scope = {*frame.alternatives, *frame.criterion_ids, *(item.handle for item in pack.items)}
    legacy = {item["id"] for item in brief()["options"]} | {item["id"] for item in brief()["hard_requirements"]} | {item["id"] for item in brief()["preferences"]}
    legacy |= {line[key] for option in brief()["options"] for line in option["cost_components"] for key in ("id", "source_ref")}
    assert len(attempts(factory, run["id"])) == 4
    for attempt in attempts(factory, run["id"]):
        sent = attempt.request_json
        text = " ".join(sent.values())
        assert set(sent) == {"stage", "contract", "instructions", "context", "task"}
        assert re.search(r"[0-9a-f]{32,}", text) is None
        assert not [word for word in re.findall(r"\w+", text) if word.endswith("_id")]
        assert not [identity for identity in identities | {attempt.step_id} | legacy if identity in text]
        assert {match.group() for match in HANDLE.finditer(text)} <= scope


@pytest.mark.parametrize("name", [OPENING, MINUTES])
def test_each_seat_and_the_clerk_are_sent_their_contract_pinned_by_hash_in_the_spec_with_a_description_on_each_field_and_analysis_before_verdict(app, name):
    assert [(stage.stage, stage.contract, hashlib.sha256(schema_bytes(stage.contract)).hexdigest() == stage.contract_sha256) for stage in QUICK.stages] == [
        ("opening", OPENING, True), ("minutes", MINUTES, True)]
    contract = schema(name)

    def objects(node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                yield node
            for child in node.values():
                yield from objects(child)
        elif isinstance(node, list):
            for child in node:
                yield from objects(child)

    found = list(objects(contract))
    assert len(found) == 1 + sum(value.get("type") == "object" for value in contract["$defs"].values())
    for node in found:
        names = list(node["properties"])
        assert all(isinstance(item.get("description"), str) and item["description"].strip() for item in node["properties"].values()), names
        definition = next((name for name, value in contract["$defs"].items() if value is node), None)
        verdicts = VERDICTS.get(definition, ())
        assert names[len(names) - len(verdicts):] == list(verdicts)
    assert list(contract["properties"])[-len(LAST[name]):] == list(LAST[name])
    factory = app.state.session_factory
    with TestClient(app) as client:
        run = start(client)
        drain(factory, registry(scripts("BBA")))
    sent = [attempt.request_json for attempt in attempts(factory, run["id"])]
    assert sorted((packet["stage"], packet["contract"]) for packet in sent) == [("minutes", MINUTES), *[("opening", OPENING)] * 3]
    assert all(f"contract {packet['contract']}" in packet["instructions"] for packet in sent)


def live_meeting(app, monkeypatch, answer) -> tuple[str, Vendors]:
    real = frozen_configuration.verify_frozen_configuration
    monkeypatch.setattr(frozen_configuration, "verify_frozen_configuration",
                        lambda run, **kwargs: None if run.configuration.get("mode") == "live" else real(run, **kwargs))
    factory = app.state.session_factory
    configuration = live_configuration()
    vendors = Vendors(answer)
    run_id = seed(factory, configuration, suffix="live")
    fund(factory)
    drain(factory, vendors.registry(configuration))
    return run_id, vendors


@pins("adr-salvage-worker")
def test_scripted_simulated_and_http_adapters_meet_the_one_contract_enforced_in_the_worker(app, monkeypatch):
    texts = seat_texts()
    stray = {letter: json.dumps({**json.loads(text), "confidence_percent": 80}) for letter, text in texts.items()}
    factory = app.state.session_factory
    # A registry double that answers these texts (meeting_support.Answers); rd-5's scripted seats are in
    # test_council_records.py's stray-fields test.
    scripted = seed(factory, council_run_configuration(), suffix="scripted")
    drain(factory, answers(stray))
    # The HTTP adapters, each vendor behind a MockTransport answering each seat with seat A's text.
    live, vendors = live_meeting(app, monkeypatch, lambda provider, body: stray["A"])
    # The simulated advisers, when no adapter is given.
    simulated = seed(factory, council_run_configuration(), suffix="simulated")
    drain(factory, None)
    records = {}
    for name, run_id in (("scripted", scripted), ("http", live), ("simulated", simulated)):
        with factory() as session:
            assert session.get(Run, run_id).status == "completed", name
        records[name] = {letter: step.result_json["salvage"]["rules"] for letter, step in steps(factory, run_id).items()}
    assert records["scripted"]["A"] == records["http"]["A"] and records["http"]["A"]["stray_field"] == 1
    assert all("stray_field" not in rules for rules in records["simulated"].values())
    assert {slot: step.result_json["simulated"] for slot, step in steps(factory, live).items()} == {"A": False, "B": False, "C": False, "clerk": False}
    assert len(vendors.bodies) == 4 and {provider for provider, _ in vendors.bodies} == {"openai", "anthropic", "google"}
    sent = [json.dumps(body) for _, body in vendors.bodies]
    assert [[json.dumps(schema(name)) in text and name in text for name in (OPENING, MINUTES)] for text in sent] == [*[[True, False]] * 3, [False, True]]


@pins("adr-salvage-worker")
def test_an_answer_salvage_does_not_keep_fails_its_seat_in_the_worker_not_in_the_http_adapter(app, monkeypatch):
    run_id, vendors = live_meeting(app, monkeypatch, lambda provider, body: "I recommend Option B." if provider == "google" else seat_texts()["A"])
    factory = app.state.session_factory
    failed = [step for step in steps(factory, run_id).values() if step.status == "failed"]
    assert len(failed) == 1 and failed[0].provider == "google" and failed[0].error_code == "answer_not_kept"
    response = next(attempt.response_json for attempt in attempts(factory, run_id) if attempt.step_id == failed[0].id)
    assert response["error_code"] == "answer_not_kept" and response["salvage"]["rules"] == {"not_json": 1}
    with factory() as session:
        assert (session.get(Run, run_id).status, session.get(Run, run_id).stop_reason) == ("completed_with_limitations", "openings_incomplete")


@pins("receipt-record")
def test_a_receipt_saved_again_after_a_database_error_keeps_the_cost_the_request_id_and_the_salvage_of_an_answer_not_kept(app, monkeypatch):
    # The first write of an attempt's response fails once, so that receipt is rolled back and saved again from the answer
    # that arrived (docs/FAILURE_HANDLING.md JOB-02): its attempt and ledger row settle as the other two seats' do, no call is
    # sent again, and at each try the circuit hears that the provider answered (docs/adr/0020).
    from sqlalchemy import event
    from sqlalchemy.exc import OperationalError
    from round_robin.worker import tasks
    factory = app.state.session_factory
    engine, real, failed, heard = factory.kw["bind"], tasks.record_outcome, [], []

    def fail_once(connection, cursor, statement, parameters, context, executemany):
        if not failed and statement.startswith("UPDATE attempts") and "response_json" in statement:
            failed.append(statement)
            raise OperationalError("synthetic response write outage", {}, Exception("synthetic"))

    def hearing(session, run, provider, failure=None, **keywords):
        heard.append(failure)
        return real(session, run, provider, failure, **keywords)

    monkeypatch.setattr(tasks, "record_outcome", hearing)
    event.listen(engine, "before_cursor_execute", fail_once)
    try:
        run_id, vendors = live_meeting(app, monkeypatch, lambda provider, body: "I recommend Option B.")
    finally:
        event.remove(engine, "before_cursor_execute", fail_once)
    found = {}
    with factory() as session:
        for attempt in attempts(factory, run_id):
            ledger, response = session.get(BudgetOperation, attempt.id), attempt.response_json
            found[attempt.provider] = (attempt.status, attempt.usage_certainty, attempt.settled_usd, attempt.provider_request_id, response["error_code"],
                                       response.get("salvage", {}).get("rules"), ledger.status, ledger.settled_usd)
    assert found == {provider: ("failed", "reported", "0.01", identity, "answer_not_kept", {"not_json": 1}, "settled", "0.01")
                     for provider, identity in (("openai", "resp_council"), ("anthropic", "msg_council"), ("google", "g_council"))}
    assert (len(failed), len(vendors.bodies), heard) == (1, 3, [None] * 4)


@pins("claim-adapter", "doc-readme")
def test_a_live_council_meeting_with_no_adapter_given_is_sent_to_the_configured_http_adapters(app, monkeypatch):
    real = frozen_configuration.verify_frozen_configuration
    monkeypatch.setattr(frozen_configuration, "verify_frozen_configuration",
                        lambda run, **kwargs: None if run.configuration.get("mode") == "live" else real(run, **kwargs))
    from round_robin.worker import tasks
    asked = []
    configured = tasks.configured_provider
    monkeypatch.setattr(tasks, "configured_provider", lambda provider, configuration: (asked.append(provider), configured(provider, configuration))[1])
    factory = app.state.session_factory
    run_id = seed(factory, live_configuration(), suffix="configured")
    fund(factory)
    drain(factory, None)
    # No key is set in the test environment, so each configured HTTP adapter refuses before sending; each seat fails. Each
    # seat asked for its own vendor's adapter.
    assert {step.error_code for step in steps(factory, run_id).values()} == {"provider_configuration_invalid"}
    assert sorted(asked) == sorted(step.provider for step in steps(factory, run_id).values()) == ["anthropic", "google", "openai"]
    with factory() as session:
        assert (session.get(Run, run_id).status, session.get(Run, run_id).stop_reason) == ("failed", "insufficient_openings")


@pins("claim-refused", "receipt-error")
def test_the_worker_keeps_a_paid_receipt_when_salvage_raises_and_refuses_a_state_that_fails_to_load(app, monkeypatch):
    from round_robin.orchestration import council_steps
    factory = app.state.session_factory
    monkeypatch.setattr(council_steps, "salvage", lambda *arguments: (_ for _ in ()).throw(RuntimeError("salvage raised")))
    from round_robin.worker import tasks
    monkeypatch.setattr(tasks, "kept_opening", council_steps.kept_opening)
    run_id = seed(factory, council_run_configuration(), suffix="salvage")
    drain(factory, registry(scripts("BBA")))
    assert {step.error_code for step in steps(factory, run_id).values()} == {"answer_not_kept"}
    assert all(attempt.usage_certainty == "reported" for attempt in attempts(factory, run_id))
    monkeypatch.undo()
    run_id = seed(factory, council_run_configuration(), suffix="state")
    from round_robin.orchestration.admission import lock_work_run
    from round_robin.orchestration.controller import advance_run
    with factory() as session, session.begin():
        advance_run(session, lock_work_run(session, run_id))
    with factory.begin() as session:
        run = session.get(Run, run_id)
        run.input_snapshot = {**run.input_snapshot, "question": "A question the frame rows do not hold."}
    from round_robin.worker.tasks import execute_step
    assert execute_step(steps(factory, run_id)["A"].id, session_factory=factory, adapter_registry=registry(scripts("BBA")))["code"] == "invalid_frozen_inputs"
    with factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stop_reason) == ("failed", "report_publication_blocked")
    assert {letter: step.error_code for letter, step in steps(factory, run_id).items()} == {"A": "invalid_frozen_inputs", "B": "report_publication_blocked",
                                                                                           "C": "report_publication_blocked"}
    # A step the run's state does not plan, its seat letter or its provider changed by hand, is refused the same way.
    for suffix, change in (("letter", {"role_slot_id": "E"}), ("vendor", {"provider": PROVIDERS[0]})):
        run_id = seed(factory, council_run_configuration(), suffix=suffix)
        with factory() as session, session.begin():
            advance_run(session, lock_work_run(session, run_id))
        changed = steps(factory, run_id)["C"].id
        with factory.begin() as session:
            for name, value in change.items():
                setattr(session.get(Step, changed), name, value)
        assert execute_step(changed, session_factory=factory, adapter_registry=registry(scripts("BBA")))["code"] == "invalid_frozen_inputs", suffix
        with factory() as session:
            assert session.get(Step, changed).error_code == "invalid_frozen_inputs" and attempts(factory, run_id) == []


@pins("claim-floor", "claim-timeout", "adr-send-task-time", "adr-send-floor")
def test_a_short_task_yields_an_opening_and_a_task_with_less_time_than_the_ceiling_sends_it_with_its_own(app):
    import time
    from round_robin.worker.app import CLEANUP_SECONDS, MODEL_CALL_SOFT_TIME_LIMIT, PERSISTENCE_SECONDS
    from round_robin.worker.tasks import execute_step
    from round_robin.orchestration.admission import lock_work_run
    from round_robin.orchestration.controller import advance_run
    factory = app.state.session_factory
    run_id = seed(factory, council_run_configuration())
    with factory() as session, session.begin():
        advance_run(session, lock_work_run(session, run_id))
    openings = steps(factory, run_id)
    adapters = registry(scripts("BBA"))
    budget = MODEL_CALL_SOFT_TIME_LIMIT - PERSISTENCE_SECONDS - CLEANUP_SECONDS
    assert execute_step(openings["A"].id, session_factory=factory, adapter_registry=adapters, task_started=time.monotonic() - budget)["status"] == "task_time_wait"
    began = time.monotonic()
    assert execute_step(openings["A"].id, session_factory=factory, adapter_registry=adapters, task_started=began - budget + 100)["status"] == "persisted"
    sent = [request for adapter in adapters.values() for request in adapter.requests]
    # The task's 100 seconds, less what the claim took: a bound measured after the read (docs/adr/0101).
    assert len(sent) == 1 and 100 - (time.monotonic() - began) <= sent[0].timeout_seconds <= 100


def test_a_vendors_error_response_to_a_council_request_fails_only_that_seat(app, monkeypatch):
    real = frozen_configuration.verify_frozen_configuration
    monkeypatch.setattr(frozen_configuration, "verify_frozen_configuration",
                        lambda run, **kwargs: None if run.configuration.get("mode") == "live" else real(run, **kwargs))
    import httpx
    factory = app.state.session_factory
    configuration = live_configuration()
    texts = seat_texts()
    vendors = Vendors(lambda provider, body: texts["A"])
    adapters = vendors.registry(configuration)
    # Anthropic's documented refusal of an output schema (providers/error_classifier.py schema_rejection), and another 400.
    refusals = {"refused": {"type": "error", "error": {"type": "invalid_request_error", "message": "Schema is too complex for compilation."}},
                "rejected": {"type": "error", "error": {"type": "invalid_request_error", "message": "output_config.format.schema: unsupported keyword"}}}
    refusing = refusals["refused"]

    def handle(request):
        return httpx.Response(400, json=refusing)

    adapters["anthropic"] = vendors.adapter("anthropic", configuration)
    adapters["anthropic"].transport = httpx.MockTransport(handle)
    for suffix, code in (("refused", "provider_schema_rejected"), ("rejected", "provider_rejected_request")):
        refusing = refusals[suffix]
        run_id = seed(factory, configuration, suffix=suffix)
        fund(factory)
        drain(factory, adapters)
        openings = steps(factory, run_id)
        assert openings["B"].status == "failed" and openings["B"].provider == "anthropic" and {openings["A"].status, openings["C"].status} == {"succeeded"}
        # One call, not retried: the vendor's refusal of the contract's own schema is provider_schema_rejected (providers/http.py
        # _http_failure), and another 400 keeps its own class.
        assert (openings["B"].error_code, openings["B"].calls) == (code, 1), suffix
        with factory() as session:
            assert session.get(Run, run_id).stop_reason == "openings_incomplete"
            content = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id)).content
        # A live meeting's decision is published as not simulated.
        assert content["simulated"] is False, suffix


def test_an_openai_probe_recorded_for_the_legacy_schema_sends_no_length_keyword_in_a_council_schema():
    """ADR 0021: OpenAI is sent minLength and maxLength only in the very schema a recorded probe accepted. A probe recorded
    for the legacy wire schema leaves a council opening's schema as the plain OpenAI profile gives it; and no council
    contract holds a length keyword, so both OpenAI profiles give each contract's schema alike."""
    from round_robin.deliberation.schemas import CONTRACTS
    from round_robin.providers.http import HTTPProvider, _output_schema
    from round_robin.providers.scripted_council import CouncilRequest
    from round_robin.providers.structured import allowlisted_schema, schema_digest
    configuration = live_configuration()
    configuration["capabilities"]["openai"]["schema_acceptance"] = {
        "model": configuration["models"]["openai"], "keywords": ["minLength", "maxLength"], "verified_at": "2026-12-16T00:00:00+00:00",
        "schema_sha256": schema_digest(allowlisted_schema(_output_schema(), "openai-length-keywords")), "evidence_version": "synthetic-acceptance-probe"}
    adapter = HTTPProvider("openai", configuration, api_key="synthetic-key")
    assert adapter.schema_profile() == "openai-length-keywords"
    frame, pack = frame_and_pack()
    _, _, body = adapter._payload(CouncilRequest("run_x", "step_x", "opening", "A", frame, pack, 16_000, 60, reasoning_effort="low"))
    sent = body["text"]["format"]["schema"]
    assert sent == allowlisted_schema(schema(OPENING), "openai") and "minLength" not in json.dumps(sent) and "maxLength" not in json.dumps(sent)
    assert all(allowlisted_schema(schema(name), "openai") == allowlisted_schema(schema(name), "openai-length-keywords") for name in CONTRACTS)


@pins("council-payload", "body", "adr-legacy-layout")
def test_a_council_request_is_sent_its_packets_text_and_contract_and_body_sends_no_effort_field_for_none():
    from round_robin.providers.http import HTTPProvider
    from round_robin.providers.scripted_council import CouncilRequest
    from round_robin.providers.structured import allowlisted_schema, schema_profile
    configuration = live_configuration()
    frame, pack = frame_and_pack()
    request = CouncilRequest("run_x", "step_x", "opening", "A", frame, pack, 16_000, 60, reasoning_effort="low")
    view = request.packet()
    places = {"openai": lambda body: (body["instructions"], body["input"][0]["content"], body["text"]["format"]["schema"], body["max_output_tokens"]),
              "anthropic": lambda body: (body["system"], body["messages"][0]["content"], body["output_config"]["format"]["schema"], body["max_tokens"]),
              "google": lambda body: (body["systemInstruction"]["parts"][0]["text"], body["contents"][0]["parts"][0]["text"],
                                      body["generationConfig"]["responseJsonSchema"], body["generationConfig"]["maxOutputTokens"])}
    efforts = {"openai": lambda body: body.get("reasoning"), "anthropic": lambda body: (body.get("thinking"), body["output_config"].get("effort")),
               "google": lambda body: body["generationConfig"].get("thinkingConfig")}
    found = {}
    for provider in PROVIDERS:
        adapter = HTTPProvider(provider, configuration, api_key="synthetic-key")
        _, _, body = adapter._council_payload(request)
        expected_schema = allowlisted_schema(schema(OPENING), schema_profile(provider, adapter.model))
        assert places[provider](body) == (view["instructions"], f"{view['context']}\n\n{view['task']}", expected_schema, adapter.output_tokens(request)), provider
        none = adapter._body("Instructions.", "The packet.", {"type": "object"}, 100, None)[2]
        low = adapter._body("Instructions.", "The packet.", {"type": "object"}, 100, "low")[2]
        found[provider] = (efforts[provider](none), efforts[provider](low), places[provider](none)[:2])
    assert found == {"openai": (None, {"effort": "low"}, ("Instructions.", "The packet.")),
                     "anthropic": ((None, None), ({"type": "adaptive"}, "low"), ("Instructions.", "The packet.")),
                     "google": (None, {"thinkingLevel": "LOW"}, ("Instructions.", "The packet."))}


def test_a_council_answer_whose_connection_cleanup_fails_after_its_whole_body_arrived_is_kept_unvalidated():
    import httpcore
    from backend.tests.council.meeting_support import envelope
    from round_robin.providers.http import HTTPProvider
    from round_robin.providers.scripted_council import CouncilRequest
    from round_robin.providers.transport import DeadlineHTTPTransport
    text = seat_texts()["A"]

    class Body:
        def __iter__(self):
            yield json.dumps(envelope("openai", text)).encode()

        def close(self):
            pass

    class Pool:
        def handle_request(self, request):
            return httpcore.Response(200, headers=[(b"x-request-id", b"req_synthetic")], content=Body())

        def close(self):
            raise httpcore.ReadError("connection cleanup failed")

    transport = DeadlineHTTPTransport(10_000_000_000)
    transport.pool.close()
    transport.pool = Pool()
    frame, pack = frame_and_pack()
    adapter = HTTPProvider("openai", live_configuration(), api_key="synthetic-key", transport=transport)
    result = adapter.generate(CouncilRequest("run_x", "step_x", "opening", "A", frame, pack, 16_000, 60))
    assert (result.output, result.raw_text, result.simulated, result.actual_provider, result.provider_request_id) == (None, text, False, "openai", "req_synthetic")


@pins("claim-refused", "request-packet")
def test_each_seat_alone_is_refused_at_its_claim_when_its_packet_vendor_or_letter_was_changed(app):
    # For each seat and each change, on a run of its own: the claim refuses that seat's step before anything is sent. A
    # changed packet or vendor ends the meeting at once, every other opening skipped with the same code; a changed letter
    # names no seat of the state, so the finalize that follows cannot list the meeting's seats and stops only this run
    # (report_publication_blocked).
    from round_robin.orchestration.admission import lock_work_run
    from round_robin.orchestration.controller import advance_run
    from round_robin.worker.tasks import execute_step
    factory = app.state.session_factory
    found = {}
    for letter in "ABC":
        for change in ("packet", "vendor", "letter"):
            run_id = seed(factory, council_run_configuration(), suffix=f"{letter.lower()}_{change}")
            with factory() as session, session.begin():
                advance_run(session, lock_work_run(session, run_id))
            target = steps(factory, run_id)[letter].id
            with factory.begin() as session:
                step = session.get(Step, target)
                if change == "packet":
                    step.packet_sha256 = "0" * 64
                elif change == "vendor":
                    step.provider = next(provider for provider in PROVIDERS if provider != step.provider)
                else:
                    step.role_slot_id = "E"
            adapters = registry(scripts("BBA"))
            answer = execute_step(target, session_factory=factory, adapter_registry=adapters)
            with factory() as session:
                run = session.get(Run, run_id)
                codes = {step.role_slot_id: (step.status, step.error_code) for step in session.scalars(select(Step).where(Step.run_id == run_id))}
            found[(letter, change)] = (answer, sum(len(adapter.requests) for adapter in adapters.values()), len(attempts(factory, run_id)), run.status,
                                       run.stop_reason, codes)
    refused = {"status": "policy_blocked", "code": "invalid_frozen_inputs"}
    expected = {}
    for letter in "ABC":
        for change in ("packet", "vendor"):
            expected[(letter, change)] = (refused, 0, 0, "failed", "invalid_frozen_inputs",
                                          {other: ("failed" if other == letter else "skipped", "invalid_frozen_inputs") for other in "ABC"})
        expected[(letter, "letter")] = (refused, 0, 0, "failed", "report_publication_blocked",
                                        {**{other: ("skipped", "report_publication_blocked") for other in "ABC" if other != letter},
                                         "E": ("failed", "invalid_frozen_inputs")})
    assert found == expected


@pins("council-payload", "body")
def test_a_council_requests_cap_and_effort_reach_each_vendors_body_as_the_request_states_them():
    # A request whose output cap and effort differ from council-quick-v1's (16000 and low): each vendor's body is the one
    # _body gives for the request's own cap and effort, and holds both. The operator bound (16384) is above both caps.
    from round_robin.deliberation.packets import NEUTRAL
    from round_robin.providers.http import HTTPProvider
    from round_robin.providers.scripted_council import CouncilRequest
    from round_robin.deliberation.schemas import schema as contract_schema
    from round_robin.providers.structured import allowlisted_schema, schema_profile
    frame, pack = frame_and_pack()
    configuration = live_configuration()
    found = {}
    for cap, effort in ((12000, "medium"), (9000, "high")):
        request = CouncilRequest("run_x", "step_x", "opening", "A", frame, pack, cap, 60, card=NEUTRAL, reasoning_effort=effort)
        view = request.packet()
        for provider in PROVIDERS:
            adapter = HTTPProvider(provider, configuration, api_key="synthetic-key")
            schema = allowlisted_schema(contract_schema(request.contract), schema_profile(provider, adapter.model))
            sent = adapter._council_payload(request)
            found[(cap, effort, provider)] = (sent == adapter._body(view["instructions"], f"{view['context']}\n\n{view['task']}", schema, cap, effort),
                                              str(cap) in json.dumps(sent[2]), effort in json.dumps(sent[2]).lower())
    assert found == {(cap, effort, provider): (True, True, True) for cap, effort in ((12000, "medium"), (9000, "high")) for provider in PROVIDERS}


def test_a_council_calls_result_holds_the_model_the_vendor_reports_it_ran_and_the_usage_it_reports():
    # Each vendor's answer names the snapshot it ran (OpenAI's and Anthropic's model, Gemini's modelVersion) and reports its
    # usage: the council call's result holds the vendor's text unvalidated, no output, the cost of that usage at the
    # configured prices (3,000 input and 400 output tokens at 2 and 10 USD per million: 0.01), that usage as the vendor
    # reported it, and that snapshot as the model run.
    from decimal import Decimal
    import httpx
    from backend.tests.council.meeting_support import envelope
    from round_robin.providers.http import HTTPProvider
    from round_robin.providers.scripted_council import CouncilRequest
    frame, pack = frame_and_pack()
    request = CouncilRequest("run_x", "step_x", "opening", "A", frame, pack, 16_000, 60, card=NEUTRAL)
    text = seat_texts()["A"]
    found = {}
    for provider in PROVIDERS:
        answer = envelope(provider, text)
        if provider == "google":
            answer.update(modelVersion="gemini-snapshot-2026-06-01")
        else:
            answer.update(model=f"{provider}-snapshot-2026-06-01")
        transport = httpx.MockTransport(lambda sent, answer=answer: httpx.Response(200, json=answer))
        result = HTTPProvider(provider, live_configuration(), transport=transport, api_key="synthetic-key").generate(request)
        found[provider] = (result.output, result.raw_text, result.cost_usd, result.usage, result.simulated, result.actual_provider, result.actual_model,
                           result.provider_request_id)
    assert found == {
        "openai": (None, text, Decimal("0.01"), {"input_tokens": 3000, "output_tokens": 400}, False, "openai", "openai-snapshot-2026-06-01", "resp_council"),
        "anthropic": (None, text, Decimal("0.01"), {"input_tokens": 3000, "output_tokens": 400}, False, "anthropic", "anthropic-snapshot-2026-06-01",
                      "msg_council"),
        "google": (None, text, Decimal("0.01"), {"promptTokenCount": 3000, "candidatesTokenCount": 400, "totalTokenCount": 3400}, False, "google",
                   "gemini-snapshot-2026-06-01", "g_council")}
