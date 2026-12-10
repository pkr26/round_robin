from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import application, client, command, create, start
from backend.tests.test_orchestration import drain, factory, seed
from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_providers import configuration, packet, response_for
from round_robin.api.auth import require_owner
from round_robin.api.preflight import run_configuration
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Event, Owner, ReportVersion, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.operations.recovery import OperationError, reconcile
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import BudgetDenied, authorize_operation, reconcile_operation
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import ProviderFailure, ProviderOutput, validate_output
from round_robin.providers.http import HTTPProvider
from round_robin.providers.simulated import SimulatedProvider


PROVIDERS = ("openai", "anthropic", "google")


def _enable_funding(factory, owner, *, daily="10"):
    with factory.begin() as session:
        for policy in lock_policies(session, owner):
            policy.spending_locked = False
            policy.limit_usd = daily
            policy.metadata_json = {**policy.metadata_json, "daily_usd": daily, "monthly_usd": "50"}


def _live_settings(tmp_path, monkeypatch):
    path = tmp_path / "synthetic-providers.json"
    config = synthetic_configuration()
    for capability in config["capabilities"].values():
        capability["context_window_tokens"] = 400_000
    path.write_text(json.dumps(config), encoding="utf-8")
    settings = replace(
        Settings(), paid_access_enabled=True, execution_mode="live", provider_config_file=path, artifact_directory=tmp_path / "artifacts",
    )
    monkeypatch.setattr("round_robin.orchestration.configuration.settings", settings)
    return settings


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="budget-admission-4")
def test_budget_admission_4(tmp_path, monkeypatch):
    settings = _live_settings(tmp_path, monkeypatch)
    application = create_app(f"sqlite:///{tmp_path / 'feasibility.sqlite'}", settings=settings, initialize=True)
    db = application.state.session_factory
    valid = synthetic_configuration()
    future = synthetic_configuration()
    for prices in future["pricing"].values():
        prices["effective_date"] = (utcnow() + timedelta(days=2)).date().isoformat()
    single_auditor = synthetic_configuration()
    single_auditor["fallbacks"]["audit"] = ["openai"]
    accepted = []

    try:
        with TestClient(application) as client:
            meeting = create(client)
            _enable_funding(db, "owner_local")
            route = f"/api/meetings/{meeting['id']}"

            def quote(config):
                settings.provider_config_file.write_text(json.dumps(config), encoding="utf-8")
                return client.post(f"{route}/preflight", json=command(
                    expected_draft_revision=meeting["draft_revision"], mode="live",
                ))

            healthy = quote(valid)
            assert healthy.status_code == 200 and not healthy.json()["blockers"]
            for concern, config in (("a future tariff", future), ("no independent auditor", single_auditor)):
                response = quote(config)
                if response.status_code == 422:
                    assert response.json()["error"]["code"] == "provider_configuration_invalid"
                    continue
                assert response.status_code == 200, response.text
                started = client.post(f"{route}/runs", json=command(
                    expected_draft_revision=meeting["draft_revision"], preflight_id=response.json()["id"],
                ))
                if started.status_code == 202:
                    assert response.json()["blockers"] == [] and started.json()["status"] == "queued"
                    accepted.append(concern)
                else:
                    assert started.status_code in {409, 422}, started.text
                    assert started.json()["error"]["command_outcome"] == "not_committed"
        if accepted:
            with db() as session:
                assert session.scalar(select(BudgetOperation.id)) is None
            raise AuditBehaviorFailure("budget-admission-4", f"Live Start accepted operator configuration with {accepted}")
    finally:
        application.state.engine.dispose()


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="budget-admission-5")
def test_budget_admission_5(application, client, monkeypatch):
    issued_at = utcnow()
    now = [issued_at]
    monkeypatch.setattr("round_robin.api.preflight.utcnow", lambda: now[0])
    monkeypatch.setattr("round_robin.orchestration.admission.utcnow", lambda: now[0])
    monkeypatch.setattr("round_robin.orchestration.budget.utcnow", lambda: now[0])
    monkeypatch.setattr("round_robin.orchestration.controller.utcnow", lambda: now[0])
    owner = ["owner_queue_0"]
    monkeypatch.setitem(application.dependency_overrides, require_owner, lambda: owner[0])
    db = application.state.session_factory
    accepted = []
    refused = []
    for index in range(8):
        owner[0] = f"owner_queue_{index}"
        with db.begin() as session:
            session.add(Owner(id=owner[0]))
        meeting = create(client)
        result = start(client, meeting)
        if result.status_code == 202:
            accepted.append(result.json()["id"])
        else:
            assert result.status_code == 409, result.text
            refused.append(result.json()["error"]["code"])

    assert accepted and len(accepted) + len(refused) == 8
    with db.begin() as session:
        for offset, identity in enumerate(accepted):
            session.get(Run, identity).created_at = issued_at + timedelta(microseconds=offset)
    expired = []
    admitted = []
    for index, identity in enumerate(accepted):
        now[0] = issued_at + timedelta(minutes=5 * index)
        with db.begin() as session:
            run = lock_work_run(session, identity)
            advance_run(session, run)
            if run.status == "failed" and run.stop_reason == "admission_expired":
                assert run.first_admitted_at is None
                expired.append(identity)
            else:
                assert run.status == "running", (run.id, run.status, run.stop_reason)
                assert run.first_admitted_at is not None
                admitted.append(identity)
                run.status, run.stage = "completed", "finished"
    if expired and len(accepted) == 8 and len(admitted) == 6:
        raise AuditBehaviorFailure(
            "budget-admission-5", "Start accepted more queue tickets than a realistic single-slot load could admit",
        )
    assert not expired


