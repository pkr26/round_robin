"""Frozen, funded final-role recovery through actual worker authorization.

The counting adapters are deterministic and perform no network I/O. Each send
still requires the real frozen operator file, admission, budget and receipt path.
"""

from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import (
    Attempt, Base, BudgetOperation, Meeting, Owner, PreflightRecord, ReportVersion,
    Run, Step, utcnow,
)
from round_robin.database.services import enqueue, lock_policies
from round_robin.fixtures import sample_brief
from round_robin.orchestration import circuits, configuration as frozen_configuration, policies
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import BudgetDenied
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import PROVIDERS, ProviderFailure
from round_robin.providers.inference import inference_settings
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker.tasks import execute_step


FINAL_ROLE_POLICY = "real-model-v0-final-role-failover-v1"
PAID_COST = Decimal("0.0007")


class CountingAdviser(SimulatedProvider):
    def __init__(self, provider, configuration):
        super().__init__(provider)
        self.model = configuration["models"][provider]
        self.sent = []
        self.faults = {}
        self.inspect_send = None

    def conservative_bound(self, request):
        request.packet()
        return Decimal("0.01")

    def generate(self, request):
        self.sent.append(request)
        if self.inspect_send:
            self.inspect_send(request)
        fault = self.faults.get(request.stage)
        if isinstance(fault, list):
            fault = fault.pop(0) if fault else None
        if fault:
            truncated = fault == "token_limit"
            raise ProviderFailure(
                "truncated" if truncated else fault,
                retryable=fault not in {"refusal", "context_overflow", "continuation_unsupported"},
                retry_after=0, cost_usd=PAID_COST, token_limit=truncated,
                usage={"input_tokens": 100, "output_tokens": request.max_output_tokens,
                       "reasoning_tokens": request.max_output_tokens} if truncated else {},
            )
        return replace(super().generate(request), cost_usd=PAID_COST, simulated=False,
                       actual_model=self.model, usage={"input_tokens": 100, "output_tokens": 20})


