"""Paid deliberation retains unconfirmed advice without changing accepted facts.

The fixtures use native frozen configurations, budget authorization, workers and
publication. The same module reaches the actual rejected model content on Fix 9;
it neither imports the new policy module nor invents a policy on that revision.
"""

from collections import Counter
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from io import BytesIO
import json
from types import SimpleNamespace

from hypothesis import given, settings as property_settings, strategies as st
import httpx
import pytest
from pypdf import PdfReader
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import (
    Attempt, Base, BudgetOperation, Event, EvidenceRecord, Meeting, Owner,
    PreflightRecord, ReportVersion, Run, Step, utcnow,
)
from round_robin.database.services import canonical_hash, lock_policies
from round_robin.fixtures import sample_brief
from round_robin.orchestration import configuration as frozen_configuration
from round_robin.orchestration.budget import BudgetDenied
from round_robin.orchestration.controller import advance_run, prepare_evidence
from round_robin.providers.base import ProviderFailure, ProviderOutput, validate_output
from round_robin.providers.http import HTTPProvider
from round_robin.reports.exports import render_saved_report
from round_robin.reports.read_adapters import read_runtime_report
from round_robin.worker.tasks import build_request, execute_step


PROVIDERS = ("openai", "anthropic", "google")
CONTEXT_POLICY = "real-model-v0-context-v1"
ADVISORY_POLICY = "real-model-v0-advisory-v1"
# Literal hashes read from the accepted Fix 9 request contract, not recomputed
# from the candidate implementation.
OLD_HASHES = {
    (False, False): "ec2f78ac9b956ab1bd4cca3328433e4651b8d7458ab1388ec902e37779b6b133",
    (False, True): "8ef108c61be4655899bc9b2242c9729fa7fcf24d63a383253e7032d6f82ef45e",
    (True, False): "4e0a1b893cc73e609b0018150d0c4eaa059f698b6fddc82ea2a706803cf0cf26",
    (True, True): "38de3214f0213b8a596bee03b3592882d9f1b4ee3894d47fecf264b8109918dc",
}
REASON = "The supplied scope still requires owner confirmation."
QUESTION = "Can the supplier confirm installation and delivery in writing?"
FOREIGN_REF = "evidence_unconfirmed_foreign_offer"


def _operator_configuration():
    return {
        "version": "offline-advisory-test-v1", "funded": True,
        "prompt_version": "offline-advisory-prompts-v1",
        "models": {provider: f"synthetic-{provider}-model" for provider in PROVIDERS},
        "pricing": {provider: {
            "version": "offline-advisory-pricing-v1", "input_usd_per_million": "2",
            "output_usd_per_million": "10", "billable_output_bound_tokens": 4096,
            "reasoning_exposure_bounded": True, "effective_date": utcnow().date().isoformat(),
        } for provider in PROVIDERS},
        "capabilities": {provider: {
            "structured_text": True, "context_window_tokens": 2000000,
            "verified_at": utcnow().isoformat(), "evidence_version": "offline-advisory-v1",
        } for provider in PROVIDERS},
        "limits": {"per_run_usd": "2", "owner_daily_usd": "10", "owner_monthly_usd": "50"},
        "finish_policy": {"reserved_usd": "0.40"},
        "aggregate_funding": {
            "deployment_daily_usd": "10", "deployment_monthly_usd": "50",
            "owner_daily_usd": "10", "owner_monthly_usd": "50",
        },
        "anthropic_api_version": "2023-06-01",
        "expires_at": (utcnow() + timedelta(hours=1)).isoformat(),
        "fallbacks": {stage: list(PROVIDERS) for stage in ("intake", "synthesis", "audit")},
        "research": {"enabled": False},
    }


