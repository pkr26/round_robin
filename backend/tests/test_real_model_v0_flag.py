"""ROUND_ROBIN_REAL_MODEL_V0, the audit's fix #9 (real-llm-robustness-1): the footprint check off and the packet ceilings raised.

IMPROVEMENT_PLAN 4.1 and 7.2 put the Phase-0 real-model patches behind one flag, and preflight freezes it into
each run. A run frozen with the flag measures the 8,000-byte contribution footprint instead of rejecting a
paid, valid answer, no longer states that footprint in its instructions, and uses packet byte ceilings that
hold natural peer answers and a full 24-passage selection. With the flag off nothing changes. Everything runs
offline: the real controller, worker and HTTPProvider over httpx.MockTransport with synthetic keys, the real
API, and Tier 0's fake advisers.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
from hypothesis import given, settings as property_settings, strategies as st
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

import round_robin.database.claim_models  # noqa: F401 - registers claim tables before create_all
from round_robin.api.preflight import run_configuration
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Base, EvidenceRecord, Meeting, Owner, PreflightRecord, ReportVersion, Run, Step, utcnow
from round_robin.database.services import enqueue, lock_policies
from round_robin.fixtures import sample_brief
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import BudgetDenied
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import (MAX_CONTRIBUTION_FOOTPRINT, MAX_INITIAL_PACKET_BYTES, MAX_PACKET_BYTES, ProviderFailure, ProviderOutput,
                                        ProviderRequest, contribution_footprint, validate_output)
from round_robin.providers.http import HTTPProvider, request_contract_hash
from round_robin.schemas.briefs import DraftBrief
from round_robin.worker.tasks import execute_step

ROOT = Path(__file__).resolve().parents[2]
FLAG = "ROUND_ROBIN_REAL_MODEL_V0"
#: The run-configuration key that freezes the flag (configuration.REAL_MODEL_V0_KEY). The end-to-end checks import only what
#: the audited code already had, so they run unchanged against it and fail there for the finding's reason.
KEY = "real_model_v0"
PROVIDERS = ("openai", "anthropic", "google")
OWNER = "owner_flag"
FAR_DEADLINE = "2099-12-15"
#: The legacy instruction a run frozen with the flag no longer sends (providers/http.py _payload).
FOOTPRINT_SENTENCE = ("Keep the response concise: downstream footprint is limited to 8,000 UTF-8 bytes, counted as three times canonical output "
                      "bytes plus 640 bytes per claim, objection, dissent, critical defect or objection response. Preserve every material concern; "
                      "use precise short statements.")
SENTENCE = "Supplier quote confirms scope and price, but the written delivery date and installation slot remain uncommitted. "
#: The kit's natural adviser (probes/audit/verify/real-llm-robustness-1/probe_e2e.py), with the finding's 150-character reasons.
NATURAL = {"summary": 350, "reason": 150, "assumption": 80, "objection": 120, "response": 120}


def text(length: int) -> str:
    length = max(8, int(length))
    value = (SENTENCE * (length // len(SENTENCE) + 1))[:length].rstrip()
    return value if value.endswith(".") else value[:-1] + "."


def four_offer_brief() -> DraftBrief:
    """The finding's failure scenario: three supplier offers plus the status quo, a budget, a deadline and two manual requirements."""
    body = sample_brief().model_dump(mode="json")
    offer_c = {"id": "option_c", "label": "Option C · bundled service", "role": "candidate", "provenance": "fictional",
               "consequences": ["Bundles service visits; the installation date is not yet committed."],
               "cost_components": [{**body["options"][0]["cost_components"][0], "id": "cost_c_upfront", "amount": "1300", "source_ref": "passage_offer_c"},
                                   {**body["options"][0]["cost_components"][1], "id": "cost_c_monthly", "amount": "35", "source_ref": "passage_offer_c"}]}
    support = {"id": "requirement_support", "description": "The supplier must commit to on-site support within two business days.",
               "origin": "fictional", "metric": "manual", "operator": "manual", "threshold": None}
    body.update(deadline=FAR_DEADLINE, options=[*body["options"][:2], offer_c, body["options"][2]], hard_requirements=[*body["hard_requirements"], support])
    return DraftBrief.model_validate(body)


def wire_parts(provider: str, body: dict) -> tuple[str, dict]:
    if provider == "openai":
        return body["instructions"], json.loads(body["input"][0]["content"])
    if provider == "anthropic":
        return body["system"], json.loads(body["messages"][0]["content"])
    return body["systemInstruction"]["parts"][0]["text"], json.loads(body["contents"][0]["parts"][0]["text"])