class Workflow:
    def __init__(self, factory, settings, configuration):
        self.factory, self.settings, self.configuration = factory, settings, configuration
        self.registry = {name: CountingAdviser(name, configuration) for name in PROVIDERS}
        body = sample_brief().model_dump(mode="json")
        body["deadline"] = None
        body["hard_requirements"] = [row for row in body["hard_requirements"] if row["metric"] == "total_cost"]
        for option, identity, cost in zip(body["options"], ("option_z", "option_blue", "option_keep"),
                                          ("100", "101", "200"), strict=True):
            option["id"] = identity
            option["cost_components"] = [
                {"id": kind, "label": kind, "kind": kind, "amount": cost if kind == "upfront" else "0",
                 "currency": "USD", "frequency": "once", "source_ref": f"quote_{identity}_{kind}"}
                for kind in ("upfront", "installation", "recurring", "maintenance", "tax_delivery")
            ]
        with factory.begin() as session:
            session.add(Owner(id="owner_final_roles"))
            session.flush()
            session.add(Meeting(id="meeting_final_roles", owner_id="owner_final_roles", title=body["title"]))
            session.flush()
            session.add(PreflightRecord(
                id="preflight_final_roles", meeting_id="meeting_final_roles", owner_id="owner_final_roles",
                draft_revision=body["revision"], draft_hash="a" * 64, configuration_hash="b" * 64,
                payload={}, expires_at=utcnow() + timedelta(minutes=10),
            ))
            session.flush()
            run = Run(id="run_final_roles", meeting_id="meeting_final_roles", owner_id="owner_final_roles",
                      preflight_id="preflight_final_roles", input_snapshot=body, configuration=configuration,
                      deployment_epoch=settings.deployment_epoch,
                      initial_admission_expires_at=utcnow() + timedelta(minutes=30))
            session.add(run)
            session.flush()
            for bucket in lock_policies(session, run.owner_id):
                bucket.spending_locked, bucket.limit_usd = False, "10"
                bucket.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}
            enqueue(session, run)

    def advance(self):
        with self.factory.begin() as session:
            run = lock_work_run(session, "run_final_roles")
            if run.status in {"queued", "running"}:
                advance_run(session, run)

    def until(self, stage):
        for _ in range(20):
            self.advance()
            with self.factory() as session:
                pending = list(session.scalars(select(Step).where(Step.status == "pending")))
            target = next((step for step in pending if step.stage == stage), None)
            if target:
                return target.id
            assert pending, f"workflow stopped before {stage}"
            for step in pending:
                self.execute(step.id)
        raise AssertionError("workflow did not reach requested stage")

    def execute(self, step_id):
        return execute_step(step_id, session_factory=self.factory, adapter_registry=self.registry)

    def finish(self):
        for _ in range(20):
            self.advance()
            with self.factory() as session:
                run = session.get(Run, "run_final_roles")
                if run.status not in {"queued", "running"}:
                    return run
                pending = list(session.scalars(select(Step.id).where(Step.status == "pending")))
            assert pending, "running workflow has no pending step"
            for step_id in pending:
                self.execute(step_id)
        raise AssertionError("workflow did not settle")

    def step(self, stage):
        with self.factory() as session:
            return session.scalar(select(Step).where(Step.stage == stage))

    def report(self):
        with self.factory() as session:
            return session.scalar(select(ReportVersion.content))

    def sends(self, stage):
        return [(name, request) for name, adapter in self.registry.items()
                for request in adapter.sent if request.stage == stage]

    def receipts(self, stage):
        with self.factory() as session:
            rows = list(session.scalars(select(Attempt).join(Step).where(Step.stage == stage)
                                        .order_by(Attempt.authorized_at, Attempt.id)))
            assert all(session.get(BudgetOperation, row.id).status == "settled" for row in rows)
            assert all(Decimal(row.settled_usd) == PAID_COST for row in rows)
            assert len(rows) == len(self.sends(stage)) == self.step(stage).calls
            return rows

    def circuit(self, provider, state="open"):
        """Produce a real scoped outage, then choose its persisted cooldown state."""
        with self.factory.begin() as session:
            run = session.get(Run, "run_final_roles")
            bucket, _ = lock_policies(session, run.owner_id)
            before = set(bucket.metadata_json.get("circuits", {}))
            for _ in range(3):
                circuits.record_outcome(session, run, provider, ProviderFailure("transient", retryable=True))
            saved = deepcopy(bucket.metadata_json["circuits"])
            (scope,) = set(saved) - before
            if state != "open":
                saved[scope]["open_until"] = (utcnow() - timedelta(seconds=1)).isoformat()
                saved[scope]["probe_in_flight"] = state == "occupied"
                if state == "occupied":
                    saved[scope]["probe_expires_at"] = (utcnow() + timedelta(minutes=5)).isoformat()
                bucket.metadata_json = {**bucket.metadata_json, "circuits": saved}
            return scope, saved[scope]