@pytest.fixture
def advisory_runtime(tmp_path, monkeypatch):
    path = tmp_path / "operator.json"
    path.write_text(json.dumps(_operator_configuration()))
    engine = create_engine(f"sqlite:///{tmp_path / 'advisories.sqlite'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False, info={
        "artifact_directory": tmp_path / "artifacts", "durability_control_directory": tmp_path / "durability",
    })
    runtime = SimpleNamespace(factory=factory, counter=0, operator_path=path)

    def configuration(enabled=True):
        monkeypatch.setenv("ROUND_ROBIN_REAL_MODEL_V0", "1" if enabled else "0")
        operator_settings = Settings(
            provider_config_file=path, paid_access_enabled=True, execution_mode="live",
            artifact_directory=tmp_path / "artifacts",
            durability_control_directory=tmp_path / "durability",
        )
        runtime.settings = operator_settings
        monkeypatch.setattr(frozen_configuration, "settings", operator_settings)
        return run_configuration(operator_settings, "live")

    def seed(configuration, brief=None):
        runtime.counter += 1
        suffix = str(runtime.counter)
        brief = brief or sample_brief()
        run_id, meeting_id = f"run_advisory_{suffix}", f"meeting_advisory_{suffix}"
        preflight_id = f"preflight_advisory_{suffix}"
        with factory.begin() as session:
            if session.get(Owner, "owner_advisory") is None:
                session.add(Owner(id="owner_advisory"))
                session.flush()
            session.add(Meeting(id=meeting_id, owner_id="owner_advisory", title=brief.title))
            session.flush()
            session.add(PreflightRecord(
                id=preflight_id, meeting_id=meeting_id, owner_id="owner_advisory",
                draft_revision=brief.revision, draft_hash=canonical_hash(brief.model_dump(mode="json")),
                configuration_hash=canonical_hash(configuration), payload={},
                expires_at=utcnow() + timedelta(minutes=10),
            ))
            session.flush()
            session.add(Run(
                id=run_id, meeting_id=meeting_id, owner_id="owner_advisory", preflight_id=preflight_id,
                input_snapshot=brief.model_dump(mode="json"), configuration=deepcopy(configuration),
                deployment_epoch=runtime.settings.deployment_epoch,
                initial_admission_expires_at=utcnow() + timedelta(minutes=30),
            ))
            for policy in lock_policies(session, "owner_advisory"):
                policy.spending_locked = False
                policy.limit_usd = "10"
                policy.metadata_json = {**policy.metadata_json, "daily_usd": "10", "monthly_usd": "50"}
        return run_id

    runtime.configuration, runtime.seed = configuration, seed
    try:
        yield runtime
    finally:
        try:
            if hasattr(engine.pool, "checkedout"):
                assert engine.pool.checkedout() == 0
        finally:
            engine.dispose()


def _worker_request(runtime, *, stage="proposal", configuration=None):
    configuration = runtime.configuration() if configuration is None else configuration
    run_id = runtime.seed(configuration)
    with runtime.factory.begin() as session:
        run = session.get(Run, run_id)
        prepare_evidence(session, run)
        step = Step(id=f"step_advisory_{runtime.counter}", run_id=run_id, stage=stage,
                    role_slot_id="openai", provider="openai")
        session.add(step)
        session.flush()
        request = build_request(session, run, step)
    return configuration, request


def _content(packet):
    reference = packet["evidence"][0]["id"]
    stage = packet["stage"]
    return {
        "summary": "Compare the saved offers against the accepted owner brief.",
        "recommendation_option_id": packet["brief"]["options"][0]["id"] if stage != "intake" else None,
        "reference_ids": [reference], "questions": [], "assumptions": ["Confirm supplied scope."],
        "constraints": [
            {"option_id": option["id"], "requirement_id": requirement["id"], "result": "unknown",
             "reason": REASON, "basis_refs": [reference]}
            for option in packet["brief"]["options"] for requirement in packet["brief"]["hard_requirements"]
        ] if stage != "intake" else [],
        "audit_passed": True if stage == "audit" else None, "critical_defects": [],
        "dissent": [], "claims": [], "proposed_changes": [], "objections": [], "objection_responses": [],
    }


def _change(field="goal", value="Replace labels only after the supplier confirms scope.", *, refs=()):
    return {"field": field, "proposed_value_json": json.dumps(value), "reason": REASON, "reference_ids": list(refs)}


def _with_advice(content, *, question=QUESTION, changes=None):
    result = deepcopy(content)
    result["questions"] = [question]
    # A non-intake suggestion may contain incomplete inner JSON and foreign
    # references: it is saved as unconfirmed advice, never as factual support.
    result["proposed_changes"] = changes if changes is not None else [
        _change("hard_requirements", {"id": "requirement_suggested", "description": "Confirm delivery."}, refs=[FOREIGN_REF])
    ]
    return result


def _expected_advisories(content):
    return ([{"code": "stray_question", "question": question} for question in content["questions"]]
            + [{"code": "stray_brief_change", "change": change} for change in content["proposed_changes"]])


def _response(provider, content):
    text = json.dumps(content, ensure_ascii=False)
    if provider == "openai":
        return {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}],
                "usage": {"input_tokens": 100, "output_tokens": 50}}
    if provider == "anthropic":
        return {"stop_reason": "end_turn", "content": [{"type": "text", "text": text}],
                "usage": {"input_tokens": 100, "output_tokens": 50}}
    return {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": text}]}}],
            "usageMetadata": {"promptTokenCount": 100, "totalTokenCount": 150}}


def _packet_from_wire(provider, wire):
    body = json.loads(wire.content)
    if provider == "openai":
        return json.loads(body["input"][0]["content"])
    if provider == "anthropic":
        return json.loads(body["messages"][0]["content"])
    return json.loads(body["contents"][0]["parts"][0]["text"])


def _adapter(provider, configuration, send):
    return HTTPProvider(provider, configuration, api_key="offline-advisory-key", transport=httpx.MockTransport(send))