@pytest.fixture
def funded_run(factory, tmp_path, monkeypatch):
    settings = _live_settings(tmp_path, monkeypatch)
    config = run_configuration(settings, "live")
    run_id = seed(factory, config=config)
    _enable_funding(factory, "owner_test")
    return factory, run_id, config


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="budget-admission-7")
def test_budget_admission_7(funded_run):
    db, run_id, _ = funded_run
    with db.begin() as session:
        session.add(Owner(id="owner_old_charge"))
        session.flush()
        session.add(BudgetOperation(
            id="operation_earlier_charge", owner_id="owner_old_charge", kind="diagnostic", status="unknown",
            authorized_at=utcnow(), reserved_usd="0.10", metadata_json={},
        ))
        run = lock_work_run(session, run_id)
        advance_run(session, run)
        assert run.status == "running"

    booking = reconcile(db, "operation_earlier_charge", conservative_usd="0.12")
    assert booking["status"] == "unknown"
    try:
        reconcile(db, "operation_earlier_charge", conservative_usd="1e31")
    except (BudgetDenied, ValueError, OperationError) as error:
        assert any(part in str(error).lower() for part in ("amount", "limit", "ledger_integrity", "range"))
    with db.begin() as session:
        run = lock_work_run(session, run_id)
        prior = session.get(BudgetOperation, "operation_earlier_charge")
        try:
            authorize_operation(session, run, "operation_new_charge", "diagnostic", "0.01", model_call=False)
        except BudgetDenied as error:
            if str(error) == "ledger_integrity_failed" and Decimal(prior.metadata_json["conservative_booking_usd"]) == Decimal("1e31"):
                raise AuditBehaviorFailure(
                    "budget-admission-7", "An out-of-range operator booking halted another owner's authorization",
                ) from error
            raise
        assert Decimal(prior.metadata_json["conservative_booking_usd"]) == Decimal("0.12")


def _adapter(provider, send, config=None):
    return HTTPProvider(
        provider, config or configuration(provider), transport=httpx.MockTransport(send), api_key="synthetic-offline",
    )


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="budget-admission-8")
def test_budget_admission_8(funded_run):
    db, run_id, _ = funded_run
    response = response_for("google")
    response["usageMetadata"] = {
        "promptTokenCount": 1000, "candidatesTokenCount": 500, "thoughtsTokenCount": 9500, "totalTokenCount": 11000,
    }
    sent = []

    def send(wire):
        sent.append(wire)
        return httpx.Response(200, json=response)

    adapter = _adapter("google", send)
    bound = adapter.conservative_bound(packet())
    with db.begin() as session:
        run = lock_work_run(session, run_id)
        advance_run(session, run)
        assert run.status == "running"
        step = session.scalar(select(Step).where(Step.run_id == run_id))
        authorize_operation(session, run, "operation_overrun", "model", bound, step=step)
    result = adapter.generate(packet())
    assert len(sent) == 1 and result.cost_usd > bound
    with db.begin() as session:
        lock_work_run(session, run_id)
        receipt = reconcile_operation(session, "operation_overrun", result.cost_usd)
        assert Decimal(receipt.settled_usd) == result.cost_usd
    with db() as session:
        alert = session.scalar(select(Event.id).where(Event.run_id == run_id, Event.event_type == "usage.overrun"))
        if alert is None:
            raise AuditBehaviorFailure(
                "budget-admission-8", "A confirmed charge larger than the authorized bound was recorded silently",
            )