@pytest.fixture
def workflow(tmp_path, monkeypatch):
    monkeypatch.delenv("ROUND_ROBIN_REAL_MODEL_V0", raising=False)
    engine = create_engine(f"sqlite:///{tmp_path / 'final-roles.sqlite'}")
    Base.metadata.create_all(engine)
    artifacts, control = tmp_path / "artifacts", tmp_path / "durability-control"
    factory = sessionmaker(engine, expire_on_commit=False, info={
        "artifact_directory": artifacts, "durability_control_directory": control,
    })

    def build(*, flagged=True, reasoning=False, mixed=False, max_calls=2, max_requests=24, order=None):
        now = utcnow()
        models = {name: f"fixture-{name}-model" for name in PROVIDERS}
        if reasoning:
            models = {"openai": "gpt-5-mini", "anthropic": "claude-opus-4-6", "google": "gemini-4-carbon"}
            if mixed:
                models["anthropic"] = "fixture-legacy-anthropic"
        operator = {
            "version": "final-role-test-v1", "funded": True, "prompt_version": "fixture-prompts-v1",
            "models": models,
            "pricing": {name: {"version": "fixture-pricing-v1", "input_usd_per_million": "0.1",
                               "output_usd_per_million": "0.1", "billable_output_bound_tokens":
                               {"openai": 16384, "anthropic": 4096, "google": 8192}[name],
                               "reasoning_exposure_bounded": True, "effective_date": now.date().isoformat()}
                        for name in PROVIDERS},
            "capabilities": {name: {"structured_text": True, "context_window_tokens": 400000,
                                    "verified_at": now.isoformat(), "evidence_version": "fixture-evidence-v1"}
                             for name in PROVIDERS},
            "limits": {"max_calls_per_step": max_calls, "max_requests": max_requests,
                       "per_run_usd": "2", "owner_daily_usd": "10", "owner_monthly_usd": "50"},
            "finish_policy": {"reserved_usd": "0.40"},
            "aggregate_funding": {"deployment_daily_usd": "10", "deployment_monthly_usd": "50",
                                  "owner_daily_usd": "8", "owner_monthly_usd": "40"},
            "anthropic_api_version": "2023-06-01", "expires_at": (now + timedelta(hours=1)).isoformat(),
            "fallbacks": {stage: list(order or PROVIDERS) for stage in ("intake", "synthesis", "audit")},
            "research": {"enabled": False},
        }
        path = tmp_path / "operator.json"
        path.write_text(json.dumps(operator))
        path.chmod(0o600)
        settings = replace(Settings(), provider_config_file=path, paid_access_enabled=True, execution_mode="live",
                           real_model_v0=flagged, artifact_directory=artifacts,
                           durability_control_directory=control)
        monkeypatch.setattr(frozen_configuration, "settings", settings)
        configured = run_configuration(settings, "live")
        assert configured["funded"] and configured["operator_configuration_hash"]
        return Workflow(factory, settings, configured)

    try:
        yield build
    finally:
        try:
            checkedout = getattr(engine.pool, "checkedout", None)
            if checkedout:
                assert checkedout() == 0
        finally:
            engine.dispose()


@pytest.mark.parametrize("stage", ["synthesis", "audit"])
@pytest.mark.parametrize("fault", ["rate_limit", "transient", "timeout", "connection_failure", "transport_failure"])
def test_retryable_final_role_outage_uses_remaining_call_on_another_vendor(workflow, stage, fault):
    flow = workflow()
    step_id = flow.until(stage)
    source = flow.step(stage).provider
    flow.registry[source].faults[stage] = fault
    flow.execute(step_id)
    target = flow.step(stage).provider
    assert target != source, "retryable final-role failure repeated the unavailable vendor"
    flow.finish()
    receipts = flow.receipts(stage)
    assert [row.provider for row in receipts] == [source, target]
    assert flow.step(stage).status == "succeeded" and len(receipts) == 2
    assert len(flow.sends("proposal")) == 3
    assert {name for name, _ in flow.sends("proposal")} == set(PROVIDERS)
    report = flow.report()
    assert report["recommendation"]["option_id"] == "option_z"
    assert report["assessment"]["audit_succeeded"] and report["readiness_dimensions"]["distinct_review"]
    assert report["assessment"]["auditor"] != report["assessment"]["synthesizer"]
    audit_packet = flow.registry[flow.step("audit").provider].sent[-1]
    assert any(peer["id"] == flow.step("synthesis").id for peer in audit_packet.peer_outputs)