def _generate(provider, configuration, request, content):
    sent = []

    def send(wire):
        sent.append(wire)
        return httpx.Response(200, headers={"x-request-id": "offline-advisory-receipt"}, json=_response(provider, content))

    return _adapter(provider, configuration, send).generate(request), sent


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("stage", ["proposal", "synthesis", "audit"])
def test_paid_advisories_preserve_every_primary_field_and_accounting(advisory_runtime, provider, stage):
    configuration, request = _worker_request(advisory_runtime, stage=stage)
    primary = _content(request.packet())
    content = _with_advice(primary)
    original = deepcopy(content)
    result, sent = _generate(provider, configuration, request, content)
    assert result.output.model_dump(mode="json") == primary
    assert result.advisories == tuple(_expected_advisories(content))
    assert result.cost_usd == Decimal("0.0007")
    assert result.provider_request_id == "offline-advisory-receipt"
    assert json.loads(result.raw_text) == content == original
    assert len(sent) == 1 and sent[0].method == "POST"
    assert configuration.get("advisory_policy") == request.advisory_policy == ADVISORY_POLICY


@pytest.mark.parametrize("context_only", [False, True])
@pytest.mark.parametrize("advice", ["question", "change"])
def test_preexisting_policies_keep_fatal_nonintake_boundaries(advisory_runtime, context_only, advice):
    configuration = advisory_runtime.configuration(context_only)
    configuration.pop("advisory_policy", None)
    configuration.pop("final_role_policy", None)
    configuration["request_contract_hash"] = OLD_HASHES[(False, context_only)]
    _, request = _worker_request(advisory_runtime, configuration=configuration)
    content = _content(request.packet())
    content["questions" if advice == "question" else "proposed_changes"] = [QUESTION] if advice == "question" else [_change()]
    with pytest.raises(ProviderFailure) as caught:
        _generate("openai", configuration, request, content)
    assert caught.value.code == ("unexpected_clarification" if advice == "question" else "unexpected_brief_change")
    assert caught.value.retryable is False
    assert caught.value.cost_usd == Decimal("0.0007")
    assert caught.value.provider_request_id == "offline-advisory-receipt"


@pytest.mark.parametrize("bad_value", [
    [{"id": "requirement_delivery", "description": "Delivery must be included."}],
    {"id": "requirement_delivery", "description": "Delivery must be included."},
    "{not valid json",
])
def test_bad_inner_intake_changes_drop_individually_and_preserve_confirmation(advisory_runtime, bad_value):
    configuration, request = _worker_request(advisory_runtime, stage="intake")
    content = _content(request.packet())
    invalid = _change("hard_requirements", bad_value)
    if isinstance(bad_value, str):
        invalid["proposed_value_json"] = bad_value
    valid = _change("goal")
    content.update(questions=[QUESTION], proposed_changes=[invalid, valid])
    result, sent = _generate("openai", configuration, request, content)
    expected = {**content, "proposed_changes": [valid]}
    assert result.output.model_dump(mode="json") == expected
    assert result.advisories == ({"code": "invalid_intake_change", "change": invalid},)
    assert len(sent) == 1 and result.cost_usd == Decimal("0.0007")
    assert request.brief["goal"] != json.loads(valid["proposed_value_json"])


@pytest.mark.parametrize("bad_outer", [
    {"field": "hard_requirements", "proposed_value_json": {}, "reason": REASON, "reference_ids": []},
    {"field": "hard_requirements", "proposed_value_json": "[]", "reason": REASON, "reference_ids": [], "extra": True},
])
def test_outer_output_schema_remains_strict(advisory_runtime, bad_outer):
    configuration, request = _worker_request(advisory_runtime, stage="intake")
    content = _content(request.packet())
    content.update(questions=[QUESTION], proposed_changes=[bad_outer, _change()])
    with pytest.raises(ProviderFailure) as caught:
        _generate("openai", configuration, request, content)
    assert caught.value.code == "schema_invalid" and caught.value.retryable
    assert caught.value.cost_usd == Decimal("0.0007")


@pytest.mark.parametrize("stage", ["intake", "synthesis", "audit"])
@pytest.mark.parametrize("primary_path", ["reference_ids", "claim"])
def test_advisory_references_never_authorize_unknown_primary_references(advisory_runtime, stage, primary_path):
    configuration, request = _worker_request(advisory_runtime, stage=stage)
    content = _content(request.packet())
    if stage == "intake":
        bad = _change("hard_requirements", {})
        content.update(questions=[QUESTION], proposed_changes=[bad, _change()])
    else:
        content = _with_advice(content)
    if primary_path == "reference_ids":
        content["reference_ids"] = [FOREIGN_REF]
    else:
        if stage == "intake":
            content["reference_ids"] = [FOREIGN_REF]
        else:
            content["claims"] = [{"alias": "new_claim_1", "proposition": "Supplier delivery is established.",
                                  "kind": "fact", "evidence_status": "supported", "reference_ids": [FOREIGN_REF]}]
    with pytest.raises(ProviderFailure) as caught:
        _generate("openai", configuration, request, content)
    assert caught.value.code == "invalid_reference" and caught.value.retryable