def wrapped(provider: str, content: dict) -> dict:
    encoded = json.dumps(content, ensure_ascii=False)
    if provider == "openai":
        return {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": encoded}]}], "usage": {"input_tokens": 3000, "output_tokens": 900}}
    if provider == "anthropic":
        return {"stop_reason": "end_turn", "content": [{"type": "text", "text": encoded}], "usage": {"input_tokens": 3000, "output_tokens": 900}}
    return {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": encoded}]}}], "usageMetadata": {"promptTokenCount": 3000, "totalTokenCount": 3900}}


class NaturalAdvisers:
    """Instruction-following advisers behind each provider's MockTransport (the kit's probe_e2e.py adviser).

    Proposals assess every option against every hard requirement with a 150-character reason and raise one
    material objection; the synthesis and the audit assess the model-judged cells and answer, then resolve,
    every open objection. A footprint repair only halves the text, as in the audit's failure scenario.
    """

    def __init__(self, on_request=None):
        self.sent: list[tuple[str, str, dict]] = []
        self.answers: list[dict] = []
        self.on_request = on_request

    def answer(self, packet: dict) -> dict:
        lengths = dict(NATURAL)
        if packet.get("repair") and "contribution_context_envelope" in {item.get("code") for item in packet.get("repair_diagnostics", [])}:
            lengths = {key: value // 2 for key, value in lengths.items()}
        stage, brief = packet["stage"], packet["brief"]
        options = [option["id"] for option in brief["options"]]
        requirements = brief["hard_requirements"]
        calculation = {option["id"]: item["id"] for option, item in zip(brief["options"], packet["calculations"])}
        quote = {}
        for record in packet["evidence"]:
            try:
                labels = {row.get("option") for row in json.loads(record["text"]) if isinstance(row, dict)}
            except (ValueError, TypeError):
                labels = set()
            for option in brief["options"]:
                if option["label"] in labels:
                    quote.setdefault(option["id"], record["id"])
        anchor = sorted(item["id"] for item in packet["evidence"])[0]
        out = {"summary": text(lengths["summary"]), "recommendation_option_id": options[0], "reference_ids": [anchor], "questions": [], "assumptions": [],
               "constraints": [], "audit_passed": None, "critical_defects": [], "dissent": [], "claims": [], "proposed_changes": [], "objections": [],
               "objection_responses": []}
        if stage != "intake":
            assessed = requirements if stage == "proposal" else [item for item in requirements if item["metric"] != "total_cost"]
            out["constraints"] = [{"option_id": option, "requirement_id": requirement["id"], "result": "unknown", "reason": text(lengths["reason"]),
                                   "basis_refs": [calculation[option] if requirement["metric"] == "total_cost" else quote.get(option, anchor)]}
                                  for option in options for requirement in assessed]
            out["reference_ids"] = sorted({reference for row in out["constraints"] for reference in row["basis_refs"]} | {anchor})
            out["assumptions"] = [text(lengths["assumption"])]
            if stage == "proposal":
                manual = [item["id"] for item in requirements if item["metric"] != "total_cost"]
                out["objections"] = [{"alias": "new_objection_1", "concern": text(lengths["objection"]), "severity": "material", "target_reference_id": None,
                                      "option_id": options[1], "requirement_id": manual[0], "reference_ids": [quote.get(options[1], anchor)]}]
            else:
                out["objection_responses"] = [{"objection_id": item["id"], "disposition": "answered" if stage == "synthesis" else "resolved",
                                               "response": text(lengths["response"]), "reference_ids": [anchor]} for item in packet["open_objections"]]
            out["audit_passed"] = True if stage == "audit" else None
        allowed = set(packet["allowed_reference_ids"])
        out["reference_ids"] = [reference for reference in out["reference_ids"] if reference in allowed]
        self.answers.append({"stage": stage, "repair": bool(packet.get("repair")), "cells": len(out["constraints"]), "objections": len(out["objections"]),
                             "responses": len(out["objection_responses"]), "footprint": contribution_footprint(out)})
        return out

    def transport(self, provider: str) -> httpx.MockTransport:
        def handle(request):
            instructions, packet = wire_parts(provider, json.loads(request.content))
            self.sent.append((provider, instructions, packet))
            if self.on_request:
                self.on_request(len(self.sent))
            return httpx.Response(200, headers={"x-request-id": f"req_{provider}_{len(self.sent)}"}, json=wrapped(provider, self.answer(packet)))
        return httpx.MockTransport(handle)


@pytest.fixture
def factory(tmp_path, monkeypatch):
    """A private database; live runs skip only the operator provider-file check, as the suite's live tests do."""
    from round_robin.orchestration import configuration
    real = configuration.verify_frozen_configuration
    monkeypatch.setattr(configuration, "verify_frozen_configuration", lambda run, **kwargs: None if run.configuration.get("mode") == "live" else real(run, **kwargs))
    engine = create_engine(f"sqlite:///{tmp_path / 'flag.sqlite'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    made = sessionmaker(engine, expire_on_commit=False, info={"artifact_directory": tmp_path / "artifacts", "durability_control_directory": tmp_path / "control"})
    yield made
    engine.dispose()


def frozen_live_configuration() -> dict:
    """What preflight freezes now (run_configuration reads Settings, and so the environment, once), made live and funded."""
    configuration = run_configuration(Settings(), "simulated")
    configuration.update(mode="live", funded=True, anthropic_api_version="2026-10-21")
    for provider in PROVIDERS:
        configuration["models"][provider] = "operator-configured-model"
        configuration["capabilities"][provider] = {"structured_text": True}
        configuration["pricing"][provider] = {"version": "synthetic-test-prices", "input_usd_per_million": "2", "output_usd_per_million": "10",
                                              "billable_output_bound_tokens": 4096, "reasoning_exposure_bounded": True}
    return configuration


def seed(factory, configuration: dict, brief: DraftBrief) -> str:
    """A queued, funded run exactly as an accepted Start leaves it."""
    with factory() as session, session.begin():
        session.add(Owner(id=OWNER))
        session.flush()
        session.add(Meeting(id="meeting_flag", owner_id=OWNER, title=brief.title))
        session.flush()
        session.add(PreflightRecord(id="preflight_flag", meeting_id="meeting_flag", owner_id=OWNER, draft_revision=brief.revision, draft_hash="a" * 64,
                                    configuration_hash="b" * 64, payload={}, expires_at=utcnow() + timedelta(minutes=10)))
        session.flush()
        run = Run(id="run_flag", meeting_id="meeting_flag", owner_id=OWNER, preflight_id="preflight_flag", input_snapshot=brief.model_dump(mode="json"),
                  configuration=configuration, initial_admission_expires_at=utcnow() + timedelta(minutes=30))
        session.add(run)
        session.flush()
        enqueue(session, run)
    with factory.begin() as session:
        for policy in lock_policies(session, OWNER):
            policy.spending_locked, policy.limit_usd, policy.metadata_json = False, "10", {"daily_usd": "10", "monthly_usd": "50"}
    return "run_flag"


def drain(factory, registry=None, ceiling: int = 60) -> None:
    """Advance the run and execute every pending step until nothing is left (retry timers are elapsed, never bypassed)."""
    for _ in range(ceiling):
        with factory() as session:
            pending = list(session.scalars(select(Step.id).where(Step.status == "pending")))
            run_ids = list(session.scalars(select(Run.id).where(Run.status.in_(["queued", "running"]))))
        for run_id in run_ids:
            with factory() as session, session.begin():
                advance_run(session, lock_work_run(session, run_id))
        for step_id in pending:
            with factory.begin() as session:
                step = session.get(Step, step_id)
                run = session.get(Run, step.run_id)
                controls = dict(run.configuration.get("step_dispatch", {}))
                if controls.get(step_id, {}).get("not_before"):
                    controls[step_id] = {**controls[step_id], "not_before": (utcnow() - timedelta(seconds=1)).isoformat()}
                    run.configuration = {**run.configuration, "step_dispatch": controls}
            execute_step(step_id, session_factory=factory, adapter_registry=registry)
        if not pending and not run_ids:
            return
    raise AssertionError("the meeting did not settle within the bounded drain")


def natural_meeting(factory, monkeypatch, *, flagged: bool, on_request=None):
    """The kit's end-to-end scenario through the real controller, worker and HTTPProvider; the flag is frozen at Start."""
    monkeypatch.setenv(FLAG, "1" if flagged else "0")
    configuration = frozen_live_configuration()
    run_id = seed(factory, configuration, four_offer_brief())
    advisers = NaturalAdvisers(on_request)
    registry = {provider: HTTPProvider(provider, configuration, transport=advisers.transport(provider), api_key="synthetic-key") for provider in PROVIDERS}
    drain(factory, registry)
    with factory() as session:
        run = session.get(Run, run_id)
        steps = list(session.scalars(select(Step).where(Step.run_id == run_id).order_by(Step.created_at, Step.id)))
        report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id).order_by(ReportVersion.version.desc()).limit(1))
    repairs = Counter(item.get("code") for control in run.configuration.get("step_dispatch", {}).values() for item in control.get("repair_diagnostics", []))
    return SimpleNamespace(run=run, steps=steps, report=report.content if report else None, advisers=advisers, repairs=repairs)


def outline(meeting) -> list:
    return [(step.stage, step.provider, step.status, step.error_code, step.calls) for step in meeting.steps]


# --- acceptance (1): the kit's end-to-end scenario, with and without the flag -----------------------------------------

def test_natural_advisers_complete_the_four_offer_meeting_with_a_recommendation_under_the_flag(factory, monkeypatch):
    meeting = natural_meeting(factory, monkeypatch, flagged=True)
    assert (meeting.run.status, meeting.run.stop_reason) == ("completed", "protocol_complete"), outline(meeting)
    assert meeting.report["recommendation"]["option_id"] == "option_a"
    assert meeting.run.configuration[KEY] is True
    # No contribution was rejected for its size: one paid call per step, no repair, no envelope diagnostic.
    assert "contribution_context_envelope" not in meeting.repairs
    assert sorted((step.stage, step.status, step.calls) for step in meeting.steps) == sorted(
        [("intake", "succeeded", 1), ("synthesis", "succeeded", 1), ("audit", "succeeded", 1)] + [("proposal", "succeeded", 1)] * 3)
    assert len(meeting.advisers.sent) == 6 and not any(answer["repair"] for answer in meeting.advisers.answers)
    # The answers were natural: every proposal covered all 16 option-by-requirement cells and raised its objection; the
    # synthesis and audit answered all three; each was over the legacy footprint and is recorded as a measurement instead.
    answers = {answer["stage"]: answer for answer in meeting.advisers.answers}
    assert [answer["cells"] for answer in meeting.advisers.answers if answer["stage"] == "proposal"] == [16, 16, 16]
    assert answers["synthesis"]["responses"] == answers["audit"]["responses"] == 3
    measured = {step.id: step.result_json["measurements"]["contribution_footprint"] for step in meeting.steps}
    assert all(measured[step.id] > MAX_CONTRIBUTION_FOOTPRINT for step in meeting.steps if step.stage != "intake"), measured
    # The adapters never stated the footprint to the advisers.
    assert not any(FOOTPRINT_SENTENCE in instructions or "footprint" in instructions for _, instructions, _ in meeting.advisers.sent)


def test_the_same_meeting_still_fails_as_before_without_the_flag(factory, monkeypatch):
    meeting = natural_meeting(factory, monkeypatch, flagged=False)
    assert (meeting.run.status, meeting.run.stop_reason) == ("failed", "insufficient_independent_proposals"), outline(meeting)
    assert KEY not in meeting.run.configuration
    assert meeting.repairs == Counter({"contribution_context_envelope": 3})
    assert len(meeting.advisers.sent) == 7 and meeting.report["recommendation"] is None
    assert all(instructions.endswith(FOOTPRINT_SENTENCE) or FOOTPRINT_SENTENCE + " Repair" in instructions for _, instructions, _ in meeting.advisers.sent)
    assert not any(step.result_json and "measurements" in step.result_json for step in meeting.steps)


# --- acceptance (2): the flag value is frozen per run ----------------------------------------------------------------

@pytest.mark.parametrize("flagged", [True, False])
def test_flipping_the_flag_mid_run_does_not_change_the_run(factory, monkeypatch, flagged):
    flipped = []

    def flip(count):
        if count == 1:  # the intake answered; flip the environment before any proposal is built
            monkeypatch.setenv(FLAG, "0" if flagged else "1")
            flipped.append(Settings().real_model_v0)

    meeting = natural_meeting(factory, monkeypatch, flagged=flagged, on_request=flip)
    assert flipped == [not flagged]
    footprint_stated = [FOOTPRINT_SENTENCE in instructions for _, instructions, _ in meeting.advisers.sent]
    if flagged:
        assert (meeting.run.status, meeting.run.stop_reason) == ("completed", "protocol_complete"), outline(meeting)
        assert not any(footprint_stated) and "contribution_context_envelope" not in meeting.repairs
    else:
        assert (meeting.run.status, meeting.run.stop_reason) == ("failed", "insufficient_independent_proposals"), outline(meeting)
        assert all(footprint_stated) and meeting.repairs == Counter({"contribution_context_envelope": 3})
    assert (meeting.run.configuration.get(KEY) is True) is flagged


def test_start_refuses_a_flag_change_after_preflight_and_freezes_the_preflight_value(tmp_path):
    settings = replace(Settings(), real_model_v0=True, artifact_directory=tmp_path / "artifacts")
    application = create_app(f"sqlite:///{tmp_path / 'flag-api.db'}", settings=settings, initialize=True)
    brief = sample_brief().model_dump(mode="json") | {"deadline": FAR_DEADLINE}
    with TestClient(application) as client:
        meeting = client.post("/api/meetings", json={"command_id": str(uuid4()), "brief": brief}).json()
        quote = client.post(f"/api/meetings/{meeting['id']}/preflight", json={"command_id": str(uuid4()), "expected_draft_revision": 1, "mode": "simulated"})
        assert quote.status_code == 200, quote.text
        assert quote.json()["configuration"][KEY] is True
        start = {"preflight_id": quote.json()["id"], "expected_draft_revision": 1}
        application.state.settings = replace(settings, real_model_v0=False)
        refused = client.post(f"/api/meetings/{meeting['id']}/runs", json={"command_id": str(uuid4()), **start})
        assert refused.status_code == 409 and refused.json()["error"]["code"] == "preflight_stale", refused.text
        application.state.settings = settings
        started = client.post(f"/api/meetings/{meeting['id']}/runs", json={"command_id": str(uuid4()), **start})
        assert started.status_code == 202, started.text
        with application.state.session_factory() as session:
            assert session.get(Run, started.json()["id"]).configuration[KEY] is True


def test_a_live_run_binds_the_contract_of_its_frozen_flag(tmp_path):
    from round_robin.orchestration.configuration import verify_frozen_configuration
    from test_provider_configuration import synthetic_configuration
    path = tmp_path / "providers.json"
    path.write_text(json.dumps(synthetic_configuration()))
    operator = replace(Settings(), provider_config_file=path, paid_access_enabled=True)
    flagged = run_configuration(replace(operator, real_model_v0=True), "live")
    plain = run_configuration(replace(operator, real_model_v0=False), "live")
    assert flagged[KEY] is True and KEY not in plain
    assert flagged["request_contract_hash"] == request_contract_hash(True) != plain["request_contract_hash"] == request_contract_hash(False)
    # Each run keeps verifying under the contract it froze, whatever the operator's current flag is.
    for configuration in (flagged, plain):
        for current in (True, False):
            verify_frozen_configuration(SimpleNamespace(configuration=configuration, deployment_epoch=operator.deployment_epoch),
                                        operator_settings=replace(operator, real_model_v0=current))
    # An edited frozen flag no longer matches the frozen contract, in either direction.
    edited = ({key: value for key, value in flagged.items() if key != KEY}, {**plain, KEY: True})
    for configuration in edited:
        with pytest.raises(BudgetDenied, match="frozen_request_contract_changed"):
            verify_frozen_configuration(SimpleNamespace(configuration=configuration, deployment_epoch=operator.deployment_epoch), operator_settings=operator)


@pytest.mark.parametrize("value, expected", [("1", True), ("0", False), (None, False), ("", False), ("true", False), ("yes", False), (" 1", False), ("2", False)])
def test_only_an_explicit_one_turns_the_flag_on(monkeypatch, value, expected):
    from round_robin.configuration import REAL_MODEL_V0_KEY, run_uses_real_model_v0
    assert REAL_MODEL_V0_KEY == KEY
    if value is None:
        monkeypatch.delenv(FLAG, raising=False)
    else:
        monkeypatch.setenv(FLAG, value)
    assert Settings().real_model_v0 is expected
    assert run_uses_real_model_v0(run_configuration(Settings(), "simulated")) is expected


# --- with the flag off nothing changes ------------------------------------------------------------------------------

def test_without_the_flag_the_run_configuration_and_request_contract_are_unchanged(monkeypatch):
    from round_robin.providers.http import request_contract
    monkeypatch.delenv(FLAG, raising=False)
    configuration = run_configuration(Settings(), "simulated")
    assert KEY not in configuration and configuration["request_contract_hash"] == request_contract_hash()
    standard, flagged = request_contract(False), request_contract(True)
    assert "real_model_v0" not in json.dumps(standard)
    assert "real_model_v0" in ProviderRequest.__dataclass_fields__ and "real_model_v0" not in standard["packet_fields"]
    assert (standard["max_packet_bytes"], standard["max_initial_packet_bytes"], standard["max_contribution_footprint"]) == (MAX_PACKET_BYTES, MAX_INITIAL_PACKET_BYTES, MAX_CONTRIBUTION_FOOTPRINT)
    assert (flagged["max_packet_bytes"], flagged["max_initial_packet_bytes"], flagged["max_contribution_footprint"]) == (400_000, 200_000, None)
    assert flagged["real_model_v0"]["contribution_footprint"] == "measured_not_enforced" and request_contract_hash(True) != request_contract_hash(False)
    # The standard contract keeps the standard wire schemas; the flagged one binds each vendor profile's allowlisted schema
    # instead (gap-vendor-schema-1 and -2; docs/adr/0021), and nothing else differs.
    from round_robin.providers.http import _wire_output_schema, flagged_wire_schemas
    assert standard["wire_output_schemas"] == {provider: _wire_output_schema(provider) for provider in PROVIDERS}
    assert flagged["wire_output_schemas"] == flagged_wire_schemas() and flagged["real_model_v0"]["wire_schemas"]["schema_rejection"] == "provider_schema_rejected"
    flag_only = {"max_packet_bytes", "max_initial_packet_bytes", "max_contribution_footprint", "wire_output_schemas"}
    assert {key: value for key, value in flagged.items() if key not in flag_only | {"real_model_v0"}} == {key: value for key, value in standard.items() if key not in flag_only}


def over_footprint_request(real_model_v0: bool):
    """A sample-brief proposal over the legacy footprint, with the references its packet offers."""
    brief = sample_brief().model_dump(mode="json")
    rows = [{"option_id": option["id"], "requirement_id": requirement["id"], "result": "unknown", "reason": text(150), "basis_refs": ["evidence_owned"]}
            for option in brief["options"] for requirement in brief["hard_requirements"]]
    output = ProviderOutput.model_validate({"summary": text(700), "recommendation_option_id": "option_a", "reference_ids": ["evidence_owned"], "questions": [],
                                            "assumptions": [text(200)], "constraints": rows, "audit_passed": None, "critical_defects": [], "dissent": []})
    request = ProviderRequest("run_flag", "step_flag", "proposal", "proposal", brief, [{"id": "evidence_owned", "verification_status": "user_supplied", "text": "x"}],
                              [], frozenset({"evidence_owned"}), 3072, 60, real_model_v0=real_model_v0)
    assert contribution_footprint(output.model_dump(mode="json")) > MAX_CONTRIBUTION_FOOTPRINT
    return output, request


def test_the_flag_measures_the_footprint_instead_of_rejecting_the_answer():
    output, request = over_footprint_request(True)
    assert validate_output(output, request) is output
    output, request = over_footprint_request(False)
    with pytest.raises(ProviderFailure) as rejected:
        validate_output(output, request)
    assert rejected.value.code == "schema_invalid" and rejected.value.retryable and rejected.value.diagnostics[0]["code"] == "contribution_context_envelope"


@property_settings(max_examples=80, deadline=None)
@given(options=st.integers(2, 5), requirements=st.integers(1, 6), reason=st.integers(1, 500), summary=st.integers(1, 4000),
       objections=st.integers(0, 12), dissent=st.integers(0, 12), flagged=st.booleans())
def test_with_the_flag_no_valid_answer_is_rejected_for_its_size(options, requirements, reason, summary, objections, dissent, flagged):
    """Property: over answer shapes the schema allows, the flag never rejects for size, and without it the verdict is
    exactly the legacy rule (rejected if and only if the footprint is over 8,000)."""
    option_ids = [f"option_{index}" for index in range(options)]
    requirement_ids = [f"requirement_{index}" for index in range(requirements)]
    references = [f"evidence_{index:040d}" for index in range(options)]
    output = ProviderOutput.model_validate({
        "summary": "s" * summary, "recommendation_option_id": option_ids[0], "reference_ids": references, "questions": [], "assumptions": [],
        "constraints": [{"option_id": option, "requirement_id": requirement, "result": "unknown", "reason": "r" * reason, "basis_refs": [references[index]]}
                        for index, option in enumerate(option_ids) for requirement in requirement_ids],
        "audit_passed": None, "critical_defects": [], "dissent": ["d" * 100] * dissent,
        "objections": [{"alias": f"new_objection_{number + 1}", "concern": "c" * 120, "severity": "material", "option_id": option_ids[number % options],
                        "requirement_id": requirement_ids[number % requirements], "reference_ids": [references[0]]} for number in range(objections)]})
    brief = {"options": [{"id": identity} for identity in option_ids], "hard_requirements": [{"id": identity} for identity in requirement_ids]}
    request = ProviderRequest("run_flag", "step_flag", "proposal", "proposal", brief, [{"id": item, "verification_status": "user_supplied", "text": "x"} for item in references],
                              [], frozenset(references), 3072, 60, real_model_v0=flagged)
    over = contribution_footprint(output.model_dump(mode="json")) > MAX_CONTRIBUTION_FOOTPRINT
    try:
        validate_output(output, request)
        rejected = None
    except ProviderFailure as failure:
        rejected = failure.diagnostics[0]["code"] if failure.diagnostics else failure.code
    assert rejected == ("contribution_context_envelope" if over and not flagged else None)


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("repair", [False, True])
def test_the_adapters_state_the_footprint_only_without_the_flag(provider, repair):
    from test_providers import configuration, response_for
    sent = []

    def handle(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=response_for(provider))

    adapter = HTTPProvider(provider, configuration(provider), transport=httpx.MockTransport(handle), api_key="synthetic-key")
    for flagged in (False, True):
        adapter.generate(ProviderRequest("run_flag", "step_flag", "proposal", "proposal", sample_brief().model_dump(mode="json"), [], [],
                                         frozenset({"evidence_owned"}), 2048, 20, repair=repair, real_model_v0=flagged))
    standard, flagged = (wire_parts(provider, body)[0] for body in sent)
    assert FOOTPRINT_SENTENCE in standard and "footprint" not in flagged
    assert standard.replace(" " + FOOTPRINT_SENTENCE, "") == flagged
    # The flag is frozen in the run, never sent to the model.
    assert all("real_model_v0" not in json.dumps(body) for body in sent)


# --- the raised packet ceilings --------------------------------------------------------------------------------------

def packet_request(stage: str, *, real_model_v0: bool, passages: int = 1, characters: int = 10, padding: int = 0):
    evidence = [{"id": f"evidence_{index}", "verification_status": "user_supplied", "text": "x" * characters} for index in range(passages)]
    brief = {"options": [], "hard_requirements": [], "background": "b" * padding}
    return ProviderRequest("run_flag", "step_flag", stage, stage, brief, evidence, [], frozenset(item["id"] for item in evidence), 1024, 60, real_model_v0=real_model_v0)


def packet_bytes(request) -> int:
    return len(json.dumps(request.packet(), ensure_ascii=False, separators=(",", ":")).encode())


def fails_for_context(request) -> bool:
    try:
        request.packet()
    except ProviderFailure as failure:
        assert failure.code == "context_limit" and not failure.may_have_sent
        return True
    return False


@pytest.mark.parametrize("flagged", [False, True])
def test_the_packet_byte_ceilings_follow_the_frozen_flag(flagged):
    from round_robin.providers.base import packet_ceilings
    ceilings = packet_ceilings(flagged)
    assert (ceilings.packet_bytes, ceilings.initial_packet_bytes) == ((400_000, 200_000) if flagged else (128_000, 48_000))
    for stage, limit in (("proposal", ceilings.initial_packet_bytes), ("intake", ceilings.initial_packet_bytes), ("synthesis", ceilings.packet_bytes)):
        overhead = packet_bytes(packet_request(stage, real_model_v0=flagged))
        assert packet_bytes(packet_request(stage, real_model_v0=flagged, padding=limit - overhead)) == limit
        assert fails_for_context(packet_request(stage, real_model_v0=flagged, padding=limit - overhead + 1))
    # The stored-evidence contract is the same for every run: at most 24 passages of at most 2,000 characters.
    assert not fails_for_context(packet_request("synthesis", real_model_v0=flagged, passages=24, characters=2_000))
    assert fails_for_context(packet_request("synthesis", real_model_v0=flagged, passages=25))
    assert fails_for_context(packet_request("synthesis", real_model_v0=flagged, characters=2_001))


def upload(client, meeting_id: str, revision: int, body: bytes, name: str):
    return client.post(f"/api/meetings/{meeting_id}/uploads", content=body, headers={
        "content-type": "text/plain", "x-command-id": str(uuid4()), "x-expected-revision": str(revision),
        "x-filename": name, "x-content-sha256": hashlib.sha256(body).hexdigest()})


PACKET_REFUSED = "The complete UTF-8 evidence packet exceeds the provider context limit. Select shorter excerpts before starting."
PASSAGES_REFUSED = "Selected attachments, structured quotes and reused passages exceed the 24-passage evidence limit. Select shorter excerpts or fewer sources."


def supplier_file_preflight(client, characters: int, **brief_changes):
    """A meeting whose draft selects one supplier file of this many characters, and its simulated preflight."""
    brief = sample_brief().model_dump(mode="json") | {"deadline": FAR_DEADLINE}
    meeting = client.post("/api/meetings", json={"command_id": str(uuid4()), "brief": brief}).json()
    body = ("Line item: installation, delivery and support terms for the quoted label printer. " * 700)[:characters].encode()
    stored = upload(client, meeting["id"], meeting["draft_revision"], body, "supplier-quote.txt")
    assert stored.status_code == 201, stored.text
    draft = dict(meeting["draft"], selected_attachment_ids=[stored.json()["id"]], **brief_changes)
    saved = client.patch(f"/api/meetings/{meeting['id']}/draft", json={"command_id": str(uuid4()), "expected_revision": meeting["draft_revision"], "brief": draft})
    assert saved.status_code == 200, saved.text
    revision = saved.json()["revision"]
    quote = client.post(f"/api/meetings/{meeting['id']}/preflight", json={"command_id": str(uuid4()), "expected_draft_revision": revision, "mode": "simulated"})
    assert quote.status_code == 200, quote.text
    return meeting["id"], revision, quote.json()


def start(client, meeting_id: str, revision: int, quote: dict) -> str:
    started = client.post(f"/api/meetings/{meeting_id}/runs", json={"command_id": str(uuid4()), "preflight_id": quote["id"], "expected_draft_revision": revision})
    assert started.status_code == 202, started.text
    return started.json()["id"]


def finished(application, run_id: str):
    with application.state.session_factory() as session:
        run = session.get(Run, run_id)
        passages = len(list(session.scalars(select(EvidenceRecord.id).where(EvidenceRecord.run_id == run_id))))
        proposals = [step.status for step in session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal"))]
        report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id).order_by(ReportVersion.version.desc()).limit(1))
    return run, passages, proposals, report.content if report else None


@pytest.mark.parametrize("flagged, characters, refused", [
    (False, 40_000, PACKET_REFUSED),
    (True, 40_000, None),
    (True, 50 * 1024, PASSAGES_REFUSED),
])
def test_a_supplier_file_that_fills_the_passages_fits_a_flagged_meeting_end_to_end(tmp_path, flagged, characters, refused):
    """A 40,000-character supplier file is 20 passages and about 58 KB of proposal packet: over today's 48 KB ceiling,
    admitted and run end to end under the flag. A 50 KiB file (26 passages) is still over the 24-passage limit,
    which the CapacityModel of ADR 0032 replaces for council meetings only."""
    settings = replace(Settings(), real_model_v0=flagged, artifact_directory=tmp_path / "artifacts")
    application = create_app(f"sqlite:///{tmp_path / 'upload.db'}", settings=settings, initialize=True)
    with TestClient(application) as client:
        meeting_id, revision, quote = supplier_file_preflight(client, characters)
        assert quote["blockers"] == ([refused] if refused else []), quote["blockers"]
        if refused:
            return
        run_id = start(client, meeting_id, revision, quote)
    drain(application.state.session_factory)
    run, passages, proposals, report = finished(application, run_id)
    assert run.status in {"completed", "completed_with_limitations"}, (run.status, run.stop_reason)
    # 20 upload passages and 3 structured quotes reached every adviser and the saved report.
    assert passages == 23 and proposals == ["succeeded"] * 3 and len(report["evidence_ids"]) == 23


def test_the_owners_clarification_is_checked_against_the_runs_frozen_ceiling(tmp_path):
    """A flagged run admitted with that supplier file asks for the horizon at intake; the owner's answer is checked
    against the same 200,000-byte initial ceiling that preflight and Start applied, and the meeting runs on."""
    settings = replace(Settings(), real_model_v0=True, artifact_directory=tmp_path / "artifacts")
    application = create_app(f"sqlite:///{tmp_path / 'clarify.db'}", settings=settings, initialize=True)
    with TestClient(application) as client:
        meeting_id, revision, quote = supplier_file_preflight(client, 40_000, horizon_months=None)
        assert quote["blockers"] == [], quote["blockers"]
        run_id = start(client, meeting_id, revision, quote)
        drain(application.state.session_factory)
        run, _, _, _ = finished(application, run_id)
        assert run.status == "awaiting_input", (run.status, run.stop_reason)
        answered = {**run.input_snapshot, "horizon_months": 12}
        confirmed = client.post(f"/api/runs/{run_id}/clarifications", json={"command_id": str(uuid4()), "expected_run_version": run.version, "brief": answered})
        assert confirmed.status_code == 200, confirmed.text
    drain(application.state.session_factory)
    run, passages, proposals, _ = finished(application, run_id)
    assert run.status in {"completed", "completed_with_limitations"}, (run.status, run.stop_reason)
    assert passages == 23 and proposals == ["succeeded"] * 3


@pytest.mark.parametrize("frozen_flag", [False, True])
def test_a_clarification_uses_the_runs_frozen_ceiling_not_the_current_setting(tmp_path, frozen_flag):
    """The API restarts with the flag flipped while a run waits for the owner. The owner's answer is still checked
    against the initial ceiling the run froze (api/events.py clarify), not the API's current setting: a flagged run
    accepts a 60 KB answer and runs on, and a standard run refuses it, as its own requests would."""
    settings = replace(Settings(), real_model_v0=frozen_flag, artifact_directory=tmp_path / "artifacts")
    application = create_app(f"sqlite:///{tmp_path / 'clarify-frozen.db'}", settings=settings, initialize=True)
    brief = sample_brief().model_dump(mode="json") | {"deadline": FAR_DEADLINE, "horizon_months": None}
    with TestClient(application) as client:
        meeting = client.post("/api/meetings", json={"command_id": str(uuid4()), "brief": brief}).json()
        quote = client.post(f"/api/meetings/{meeting['id']}/preflight", json={"command_id": str(uuid4()), "expected_draft_revision": 1, "mode": "simulated"})
        assert quote.status_code == 200 and quote.json()["blockers"] == [], quote.text
        run_id = start(client, meeting["id"], 1, quote.json())
        drain(application.state.session_factory)
        waiting, _, _, _ = finished(application, run_id)
        assert waiting.status == "awaiting_input", (waiting.status, waiting.stop_reason)
        assert (waiting.configuration.get(KEY) is True) is frozen_flag
        application.state.settings = replace(settings, real_model_v0=not frozen_flag)
        # 12,000 four-byte characters: an initial packet of about 60 KB, over the standard 48,000-byte ceiling and
        # inside the flagged 200,000-byte one.
        answered = {**waiting.input_snapshot, "horizon_months": 12, "background": "\U0001F4E6" * 12_000}
        response = client.post(f"/api/runs/{run_id}/clarifications", json={"command_id": str(uuid4()), "expected_run_version": waiting.version, "brief": answered})
    if frozen_flag:
        assert response.status_code == 200, response.text
        drain(application.state.session_factory)
        run, _, proposals, _ = finished(application, run_id)
        assert run.status in {"completed", "completed_with_limitations"} and proposals == ["succeeded"] * 3, (run.status, run.stop_reason, proposals)
    else:
        assert response.status_code == 409 and response.json()["error"]["code"] == "context_limit_packet_bytes", response.text
        run, _, _, _ = finished(application, run_id)
        # Nothing was committed: the run still waits, with the brief it had.
        assert (run.status, run.version, run.input_snapshot) == ("awaiting_input", waiting.version, waiting.input_snapshot)


# --- the suite tests the product without the flag ----------------------------------------------------------------------

def test_the_suite_sees_the_flag_off_unless_a_test_turns_it_on():
    """backend/tests/conftest.py removes ROUND_ROBIN_REAL_MODEL_V0 before collection (scripts/verify.py pins it to 0)."""
    assert os.environ.get(FLAG) is None and Settings().real_model_v0 is False


def test_a_flag_exported_in_the_shell_does_not_reach_the_suite():
    """OPERATIONS.md tells the operator to set the flag for the API. The suite run from that same shell still tests
    the standard product, and a test that needs the flag sets it itself."""
    node = f"{Path(__file__).relative_to(ROOT).as_posix()}::test_the_suite_sees_the_flag_off_unless_a_test_turns_it_on"
    result = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", node], cwd=ROOT, capture_output=True, text=True,
                            timeout=300, env={**os.environ, FLAG: "1"})
    assert result.returncode == 0 and "1 passed" in result.stdout, (result.stdout + result.stderr)[-3000:]