@pytest.mark.parametrize("state,expected", [("open", "google"), ("occupied", "google"), ("expired", "anthropic")])
def test_candidate_scan_skips_blocked_circuits_without_claiming_a_probe(workflow, state, expected):
    flow = workflow()
    step_id = flow.until("synthesis")
    scope, saved = flow.circuit("anthropic", state)
    flow.registry["openai"].faults["synthesis"] = "rate_limit"
    flow.execute(step_id)
    assert flow.step("synthesis").provider == expected
    with flow.factory() as session:
        bucket, _ = lock_policies(session, "owner_final_roles")
        assert bucket.metadata_json["circuits"][scope] == saved
        assert len(list(session.scalars(select(Attempt).where(Attempt.step_id == step_id)))) == 1
    authorized_probe = []
    if state == "expired":
        def inspect_send(request):
            with flow.factory() as session:
                bucket, _ = lock_policies(session, "owner_final_roles")
                attempt = session.scalar(select(Attempt).where(
                    Attempt.step_id == step_id, Attempt.provider == expected))
                operation = session.get(BudgetOperation, attempt.id)
                authorized_probe.append((bucket.metadata_json["circuits"][scope]["probe_in_flight"],
                                         attempt.status, operation.status, flow.step("synthesis").calls))
        flow.registry[expected].inspect_send = inspect_send
    flow.execute(step_id)
    assert [row.provider for row in flow.receipts("synthesis")] == ["openai", expected]
    assert flow.step("synthesis").infrastructure_claims == 2
    if state != "expired":
        assert not [request for name, request in flow.sends("synthesis") if name == "anthropic"]
    else:
        assert authorized_probe == [(True, "authorized", "reserved", 2)]


def test_declared_order_skips_a_healthy_target_whose_frozen_timeout_does_not_fit(workflow):
    flow = workflow(reasoning=True, mixed=True, order=("openai", "google", "anthropic"))
    step_id = flow.until("synthesis")
    with flow.factory.begin() as session:
        run = session.get(Run, "run_final_roles")
        run.active_seconds, run.active_started_at = 300, utcnow()
    flow.registry["openai"].faults["synthesis"] = "rate_limit"
    flow.execute(step_id)
    assert flow.step("synthesis").provider == "anthropic"
    flow.execute(step_id)
    assert [row.provider for row in flow.receipts("synthesis")] == ["openai", "anthropic"]
    assert flow.step("synthesis").status == "succeeded"


def test_circuit_race_retains_failed_provider_history_across_fresh_worker_sessions(workflow):
    flow = workflow()
    step_id = flow.until("synthesis")
    flow.registry["openai"].faults["synthesis"] = "rate_limit"
    flow.execute(step_id)
    assert flow.step("synthesis").provider == "anthropic"
    flow.circuit("anthropic")  # The selected target becomes unavailable before authorization.
    assert flow.execute(step_id) == {"status": "provider_blocked", "code": "circuit_open"}
    assert flow.step("synthesis").provider == "google"
    assert [row.provider for row in flow.receipts("synthesis")] == ["openai"]
    flow.execute(step_id)
    assert [row.provider for row in flow.receipts("synthesis")] == ["openai", "google"]
    assert flow.step("synthesis").infrastructure_claims == 3
    assert flow.step("synthesis").status == "succeeded"
    assert not [request for name, request in flow.sends("synthesis") if name == "anthropic"]
    flow.finish()
    assert flow.report()["recommendation"]["option_id"] == "option_z"


@pytest.mark.parametrize("stage", ["synthesis", "audit"])
def test_no_eligible_vendor_is_terminal_and_does_not_offer_another_paid_retry(workflow, stage):
    flow = workflow()
    step_id = flow.until(stage)
    source = flow.step(stage).provider
    for name in PROVIDERS:
        if name != source:
            flow.circuit(name)
    flow.registry[source].faults[stage] = "timeout"
    flow.execute(step_id)
    run = flow.finish()
    assert flow.step(stage).status == "failed" and len(flow.receipts(stage)) == 1
    with flow.factory() as session:
        assert not policies.retryable_steps(session, session.get(Run, run.id))
    report = flow.report()
    assert not report["assessment"]["audit_succeeded"]
    assert (report["recommendation"] is None) is (stage == "synthesis")