def test_normalization_is_order_independent_idempotent_and_does_not_mutate_sources(advisory_runtime):
    configuration, request = _worker_request(advisory_runtime, stage="synthesis")
    # Only use a new request field when the actual environment-derived saved
    # configuration contains it. Fix 9 therefore exercises its fatal behavior.
    if "advisory_policy" in configuration:
        request = replace(request, advisory_policy=configuration["advisory_policy"])

    @property_settings(max_examples=24, deadline=None, derandomize=True)
    @given(question_count=st.integers(1, 3), change_count=st.integers(0, 5),
           reverse=st.booleans(), unicode_text=st.booleans())
    def exercise(question_count, change_count, reverse, unicode_text):
        text = "界" if unicode_text else "scope"
        content = _content(request.packet())
        content["questions"] = [f"Confirm {text} item {index}?" for index in range(question_count)]
        content["proposed_changes"] = [_change("goal", {"unconfirmed": f"{text} {index}"}, refs=[FOREIGN_REF])
                                      for index in range(change_count)]
        if reverse:
            content["questions"].reverse()
            content["proposed_changes"].reverse()
            content["constraints"].reverse()
        source = ProviderOutput.model_validate(content)
        source_before, request_before = deepcopy(source.model_dump(mode="json")), deepcopy(request.brief)
        accepted = validate_output(source, request)
        expected = {**content, "questions": [], "proposed_changes": []}
        assert accepted.model_dump(mode="json") == expected
        assert validate_output(accepted, request).model_dump(mode="json") == expected
        assert source.model_dump(mode="json") == source_before
        assert request.brief == request_before

    exercise()


def test_saved_policy_wins_over_reversed_environment_and_fences_mismatched_adapters(advisory_runtime):
    enabled, flagged = _worker_request(advisory_runtime, stage="synthesis")
    legacy, old = _worker_request(advisory_runtime, configuration=advisory_runtime.configuration(False))
    # First establish the repaired behavior; a missing marker on Fix 9 is not
    # the reason this test fails on that revision.
    result, _ = _generate("openai", enabled, flagged, _with_advice(_content(flagged.packet())))
    assert result.output.questions == [] and result.advisories
    assert enabled["advisory_policy"] == ADVISORY_POLICY
    assert enabled["request_contract_hash"] != OLD_HASHES[(False, True)]
    for environment in (False, True):
        advisory_runtime.configuration(environment)
        with advisory_runtime.factory() as session:
            for run_id in (flagged.run_id, old.run_id):
                assert frozen_configuration.verify_frozen_configuration(session.get(Run, run_id)) > utcnow()
            new_request = build_request(session, session.get(Run, flagged.run_id), session.get(Step, flagged.step_id))
            old_request = build_request(session, session.get(Run, old.run_id), session.get(Step, old.step_id))
        normalized = validate_output(ProviderOutput.model_validate(_with_advice(_content(new_request.packet()))), new_request)
        assert normalized.questions == [] and normalized.proposed_changes == []
        with pytest.raises(ProviderFailure, match="unexpected_clarification"):
            content = _content(old_request.packet())
            content["questions"] = [QUESTION]
            validate_output(ProviderOutput.model_validate(content), old_request)
    for configuration, request in ((legacy, flagged), (enabled, old)):
        sent = []
        with pytest.raises(ProviderFailure) as caught:
            _adapter("openai", configuration, lambda wire: sent.append(wire)).generate(request)
        assert (caught.value.code, caught.value.may_have_sent) == ("invalid_request_limits", False)
        assert sent == []


@pytest.mark.parametrize("inference,context_only", [(False, False), (False, True), (True, False), (True, True)])
def test_literal_preexisting_contracts_resume_under_both_environments(advisory_runtime, inference, context_only):
    if inference:
        operator = json.loads(advisory_runtime.operator_path.read_text())
        operator["models"] = {"openai": "gpt-5", "anthropic": "claude-sonnet-4-6", "google": "gemini-3-flash-preview"}
        advisory_runtime.operator_path.write_text(json.dumps(operator))
    configuration = advisory_runtime.configuration(context_only)
    configuration.pop("advisory_policy", None)
    configuration.pop("final_role_policy", None)
    configuration["request_contract_hash"] = OLD_HASHES[(inference, context_only)]
    run_id = advisory_runtime.seed(configuration)
    for environment in (True, False):
        advisory_runtime.configuration(environment)
        with advisory_runtime.factory() as session:
            assert frozen_configuration.verify_frozen_configuration(session.get(Run, run_id)) > utcnow()