class ScriptedAdviser:
    def __init__(self, provider, config, alter):
        self.provider = provider
        self.model = config["models"][provider]
        self.config = config
        self.simulator = SimulatedProvider(provider)
        self.alter = alter

    def conservative_bound(self, request):
        def refuse(_):
            pytest.fail("Computing a budget bound sent an unexpected request")

        return _adapter(self.provider, refuse, self.config).conservative_bound(request)

    def generate(self, request):
        def send(wire):
            standard = self.simulator.generate(request).output.model_dump(mode="json")
            return httpx.Response(200, json=response_for(self.provider, self.alter(self.provider, request, wire, standard)))

        return _adapter(self.provider, send, self.config).generate(request)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="providers-text-7")
def test_providers_text_7(application, client):
    meeting = create(client)
    started = start(client, meeting)
    assert started.status_code == 202, started.text
    run_id = started.json()["id"]
    log = []
    concern = "The provisional Supplier B quote might omit installation."

    class IntakeAdviser(SimulatedProvider):
        def generate(self, request):
            result = super().generate(request)
            log.append((request.stage, request.open_objections))
            if request.stage != "intake":
                return result
            response = result.output.model_dump(mode="json")
            response["questions"] = ["Does Supplier B include installation?"]
            response["critical_defects"] = [concern]
            output = ProviderOutput.model_validate(response)
            validate_output(output, request)
            return replace(result, output=output)

    db = application.state.session_factory
    registry = {provider: IntakeAdviser(provider) for provider in PROVIDERS}
    drain(db, registry)
    with db() as session:
        run = session.get(Run, run_id)
        assert run.status == "awaiting_input" and run.configuration["questions"] == ["Does Supplier B include installation?"]
        version = run.version
    amended = {**meeting["draft"], "user_facts": [*meeting["draft"]["user_facts"], "Supplier B confirmed installation is included at zero cost."]}
    confirmed = client.post(f"/api/runs/{run_id}/clarifications", json=command(expected_run_version=version, brief=amended))
    assert confirmed.status_code == 200, confirmed.text
    drain(db, registry)
    with db() as session:
        report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id)).content
    issues = [issue for issue in report["issues"] if issue["source_stage"] == "intake" and issue["concern"] == concern]
    if issues:
        assert any(issue["severity"] == "critical" and issue["status"] == "open" for issue in issues)
        assert any(stage == "synthesis" and issues[0]["id"] in {item["id"] for item in obligations} for stage, obligations in log)
        assert report["assessment"]["unresolved_critical_defect"]
        raise AuditBehaviorFailure(
            "providers-text-7", "A provisional intake concern became an open obligation after the owner corrected the brief",
        )
    assert not report["assessment"]["unresolved_critical_defect"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="providers-text-8")