@pytest.mark.parametrize("stop", ["refusal", "context_overflow", "continuation_unsupported"])
@pytest.mark.parametrize("stage", ["synthesis", "audit"])
def test_terminal_stops_never_route_to_another_vendor(workflow, stage, stop):
    flow = workflow()
    step_id = flow.until(stage)
    flow.registry[flow.step(stage).provider].faults[stage] = stop
    flow.execute(step_id)
    flow.finish()
    assert flow.step(stage).status == "failed" and flow.step(stage).error_code == stop
    assert len(flow.receipts(stage)) == 1


@pytest.mark.parametrize("stage", ["synthesis", "audit"])
@pytest.mark.parametrize("target_fails", [False, True], ids=["replacement-succeeds", "replacement-truncates"])
def test_cross_vendor_truncation_uses_target_initial_frozen_inference(workflow, stage, target_fails):
    flow = workflow(reasoning=True, mixed=stage == "synthesis")
    step_id = flow.until(stage)
    source = flow.step(stage).provider
    flow.registry[source].faults[stage] = "token_limit"
    flow.execute(step_id)
    target = flow.step(stage).provider
    assert target != source
    if target_fails:
        flow.registry[target].faults[stage] = "token_limit"
    flow.execute(step_id)
    flow.finish()
    receipts = flow.receipts(stage)
    assert [row.provider for row in receipts] == [source, target]
    initial = inference_settings(flow.configuration, target, stage)
    sent = next(request for name, request in flow.sends(stage) if name == target)
    assert (sent.max_output_tokens, sent.reasoning_effort, sent.stream) == (
        initial.max_output_tokens, initial.reasoning_effort, initial.stream)
    assert 0 < sent.timeout_seconds <= initial.timeout_seconds and not sent.truncation_retry
    assert receipts[-1].configuration["truncation_retry"] is False
    assert flow.step(stage).status == ("failed" if target_fails else "succeeded")


def test_absent_flag_preserves_same_vendor_retry_and_the_reasoning_ladder(workflow, monkeypatch):
    flow = workflow(flagged=False, reasoning=True)
    step_id = flow.until("synthesis")
    monkeypatch.setenv("ROUND_ROBIN_REAL_MODEL_V0", "1")  # Restart cannot reinterpret the saved run.
    flow.registry["openai"].faults["synthesis"] = ["token_limit", None]
    flow.execute(step_id)
    flow.execute(step_id)
    flow.finish()
    assert [row.provider for row in flow.receipts("synthesis")] == ["openai", "openai"]
    sent = [request for _, request in flow.sends("synthesis")]
    assert [request.reasoning_effort for request in sent] == ["medium", "low"]
    assert [request.truncation_retry for request in sent] == [False, True]


def test_absent_flag_retains_original_outage_after_environment_toggle(workflow, monkeypatch):
    flow = workflow(flagged=False)
    step_id = flow.until("synthesis")
    monkeypatch.setenv("ROUND_ROBIN_REAL_MODEL_V0", "1")
    flow.registry["openai"].faults["synthesis"] = "rate_limit"
    flow.execute(step_id)
    flow.finish()
    assert [row.provider for row in flow.receipts("synthesis")] == ["openai", "openai"]
    assert flow.report()["recommendation"] is None


def test_flagged_retryable_intake_outage_remains_out_of_scope(workflow):
    flow = workflow()
    step_id = flow.until("intake")
    flow.registry["openai"].faults["intake"] = "rate_limit"
    flow.execute(step_id)
    run = flow.finish()
    assert run.stop_reason == "intake_unavailable"
    assert [row.provider for row in flow.receipts("intake")] == ["openai", "openai"]
    assert not flow.sends("proposal") and flow.report()["recommendation"] is None