@pytest.mark.parametrize("corruption", ["missing_advisory", "missing_context", "old_hash", "invalid_marker"])
def test_new_frozen_contract_rejects_missing_or_changed_marker(advisory_runtime, corruption):
    configuration = advisory_runtime.configuration()
    if corruption == "missing_advisory":
        configuration.pop("advisory_policy", None)
    elif corruption == "missing_context":
        configuration.pop("real_model_policy", None)
    elif corruption == "old_hash":
        configuration["request_contract_hash"] = OLD_HASHES[(False, True)]
    else:
        configuration["advisory_policy"] = "real-model-v0-advisory-v999"
    run_id = advisory_runtime.seed(configuration)
    with advisory_runtime.factory() as session, pytest.raises(BudgetDenied, match="^frozen_request_contract_changed$"):
        frozen_configuration.verify_frozen_configuration(session.get(Run, run_id))


def _drive_paid_run(runtime, configuration, *, add_advice, brief=None, question=None):
    run_id = runtime.seed(configuration, brief)
    sent, expected, callback_errors = [], {}, []
    initial_evidence = None
    registry = {}
    for provider in PROVIDERS:
        def send(wire, provider=provider):
            nonlocal initial_evidence
            packet = _packet_from_wire(provider, wire)
            with runtime.factory() as session:
                attempts = list(session.scalars(select(Attempt).where(Attempt.run_id == run_id, Attempt.status == "authorized")))
                assert len(attempts) == 1
                attempt = attempts[0]
                operation = session.get(BudgetOperation, attempt.id)
                assert operation is not None and operation.status == "reserved"
                assert attempt.request_json == packet
                saved_evidence = {row.id: deepcopy(row.content) for row in session.scalars(
                    select(EvidenceRecord).where(EvidenceRecord.run_id == run_id))}
                saved_run = session.get(Run, run_id)
                if packet["stage"] == "intake":
                    # Intake receives a validated ephemeral view. Native
                    # preparation freezes accepted sources at the first proposal.
                    assert not saved_run.configuration.get("evidence_prepared")
                    assert saved_evidence == {}
                else:
                    assert saved_run.configuration.get("evidence_prepared")
                    assert saved_evidence
                    if initial_evidence is None:
                        assert packet["stage"] == "proposal"
                        initial_evidence = saved_evidence
                    assert saved_evidence == initial_evidence
            content = _content(packet)
            if add_advice and ((packet["stage"] == "proposal" and provider in {"openai", "anthropic"})
                               or packet["stage"] in {"synthesis", "audit"}):
                content["questions"] = [question if question is not None else f"{provider} {packet['stage']}: {QUESTION}"]
                if packet["stage"] == "synthesis":
                    content["proposed_changes"] = [_change("horizon_months", 24, refs=[FOREIGN_REF])]
            sent.append((provider, packet["stage"]))
            expected[attempt.step_id] = deepcopy(content)
            return httpx.Response(200, headers={"x-request-id": f"offline-{provider}-{packet['stage']}"}, json=_response(provider, content))

        def checked_send(wire, send=send, provider=provider):
            try:
                return send(wire)
            except Exception as error:
                callback_errors.append(f"{provider}: {type(error).__name__}: {error}")
                raise

        registry[provider] = _adapter(provider, configuration, checked_send)
    for _ in range(15):
        with runtime.factory.begin() as session:
            run = session.get(Run, run_id)
            if run.status in {"completed", "completed_with_limitations", "failed"}:
                break
            advance_run(session, run)
            pending = list(session.scalars(select(Step.id).where(Step.run_id == run_id, Step.status == "pending")))
        for step_id in pending:
            execute_step(step_id, session_factory=runtime.factory, adapter_registry=registry)
            with runtime.factory() as session:
                step = session.get(Step, step_id)
                assert step.status == "succeeded", (step.stage, step.status, step.error_code, callback_errors)
    else:
        pytest.fail("The paid deliberation did not settle in its ordinary stage count")
    return run_id, sent, expected, registry


def _report_facts(report):
    # IDs and exact provenance are unique to each run. These are the report's
    # substantive conclusions that unconfirmed advice must leave unchanged.
    return {
        "recommendation": report["recommendation"], "readiness": report["readiness"],
        "readiness_reasons": report["readiness_reasons"], "tradeoff": report["tradeoff"],
        "next_action": report["next_action"], "what_would_change_answer": report["what_would_change_answer"],
        "comparison": [
            {key: row[key] for key in ("option_id", "label", "role", "total", "known_subtotal", "horizon_months", "currency")}
            | {"constraints": [{key: cell[key] for key in ("requirement_id", "result", "method", "reason")}
                               for cell in row["constraint_results"]]}
            for row in report["comparison"]
        ],
    }