def test_providers_text_8(funded_run):
    db, run_id, config = funded_run
    retried_packets = []
    previous_phrase = "The quote states that installation is included."

    def duplicate_constraint(provider, request, wire, content):
        if request.stage != "synthesis":
            return content
        assert provider == "openai"
        sent_packet = json.loads(json.loads(wire.content)["input"][0]["content"])
        retried_packets.append(sent_packet)
        if len(retried_packets) == 1:
            option = request.brief["options"][0]["id"]
            requirement = next(item["id"] for item in request.brief["hard_requirements"] if item["metric"] == "manual")
            verdict = {
                "option_id": option, "requirement_id": requirement, "result": "pass", "reason": previous_phrase,
                "basis_refs": [next(iter(sorted(request.allowed_reference_ids)))],
            }
            content["constraints"] = [verdict, verdict]
        return content

    registry = {provider: ScriptedAdviser(provider, config, duplicate_constraint) for provider in PROVIDERS}
    drain(db, registry)
    with db() as session:
        synthesis = session.scalar(select(Step).where(Step.run_id == run_id, Step.stage == "synthesis"))
        receipts = list(session.scalars(select(Attempt).where(Attempt.step_id == synthesis.id)))
        assert len(receipts) == 2 and synthesis.status == "succeeded"
        failed = next(receipt for receipt in receipts if receipt.status != "succeeded")
        assert failed.response_json["error_code"] == "schema_invalid"
    assert len(retried_packets) == 2 and not retried_packets[0]["repair"] and retried_packets[1]["repair"]
    second = retried_packets[1]
    diagnostics = second["repair_diagnostics"]
    if diagnostics == [{"code": "schema_invalid", "path": "$"}] and previous_phrase not in json.dumps(second):
        raise AuditBehaviorFailure(
            "providers-text-8", "The repair request gave no indication of which constraint was duplicated",
        )
    assert any("constraints" in diagnostic.get("path", "") for diagnostic in diagnostics)
    assert previous_phrase in json.dumps(second)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="real-llm-robustness-10")
def test_real_llm_robustness_10():
    cases = [
        ("google", 429, {}, {"error": {
            "code": 429, "status": "RESOURCE_EXHAUSTED",
            "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "37s"}],
        }}, ("rate_limit", True, 37), ("rate_limit", True, 3)),
        ("anthropic", 529, {"Retry-After": "30"}, {"error": {"type": "overloaded_error"}},
         ("transient", True, 30), ("transient", True, None)),
        ("openai", 429, {}, {"error": {"code": "insufficient_quota", "type": "insufficient_quota"}},
         ("credit_exhausted", False, None), ("rate_limit", True, 3)),
    ]
    missed = []
    for provider, status, headers, body, wanted, known in cases:
        sent = []

        def send(wire):
            sent.append(wire)
            return httpx.Response(status, headers=headers, json=body)

        with pytest.raises(ProviderFailure) as failure:
            _adapter(provider, send).generate(packet("synthesis"))
        assert len(sent) == 1
        value = failure.value
        actual = (value.code, value.retryable, value.retry_after)
        if actual == known:
            missed.append(provider)
        else:
            assert actual == wanted
    if missed:
        raise AuditBehaviorFailure(
            "real-llm-robustness-10", f"Retry scheduling lost explicit overload guidance or billing exhaustion for {missed}",
        )


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="real-llm-robustness-11")
def test_real_llm_robustness_11(funded_run):
    db, run_id, config = funded_run
    attempts = []

    def wrong_reference(provider, request, wire, content):
        if request.stage == "proposal" and provider != "openai":
            attempts.append(provider)
            content["reference_ids"] = ["evidence_foreign_scope"]
        return content

    registry = {provider: ScriptedAdviser(provider, config, wrong_reference) for provider in PROVIDERS}
    drain(db, registry)
    assert attempts.count("anthropic") == attempts.count("google") == 2
    with db() as session:
        report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == run_id)).content
        assert report["stop_reason"] == "insufficient_independent_proposals"
        proposal_failures = [item for item in report["coverage"] if item["role"] == "proposal" and item["status"] == "failed"]
        assert {item["provider"] for item in proposal_failures} == {"anthropic", "google"}
        events = session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "step.failed"))
        diagnostics = [event.payload for event in events if event.payload["stage"] == "proposal"]
        assert {item["provider"] for item in diagnostics} == {"anthropic", "google"}
        assert all(item["error_code"] == "invalid_reference" for item in diagnostics)
    if all(item["notes"] == "invalid_reference" for item in proposal_failures) and all(
        not item.get("message") and not item.get("diagnostics") for item in diagnostics
    ):
        raise AuditBehaviorFailure(
            "real-llm-robustness-11", "The final report and activity showed only opaque error codes after bad evidence citations",
        )
    assert all("reference" in item["notes"].lower() and item["notes"] != "invalid_reference" for item in proposal_failures)
    assert all(item.get("message") or item.get("diagnostics") for item in diagnostics)