@pytest.mark.parametrize("barrier", ["configured-call-cap", "global-request-cap", "funding", "active-time"])
def test_failover_cannot_increase_original_call_time_or_funding_authority(workflow, barrier):
    flow = workflow(max_calls=1 if barrier == "configured-call-cap" else 2,
                    max_requests=6 if barrier == "global-request-cap" else 24)
    step_id = flow.until("synthesis")
    flow.registry["openai"].faults["synthesis"] = "rate_limit"
    flow.execute(step_id)
    if barrier in {"funding", "active-time"}:
        assert flow.step("synthesis").status == "pending"
        with flow.factory.begin() as session:
            run = session.get(Run, "run_final_roles")
            if barrier == "funding":
                for bucket in lock_policies(session, run.owner_id):
                    bucket.spending_locked = True
            else:
                run.active_seconds = run.configuration["limits"]["active_seconds"] - 10
                run.active_started_at = None
    flow.finish()
    assert [row.provider for row in flow.receipts("synthesis")] == ["openai"]
    assert flow.step("synthesis").status == ("skipped" if barrier == "active-time" else "failed")


@pytest.mark.parametrize("calls,claims", [(2, 1), (1, 3)])
def test_previous_logical_iteration_does_not_reset_final_role_limits(workflow, calls, claims):
    flow = workflow()
    step_id = flow.until("synthesis")
    with flow.factory() as session:
        run, step = session.get(Run, "run_final_roles"), session.get(Step, step_id)
        result = policies.plan_recovery(run, step, ProviderFailure("timeout", retryable=True),
                                        logical_calls=calls, logical_claims=claims)
    assert not result.retry
    assert not flow.sends("synthesis")


@pytest.mark.parametrize("reasoning,legacy_hash", [
    (False, "4b1932aefae4ba8a50ac2bc5ad8f71c0281f5b5e44e0b8b377e797fe17d42991"),
    (True, "c6769ae356fc527c56a29b50eee73e1cb531816fe1d7536e8a00fb8954fa1598"),
])
def test_saved_advisory_only_configuration_keeps_its_accepted_contract(workflow, monkeypatch, reasoning, legacy_hash):
    flow = workflow(reasoning=reasoning)
    current = flow.configuration
    assert current["final_role_policy"] == FINAL_ROLE_POLICY
    legacy = {key: value for key, value in current.items() if key != "final_role_policy"}
    legacy["request_contract_hash"] = legacy_hash
    monkeypatch.setenv("ROUND_ROBIN_REAL_MODEL_V0", "1")
    run = SimpleNamespace(configuration=legacy, deployment_epoch=flow.settings.deployment_epoch)
    assert frozen_configuration.verify_frozen_configuration(run, operator_settings=flow.settings)
    with flow.factory.begin() as session:
        session.get(Run, "run_final_roles").configuration = legacy
    step_id = flow.until("synthesis")
    flow.registry["openai"].faults["synthesis"] = "rate_limit"
    flow.execute(step_id)
    assert flow.step("synthesis").provider == "openai"
    flow.finish()
    assert [row.provider for row in flow.receipts("synthesis")] == ["openai", "openai"]


@pytest.mark.parametrize("mode", ["live", "simulated"])
@pytest.mark.parametrize("damage", ["missing", "null", "unknown", "missing-advisory", "missing-context"])
def test_new_frozen_contract_refuses_missing_or_invalid_final_role_markers(workflow, mode, damage):
    flow = workflow()
    configured = deepcopy(flow.configuration if mode == "live" else run_configuration(
        replace(flow.settings, real_model_v0=True), "simulated"))
    assert configured["final_role_policy"] == FINAL_ROLE_POLICY
    if damage == "missing":
        configured.pop("final_role_policy")
    elif damage == "null":
        configured["final_role_policy"] = None
    elif damage == "unknown":
        configured["final_role_policy"] = "unknown-policy"
    else:
        configured.pop("advisory_policy" if damage == "missing-advisory" else "real_model_policy")
    run = SimpleNamespace(configuration=configured, deployment_epoch=flow.settings.deployment_epoch)
    with pytest.raises(BudgetDenied, match="frozen_request_contract_changed"):
        frozen_configuration.verify_frozen_configuration(run, operator_settings=flow.settings)