def test_native_funded_workers_retain_advice_publish_it_and_never_resend(advisory_runtime):
    configuration = advisory_runtime.configuration()
    expanded = sample_brief().model_dump(mode="json")
    expanded["hard_requirements"].extend([
        {"id": f"requirement_extra_{index}", "description": f"Confirm supplier operating condition {index}.",
         "origin": "user_supplied", "metric": "manual", "operator": "manual", "threshold": None}
        for index in range(7)
    ])
    brief = type(sample_brief()).model_validate(expanded)
    baseline_id, baseline_sent, _, _ = _drive_paid_run(advisory_runtime, configuration, add_advice=False, brief=brief)
    with advisory_runtime.factory() as session:
        baseline_report = deepcopy(session.scalar(select(ReportVersion).where(ReportVersion.run_id == baseline_id)).content)
        assert baseline_report["next_evidence_count"] > 20 and len(baseline_report["next_evidence"]) == 20
    # A restart turns the environment flag off while the accepted configuration
    # and every subsequent authorization retain the original policy.
    advisory_runtime.configuration(False)
    run_id, sent, expected, registry = _drive_paid_run(advisory_runtime, configuration, add_advice=True, brief=brief)
    with advisory_runtime.factory() as session:
        run = session.get(Run, run_id)
        assert run.status == "completed" and run.stop_reason == "protocol_complete"
        assert run.input_snapshot == expanded
        assert run.configuration["resolved_brief"]["horizon_months"] == 12
        assert run.configuration["resolved_brief"]["goal"] == run.input_snapshot["goal"]
        steps = list(session.scalars(select(Step).where(Step.run_id == run_id)))
        attempts = list(session.scalars(select(Attempt).where(Attempt.run_id == run_id)))
        assert len(steps) == len(attempts) == len(sent) == len(baseline_sent) == 6
        assert Counter(stage for _, stage in sent) == {"intake": 1, "proposal": 3, "synthesis": 1, "audit": 1}
        assert all(step.status == "succeeded" and step.calls == 1 for step in steps)
        assert all(attempt.configuration.get("advisory_policy") == ADVISORY_POLICY for attempt in attempts)
        assert sum((Decimal(item.settled_usd) for item in attempts), Decimal("0")) == Decimal("0.0042")
        events = list(session.scalars(select(Event).where(Event.run_id == run_id)))
        warnings = [event for event in events if event.event_type == "content.advisories_retained"]
        assert len(warnings) == 4
        all_advisories = []
        for step in steps:
            source = expected[step.id]
            primary = {**source, "questions": [], "proposed_changes": []}
            assert step.result_json["output"] == primary
            metadata = _expected_advisories(source) if step.stage != "intake" else []
            assert step.result_json.get("advisories", []) == metadata
            all_advisories.extend(metadata)
            attempt = next(item for item in attempts if item.step_id == step.id)
            assert attempt.response_json == step.result_json
            operation = session.get(BudgetOperation, attempt.id)
            assert operation.status == "settled" and Decimal(operation.settled_usd) == Decimal("0.0007")
            if metadata:
                warning = next(event for event in warnings if event.payload["step_id"] == step.id)
                assert warning.payload["count"] == len(metadata)
                assert warning.payload["codes"] == sorted({item["code"] for item in metadata})
                assert QUESTION not in json.dumps(warning.payload) and FOREIGN_REF not in json.dumps(warning.payload)
        assert len(all_advisories) == 5
        report_row = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id))
        report = deepcopy(report_row.content)
        assert _report_facts(report) == _report_facts(baseline_report)
        assert report["next_evidence_count"] == baseline_report["next_evidence_count"] + len(all_advisories)
        assert len(report["next_evidence"]) == 20
        questions = [item["question"] for item in report["next_evidence"]]
        for advisory in all_advisories:
            if advisory["code"] == "stray_question":
                assert advisory["question"] in questions
                item = next(item for item in report["next_evidence"] if item["question"] == advisory["question"])
                source_step = next(step for step in steps if advisory in step.result_json.get("advisories", []))
                assert item["basis_refs"] == [source_step.id]
        change_items = [item for item in report["next_evidence"] if "revise horizon months" in item["question"]]
        assert len(change_items) == 1 and "24" in change_items[0]["request_text"]
        assert change_items[0]["basis_refs"] == [next(step.id for step in steps if step.stage == "synthesis")]
        assert "unconfirmed" in change_items[0]["affected_conclusion"].lower()
        assert FOREIGN_REF not in json.dumps(report["essential_dependencies"])
        assert FOREIGN_REF not in json.dumps(report["comparison"])
        evidence_before = {row.id: deepcopy(row.content) for row in session.scalars(select(EvidenceRecord).where(EvidenceRecord.run_id == run_id))}
        assert FOREIGN_REF not in evidence_before
        saved_step_results = {step.id: deepcopy(step.result_json) for step in steps}
        report_id, report_content = report_row.id, deepcopy(report_row.content)
    for step_id in saved_step_results:
        execute_step(step_id, session_factory=advisory_runtime.factory, adapter_registry=registry)
    with advisory_runtime.factory() as session:
        advance_run(session, session.get(Run, run_id))
        assert len(sent) == 6
        assert len(list(session.scalars(select(Attempt).where(Attempt.run_id == run_id)))) == 6
        assert session.get(ReportVersion, report_id).content == report_content
        assert {row.id: row.content for row in session.scalars(select(EvidenceRecord).where(EvidenceRecord.run_id == run_id))} == evidence_before
        assert {row.id: row.result_json for row in session.scalars(select(Step).where(Step.run_id == run_id))} == saved_step_results