# --- Tier 0 with the flag (the item's measurement) ---------------------------------------------------------------------

def test_tier0_with_the_flag_rejects_no_contribution_for_size_and_a1_natural_rises(tmp_path):
    """Tier 0's natural advisers, frozen with the flag: no answer is rejected for its size, and A1 rises above the committed baseline."""
    output = tmp_path / "tier0-flagged.json"
    result = subprocess.run([sys.executable, "-m", "backend.tests.tier0", "--samples", "20", "--scenarios", "A1_natural_clean", "--output", str(output)],
                            cwd=ROOT, capture_output=True, text=True, timeout=600, env={**os.environ, FLAG: "1"})
    assert result.returncode == 0, (result.stdout + result.stderr)[-3000:]
    measured = json.loads(output.read_text(encoding="utf-8"))
    recorded = json.loads((ROOT / "backend/tests/tier0/baseline.json").read_text(encoding="utf-8"))
    natural, baseline = measured["scenarios"]["A1_natural_clean"], recorded["profiles"]["20"]["A1_natural_clean"]
    assert measured["real_model_v0"] is True and not natural["unpinned_instructions"]
    assert not any("footprint" in prompt for prompt in measured["wire_prompts"]["texts"].values())
    assert natural["over_footprint_first_attempt_pct"] > 90 and natural["mean_repairs"] == 0, natural
    assert not [code for code in [*natural["step_failures"], *natural["retry_reasons"]] if "schema_invalid" in code], natural
    assert natural["with_recommendation_pct"] > baseline["with_recommendation_pct"] and natural["full_completed_pct"] > baseline["full_completed_pct"], (natural, baseline)