def test_native_intake_keeps_valid_sibling_and_requires_explicit_confirmation(advisory_runtime):
    configuration = advisory_runtime.configuration()
    run_id = advisory_runtime.seed(configuration)
    invalid = _change("hard_requirements", [{"id": "requirement_delivery", "description": "Delivery included."}])
    valid = _change("goal")
    sent = []

    def send(wire):
        packet = _packet_from_wire("openai", wire)
        assert packet["stage"] == "intake"
        content = _content(packet)
        content.update(questions=[QUESTION], proposed_changes=[invalid, valid])
        sent.append(wire)
        return httpx.Response(200, json=_response("openai", content))

    registry = {"openai": _adapter("openai", configuration, send)}
    with advisory_runtime.factory.begin() as session:
        advance_run(session, session.get(Run, run_id))
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.status == "pending"))
        assert step_id is not None
    execute_step(step_id, session_factory=advisory_runtime.factory, adapter_registry=registry)
    with advisory_runtime.factory.begin() as session:
        step = session.get(Step, step_id)
        assert step.status == "succeeded", (step.status, step.error_code)
        advance_run(session, session.get(Run, run_id))
    with advisory_runtime.factory() as session:
        run, step = session.get(Run, run_id), session.get(Step, step_id)
        assert run.status == "awaiting_input" and run.stage == "intake"
        assert run.configuration["questions"] == [QUESTION]
        assert run.configuration["proposed_changes"] == [valid]
        assert run.input_snapshot == sample_brief().model_dump(mode="json")
        assert run.configuration["proposed_brief"] == run.input_snapshot
        assert step.result_json["advisories"] == [{"code": "invalid_intake_change", "change": invalid}]
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
        assert attempt.response_json == step.result_json and Decimal(attempt.settled_usd) == Decimal("0.0007")
        assert len(list(session.scalars(select(Step).where(Step.run_id == run_id)))) == len(sent) == 1
        assert session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id)) is None



def test_transport_cleanup_keeps_accepted_advisories_and_paid_receipt(advisory_runtime):
    configuration, request = _worker_request(advisory_runtime, stage="synthesis")
    primary = _content(request.packet())
    content = _with_advice(primary)
    sent, close_calls = [], []

    class FailingCloseTransport(httpx.MockTransport):
        def close(self):
            super().close()
            close_calls.append(True)
            raise httpx.CloseError("Synthetic transport cleanup failure after accepted body")

    def send(wire):
        sent.append(wire)
        return httpx.Response(200, headers={"x-request-id": "offline-advisory-cleanup"},
                              json=_response("openai", content))

    result = HTTPProvider("openai", configuration, api_key="offline-advisory-key",
                          transport=FailingCloseTransport(send)).generate(request)
    assert close_calls == [True]
    assert len(sent) == 1 and sent[0].method == "POST"
    assert result.output.model_dump(mode="json") == primary
    assert result.advisories == tuple(_expected_advisories(content))
    assert result.provider_request_id == "offline-advisory-cleanup"
    assert result.cost_usd == Decimal("0.0007")
    assert json.loads(result.raw_text) == content


def test_repeated_question_coalesces_saved_sources_and_survives_exports(advisory_runtime):
    configuration = advisory_runtime.configuration()
    baseline_id, _, _, _ = _drive_paid_run(advisory_runtime, configuration, add_advice=False)
    with advisory_runtime.factory() as session:
        baseline = session.scalar(select(ReportVersion).where(ReportVersion.run_id == baseline_id))
        baseline_count = baseline.content["next_evidence_count"]
    run_id, sent, expected, registry = _drive_paid_run(
        advisory_runtime, configuration, add_advice=True, question=QUESTION,
    )
    with advisory_runtime.factory() as session:
        run = session.get(Run, run_id)
        steps = list(session.scalars(select(Step).where(Step.run_id == run_id)))
        assert run.status == "completed" and len(sent) == len(steps) == 6
        assert len(list(session.scalars(select(Attempt).where(Attempt.run_id == run_id)))) == 6
        sources = [step for step in steps if QUESTION in expected[step.id]["questions"]]
        assert len(sources) == 4 and {step.stage for step in sources} == {"proposal", "synthesis", "audit"}
        assert len({step.provider for step in sources}) >= 2
        row = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id))
        original, report_id = deepcopy(row.content), row.id
        report = read_runtime_report(session, row)
        items = [item for item in report["next_evidence"] if item["question"] == QUESTION]
        assert len(items) == 1
        item = items[0]
        assert item["request_text"] == QUESTION
        assert set(item["basis_refs"]) == {step.id for step in sources}
        assert len(item["basis_refs"]) == len(set(item["basis_refs"])) == 4
        assert item["id"] and len(item["id"]) <= 96
        # Four repeated questions add one item; the synthesis change adds one.
        assert report["next_evidence_count"] == baseline_count + 2
        identities = [row["id"] for row in report["next_evidence"]]
        assert len(identities) == len(set(identities))
        assert read_runtime_report(session, row)["next_evidence"] == report["next_evidence"]
        assert row.content == original
        step_ids = [step.id for step in steps]
    for file_format in ("markdown", "pdf"):
        blob, _ = render_saved_report(report, file_format, title="Saved supplier confirmation", sources=[])
        text = (blob.decode() if file_format == "markdown" else
                "\n".join(page.extract_text() for page in PdfReader(BytesIO(blob)).pages))
        assert QUESTION in " ".join(text.split())
    for step_id in step_ids:
        execute_step(step_id, session_factory=advisory_runtime.factory, adapter_registry=registry)
    with advisory_runtime.factory() as session:
        row = session.get(ReportVersion, report_id)
        reread = read_runtime_report(session, row)
        assert row.content == original
        assert reread["next_evidence"] == report["next_evidence"]
        assert reread["next_evidence_count"] == report["next_evidence_count"]
        assert len(sent) == 6



def test_native_intake_retains_duplicate_fields_and_confirms_valid_siblings(advisory_runtime):
    configuration = advisory_runtime.configuration()
    run_id = advisory_runtime.seed(configuration)
    goal_a = _change("goal", "Replace labels after confirming the supplier scope.")
    horizon = _change("horizon_months", 120)
    goal_b = _change("goal", "Replace labels after confirming the complete delivery schedule.")
    invalid = _change("hard_requirements", [{"id": "requirement_delivery", "description": "Confirm delivery."}])
    sibling = _change("question", "Which supplier can confirm the complete installation scope?")
    changes = [goal_a, horizon, goal_b, invalid, sibling]
    survivors = [horizon, sibling]
    retained = [{"code": "duplicate_intake_field", "change": change} for change in (goal_a, goal_b)]
    retained.append({"code": "invalid_intake_change", "change": invalid})
    sent = []

    def send(wire):
        packet = _packet_from_wire("openai", wire)
        content = _content(packet)
        content.update(questions=[], proposed_changes=changes)
        sent.append(wire)
        return httpx.Response(200, headers={"x-request-id": "offline-duplicate-intake"},
                              json=_response("openai", content))

    registry = {"openai": _adapter("openai", configuration, send)}
    with advisory_runtime.factory.begin() as session:
        advance_run(session, session.get(Run, run_id))
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id, Step.status == "pending"))
        assert step_id is not None and session.get(Step, step_id).stage == "intake"
    execute_step(step_id, session_factory=advisory_runtime.factory, adapter_registry=registry)
    with advisory_runtime.factory.begin() as session:
        step = session.get(Step, step_id)
        assert step.status == "succeeded", (step.status, step.error_code)
        advance_run(session, session.get(Run, run_id))
    with advisory_runtime.factory() as session:
        run, step = session.get(Run, run_id), session.get(Step, step_id)
        assert run.status == "awaiting_input" and run.stage == "intake"
        assert run.configuration["proposed_changes"] == survivors
        assert run.configuration["questions"]
        assert run.input_snapshot == sample_brief().model_dump(mode="json")
        assert run.configuration["proposed_brief"] == run.input_snapshot
        assert step.result_json["output"]["questions"] == []
        assert step.result_json["output"]["proposed_changes"] == survivors
        assert step.result_json["advisories"] == retained
        packet = _packet_from_wire("openai", sent[0])
        expected_primary = {**_content(packet), "proposed_changes": survivors}
        assert step.result_json["output"] == expected_primary
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == step_id))
        assert attempt.response_json == step.result_json and attempt.request_json == packet
        assert run.configuration["funded"] is True
        assert attempt.configuration.get("advisory_policy") == ADVISORY_POLICY
        assert attempt.provider_request_id == "offline-duplicate-intake"
        assert Decimal(attempt.settled_usd) == Decimal("0.0007")
        operation = session.get(BudgetOperation, attempt.id)
        assert operation.status == "settled" and Decimal(operation.settled_usd) == Decimal("0.0007")
        warnings = list(session.scalars(select(Event).where(
            Event.run_id == run_id, Event.event_type == "content.advisories_retained")))
        assert len(warnings) == 1
        assert warnings[0].payload == {"step_id": step_id, "count": 3, "codes": ["duplicate_intake_field", "invalid_intake_change"]}
        assert step.calls == len(sent) == 1 and sent[0].method == "POST"
        assert len(list(session.scalars(select(Attempt).where(Attempt.run_id == run_id)))) == 1
        assert len(list(session.scalars(select(Step).where(Step.run_id == run_id)))) == 1
        assert session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id)) is None
