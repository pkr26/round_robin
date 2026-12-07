"""Funded finish admission through the native API, worker and HTTP receipt path.

All prices are synthetic frozen fixtures. Only the vendor endpoint is replaced;
the operator file, request bound, authorization and reconciliation are real.
"""

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import select

from backend.tests.audit_register import AuditBehaviorFailure
from round_robin.api.preflight import run_configuration
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import (
    Attempt, BudgetOperation, Outbox, PreflightRecord, ReportVersion, Run, Step, utcnow,
)
from round_robin.database.services import lock_policies
from round_robin.fixtures import sample_brief
from round_robin.orchestration import configuration as frozen_configuration
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.budget import authorize_operation, operations_exposure
from round_robin.orchestration.controller import advance_run
from round_robin.providers.http import HTTPProvider
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker.tasks import build_request, execute_step


PROVIDERS = ("openai", "anthropic", "google")
FINISH_POLICY = "real-model-v0-finish-reserve-v1"
MODELS = {"openai": "gpt-5-mini", "anthropic": "claude-opus-4-6", "google": "gemini-4-carbon"}


def operator_configuration(*, cheap=False, reasoning=False, limits=None, context=None):
    now = utcnow()
    prices = ({"openai": ("0.01", "0.05"), "anthropic": ("0.02", "0.07"),
               "google": ("0.015", "0.06")} if cheap else
              {"openai": ("2", "10"), "anthropic": ("4", "20"), "google": ("2", "10")})
    return {
        "version": "offline-finish-pricing-v1", "funded": True, "prompt_version": "offline-prompts-v1",
        "models": MODELS if reasoning else {name: f"{name}-operator-model" for name in PROVIDERS},
        "pricing": {name: {"version": "synthetic-prices-v1", "input_usd_per_million": inputs,
                           "output_usd_per_million": outputs,
                           "billable_output_bound_tokens": 16384 if reasoning else 4096,
                           "reasoning_exposure_bounded": True, "effective_date": now.date().isoformat()}
                    for name, (inputs, outputs) in prices.items()},
        "capabilities": {name: {"structured_text": True,
                                "context_window_tokens": context or (2_000_000 if cheap else 400_000),
                                "verified_at": now.isoformat(), "evidence_version": "offline-only"}
                         for name in PROVIDERS},
        "aggregate_funding": {"deployment_daily_usd": "10", "deployment_monthly_usd": "50",
                              "owner_daily_usd": "10", "owner_monthly_usd": "50"},
        "anthropic_api_version": "2026-10-21", "expires_at": (now + timedelta(hours=1)).isoformat(),
        "limits": limits or {}, "finish_policy": {},
        "fallbacks": {stage: list(PROVIDERS) for stage in ("intake", "synthesis", "audit")},
    }


class WireAdviser:
    def __init__(self, provider, configuration, *, faults=None, negative_audit=False, unknown=False):
        self.provider, self.configuration = provider, configuration
        self.faults, self.negative_audit, self.unknown = faults or {}, negative_audit, unknown
        self.sent, self.bounds, self.wires = [], [], []
        self.http = HTTPProvider(provider, configuration, api_key="synthetic-not-a-key",
                                 transport=httpx.MockTransport(self._send))
        self.model = self.http.model

    def conservative_bound(self, request):
        bound = self.http.conservative_bound(request)
        self.bounds.append((request, bound))
        return bound

    def generate(self, request):
        self.pending = request
        return self.http.generate(request)

    def _send(self, wire):
        request = self.pending
        self.sent.append(request)
        self.wires.append(wire)
        faults = self.faults.get(request.stage, [])
        fault = faults.pop(0) if faults else None
        if fault == "transient":
            return httpx.Response(503, headers={"retry-after": "0"}, json={"error": {"message": "offline outage"}})
        content = SimulatedProvider(self.provider).generate(request).output.model_dump(mode="json")
        if request.open_objections and request.stage in {"synthesis", "audit"}:
            content["objection_responses"] = [
                {"objection_id": issue["id"],
                 "disposition": "resolved" if request.stage == "audit" else "answered",
                 "response": "Checked the supplied applicable schedule; preserve the qualification.",
                 "reference_ids": [request.evidence[0]["id"]]}
                for issue in request.open_objections
            ]
        if request.stage == "audit" and self.negative_audit:
            self.negative_audit = False
            content.update(audit_passed=False, critical_defects=["The supplier schedule lacks supporting evidence."])
        text = json.dumps(content, ensure_ascii=False)
        usage = {"input_tokens": 100, "output_tokens": 50}
        if self.provider == "openai":
            raw = {"id": "offline_openai", "status": "completed", "usage": usage,
                   "output": [{"type": "message", "content": [{"type": "output_text", "text": text}]}]}
            if fault == "token_limit":
                raw.update(status="incomplete", incomplete_details={"reason": "max_output_tokens"}, output=[],
                           usage={"input_tokens": 100, "output_tokens": request.max_output_tokens,
                                  "output_tokens_details": {"reasoning_tokens": request.max_output_tokens}})
        elif self.provider == "anthropic":
            raw = {"id": "offline_anthropic", "stop_reason": "end_turn", "usage": usage,
                   "content": [{"type": "text", "text": text}]}
        else:
            raw = {"responseId": "offline_google", "candidates": [{"finishReason": "STOP",
                   "content": {"parts": [{"text": text}]}}],
                   "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 50,
                                     "totalTokenCount": 150}}
        if self.unknown and request.stage in {"synthesis", "audit"}:
            raw.pop("usageMetadata" if self.provider == "google" else "usage", None)
        headers = {"x-request-id": f"offline_{self.provider}_{len(self.sent)}"}
        if not request.stream:
            return httpx.Response(200, headers=headers, json=raw)
        if self.provider == "openai":
            events = [{"type": f"response.{raw['status']}", "response": raw}]
        elif self.provider == "anthropic":
            events = [{"type": "message_start", "message": {"id": raw["id"],
                       "usage": {"input_tokens": 100} if "usage" in raw else {}}}]
            for index, block in enumerate(raw["content"]):
                events.extend([{"type": "content_block_start", "index": index, "content_block": block},
                               {"type": "content_block_stop", "index": index}])
            events.extend([{"type": "message_delta", "delta": {"stop_reason": raw["stop_reason"]},
                            "usage": raw.get("usage", {})}, {"type": "message_stop"}])
        else:
            events = [raw]
        data = "".join(f"data: {json.dumps(event, ensure_ascii=False)}\n\n" for event in events).encode()
        return httpx.Response(200, headers={**headers, "content-type": "text/event-stream"}, content=data)


class NativeWorkflow:
    def __init__(self, app, client, operator_path):
        self.app, self.client, self.operator_path = app, client, operator_path
        self.factory = app.state.session_factory
        created = client.post("/api/meetings", json={"command_id": str(uuid4()),
                              "brief": sample_brief().model_dump(mode="json")})
        assert created.status_code == 201, created.text
        self.meeting_id = created.json()["id"]
        self.url = f"/api/meetings/{self.meeting_id}"
        with self.factory.begin() as session:
            for bucket in lock_policies(session, "owner_local"):
                bucket.spending_locked, bucket.limit_usd = False, "10"
                bucket.metadata_json = {**bucket.metadata_json, "daily_usd": "10", "monthly_usd": "50",
                                        "deployment_epoch": app.state.settings.deployment_epoch}

    def quote(self):
        response = self.client.post(f"{self.url}/preflight", json={"command_id": str(uuid4()),
                                    "expected_draft_revision": 1, "mode": "live"})
        assert response.status_code == 200, response.text
        self.quoted = response.json()
        return self.quoted

    def start(self):
        response = self.client.post(f"{self.url}/runs", json={"command_id": str(uuid4()),
                                    "expected_draft_revision": 1, "preflight_id": self.quoted["id"]})
        if response.status_code == 202:
            self.run_id = response.json()["id"]
            with self.factory() as session:
                self.configuration = session.get(Run, self.run_id).configuration
            self.registry = {name: WireAdviser(name, self.configuration) for name in PROVIDERS}
        return response

    def advance(self):
        with self.factory.begin() as session:
            run = lock_work_run(session, self.run_id)
            if run.status in {"queued", "running", "cancel_requested"}:
                advance_run(session, run)

    def execute(self, step_id):
        with self.factory.begin() as session:
            run = session.get(Run, self.run_id)
            controls = deepcopy(run.configuration.get("step_dispatch", {}))
            if controls.get(step_id, {}).get("not_before"):
                controls[step_id]["not_before"] = (utcnow() - timedelta(seconds=1)).isoformat()
                run.configuration = {**run.configuration, "step_dispatch": controls}
        return execute_step(step_id, session_factory=self.factory, adapter_registry=self.registry)

    def until(self, stage):
        for _ in range(25):
            self.advance()
            with self.factory() as session:
                pending = list(session.scalars(select(Step).where(Step.run_id == self.run_id, Step.status == "pending")))
            target = next((step for step in pending if step.stage == stage), None)
            if target:
                return target
            assert pending, f"workflow stopped before {stage}"
            for step in pending:
                self.execute(step.id)
        raise AssertionError("workflow did not reach stage")

    def finish(self):
        for _ in range(35):
            self.advance()
            with self.factory() as session:
                run = session.get(Run, self.run_id)
                if run.status not in {"queued", "running", "cancel_requested"}:
                    return run
                pending = list(session.scalars(select(Step.id).where(Step.run_id == self.run_id, Step.status == "pending")))
            assert pending, "active workflow has no pending step"
            for identity in pending:
                self.execute(identity)
        raise AssertionError("workflow did not settle")

    def assert_zero_work(self):
        with self.factory() as session:
            for model in (Run, Step, Attempt, BudgetOperation, Outbox):
                assert session.scalar(select(model.id)) is None, model.__name__

    def assert_audited(self):
        with self.factory() as session:
            run = session.get(Run, self.run_id)
            report = session.scalar(select(ReportVersion).where(ReportVersion.run_id == self.run_id)
                                    .order_by(ReportVersion.version.desc()))
            steps = list(session.scalars(select(Step).where(Step.run_id == self.run_id)))
            assert report is not None
            assert report.content["assessment"]["audit_succeeded"], (
                run.stop_reason, [(row.stage, row.status, row.error_code) for row in steps])
            assessment = report.content["assessment"]
            assert assessment["synthesizer"] != assessment["auditor"]
            assert {row.provider for row in steps if row.stage == "proposal" and row.status == "succeeded"} == set(PROVIDERS)
            assert operations_exposure(list(session.scalars(select(BudgetOperation)))) <= Decimal("2")
            return steps


@contextmanager
def native_workflow(tmp_path, monkeypatch, *, flagged=True, cheap=False, reasoning=False, limits=None, context=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "operator.json"
    path.write_text(json.dumps(operator_configuration(cheap=cheap, reasoning=reasoning, limits=limits, context=context)))
    path.chmod(0o600)
    settings = replace(Settings(), provider_config_file=path, paid_access_enabled=True, execution_mode="live", real_model_v0=flagged,
                       artifact_directory=tmp_path / "artifacts", durability_control_directory=tmp_path / "durability-control")
    monkeypatch.setattr(frozen_configuration, "settings", settings)
    app = create_app(f"sqlite:///{tmp_path / 'finish.sqlite'}", settings=settings, initialize=True)
    try:
        assert app.state.session_factory.kw["info"]["artifact_directory"] == settings.artifact_directory
        assert app.state.session_factory.kw["info"]["durability_control_directory"] == settings.durability_control_directory
        with TestClient(app) as client:
            yield NativeWorkflow(app, client, path)
    finally:
        try:
            assert app.state.engine.pool.checkedout() == 0
        finally:
            app.state.engine.dispose()


def assert_original_reserve_failure(flow):
    """Keep the historical control honest, including its preceding paid work."""
    quote = flow.quote()
    assert quote["blockers"] == []
    response = flow.start()
    assert response.status_code == 202, response.text
    flow.finish()
    with flow.factory() as session:
        run = session.get(Run, flow.run_id)
        audit = session.scalar(select(Step).where(Step.run_id == flow.run_id, Step.stage == "audit"))
        assert run.stop_reason == "finish_money_reserve"
        assert audit.error_code == "finish_money_reserve" and audit.calls == 0
        assert sum(Decimal(value or "0") for value in session.scalars(
            select(BudgetOperation.settled_usd).where(BudgetOperation.kind == "model"))) > 0
        assert not any(request.stage == "audit" for adapter in flow.registry.values() for request in adapter.sent)


def assert_finish_admission_or_audit(flow):
    """Parent-compatible witness: fail for paid work followed by reserve denial."""
    flow.quote()
    response = flow.start()
    if response.status_code == 409:
        assert response.json()["error"]["code"] == "finish_money_reserve", response.text
        flow.assert_zero_work()
        return
    assert response.status_code == 202, response.text
    flow.finish()
    with flow.factory() as session:
        run = session.get(Run, flow.run_id)
        if run.stop_reason == "finish_money_reserve":
            spend = sum(Decimal(value or "0") for value in session.scalars(
                select(BudgetOperation.settled_usd).where(BudgetOperation.kind == "model")))
            assert spend > 0
            raise AuditBehaviorFailure("cost-latency-economics-1",
                                       "Start allowed paid work before mandatory final-role reserve denial")
    flow.assert_audited()


def test_legacy_saved_configuration_retains_fixed_half_control(tmp_path, monkeypatch):
    with native_workflow(tmp_path, monkeypatch, flagged=False) as flow:
        assert_original_reserve_failure(flow)


def test_unfundable_finish_refuses_start_before_any_work(tmp_path, monkeypatch):
    with native_workflow(tmp_path, monkeypatch) as flow:
        quote = flow.quote()
        response = flow.start()
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "finish_money_reserve"
        assert quote["blockers"]
        assert quote["limits"]["per_run_usd"] == "2"
        flow.assert_zero_work()


def test_expensive_eligible_fallback_is_priced_before_start(tmp_path, monkeypatch):
    with native_workflow(tmp_path, monkeypatch, cheap=True, reasoning=True) as flow:
        operator = json.loads(flow.operator_path.read_text())
        operator["pricing"]["google"].update(input_usd_per_million="8", output_usd_per_million="40")
        flow.operator_path.write_text(json.dumps(operator))
        quote = flow.quote()
        assert quote["blockers"]
        response = flow.start()
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "finish_money_reserve"
        flow.assert_zero_work()


@pytest.mark.parametrize("fault", [None, "transient", "token_limit"])
def test_cheap_funded_finish_and_one_retry_keep_independent_audit(tmp_path, monkeypatch, fault):
    with native_workflow(tmp_path, monkeypatch, cheap=True, reasoning=True) as flow:
        quote = flow.quote()
        assert quote["blockers"] == []
        assert flow.start().status_code == 202
        if fault:
            flow.registry["openai"].faults["synthesis"] = [fault]
        flow.finish()
        steps = flow.assert_audited()
        assert sum(row.calls for row in steps if row.stage == "synthesis") == (2 if fault else 1)
        finals = [(name, request) for name, adapter in flow.registry.items() for request in adapter.sent
                  if request.stage in {"synthesis", "audit"}]
        assert all(request.stream for _, request in finals)
        if fault:
            assert len({name for name, request in finals if request.stage == "synthesis"}) == 2


def test_correction_spends_the_existing_shared_finish_hold(tmp_path, monkeypatch):
    with native_workflow(tmp_path, monkeypatch, cheap=True, reasoning=True) as flow:
        flow.quote()
        assert flow.start().status_code == 202
        for adapter in flow.registry.values():
            adapter.negative_audit = True
        flow.finish()
        steps = flow.assert_audited()
        for stage in ("synthesis", "audit"):
            family = [step for step in steps if step.stage == stage]
            assert {step.stage_iteration for step in family} == {0, 1}
            assert sum(step.calls for step in family) == 2
        with flow.factory() as session:
            holds = list(session.scalars(select(BudgetOperation).where(BudgetOperation.kind == "finish_hold")))
            assert len(holds) == 1 and holds[0].status == "released"
            assert "correction_reserved_usd" not in holds[0].metadata_json
            assert len(list(session.scalars(select(Attempt)))) == 8


def test_retry_consumes_correction_capacity_across_logical_role(tmp_path, monkeypatch):
    with native_workflow(tmp_path, monkeypatch, cheap=True, reasoning=True) as flow:
        flow.quote()
        assert flow.start().status_code == 202
        flow.registry["openai"].faults["synthesis"] = ["transient"]
        for adapter in flow.registry.values():
            adapter.negative_audit = True
        flow.finish()
        with flow.factory() as session:
            steps = list(session.scalars(select(Step)))
            assert all(row.stage_iteration == 0 for row in steps)
            assert sum(row.calls for row in steps if row.stage == "synthesis") == 2
            assert sum(row.calls for row in steps if row.stage == "audit") == 1
            assert session.get(Run, flow.run_id).status == "completed_with_limitations"


def test_overlapping_proposal_reservations_leave_finish_money_protected(tmp_path, monkeypatch):
    with native_workflow(tmp_path, monkeypatch, cheap=True, reasoning=True) as flow:
        flow.quote()
        assert flow.start().status_code == 202
        flow.until("proposal")
        with flow.factory.begin() as session:
            run = lock_work_run(session, flow.run_id)
            proposals = list(session.scalars(select(Step).where(Step.stage == "proposal")))
            hold = session.get(BudgetOperation, f"finish_{flow.run_id}")
            protected = Decimal(hold.reserved_usd)
            assert len(proposals) == 3
            for step in proposals:
                request = build_request(session, run, step)
                bound = flow.registry[step.provider].conservative_bound(request)
                authorize_operation(session, run, f"overlap_{step.provider}", "model", bound, step=step)
                assert Decimal(hold.reserved_usd) == protected
                assert operations_exposure(list(session.scalars(select(BudgetOperation)))) <= Decimal("2")
            assert len(list(session.scalars(select(BudgetOperation).where(BudgetOperation.status == "reserved")))) == 3


@pytest.mark.parametrize("change", ["quote", "price", "budget"])
def test_start_rechecks_exact_approved_quote_and_current_funding(tmp_path, monkeypatch, change):
    with native_workflow(tmp_path, monkeypatch, cheap=True, reasoning=True) as flow:
        flow.quote()
        if change == "quote":
            with flow.factory.begin() as session:
                row = session.get(PreflightRecord, flow.quoted["id"])
                changed = deepcopy(row.payload)
                changed["configuration"]["finish_policy"]["reserved_usd"] = "0.01"
                row.payload = changed
        elif change == "price":
            operator = json.loads(flow.operator_path.read_text())
            operator["pricing"]["anthropic"]["input_usd_per_million"] = "0.03"
            flow.operator_path.write_text(json.dumps(operator))
        else:
            with flow.factory.begin() as session:
                for bucket in lock_policies(session, "owner_local"):
                    bucket.limit_usd = "0.000001"
                    bucket.metadata_json = {**bucket.metadata_json, "daily_usd": "0.000001"}
        response = flow.start()
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] in {"preflight_stale", "finish_money_reserve"}
        flow.assert_zero_work()


@pytest.mark.parametrize("mutation", ["unknown", "null", "missing", "hash"])
def test_corrupt_saved_finish_policy_never_authorizes_a_send(tmp_path, monkeypatch, mutation):
    with native_workflow(tmp_path, monkeypatch, cheap=True, reasoning=True) as flow:
        flow.quote()
        assert flow.start().status_code == 202
        with flow.factory.begin() as session:
            run = session.get(Run, flow.run_id)
            cfg = deepcopy(run.configuration)
            assert cfg["finish_reserve_policy"] == FINISH_POLICY
            if mutation == "missing":
                cfg.pop("finish_reserve_policy")
            elif mutation == "hash":
                cfg.pop("request_contract_hash")
            else:
                cfg["finish_reserve_policy"] = None if mutation == "null" else "future-policy"
            run.configuration = cfg
        flow.finish()
        with flow.factory() as session:
            assert session.scalar(select(Attempt.id)) is None
            assert session.scalar(select(BudgetOperation.id).where(BudgetOperation.kind == "model")) is None
        assert not any(adapter.sent for adapter in flow.registry.values())


def test_unknown_final_receipts_keep_their_reservation_after_unused_hold_release(tmp_path, monkeypatch):
    with native_workflow(tmp_path, monkeypatch, cheap=True, reasoning=True) as flow:
        flow.quote()
        assert flow.start().status_code == 202
        for adapter in flow.registry.values():
            adapter.unknown = True
        flow.finish()
        flow.assert_audited()
        with flow.factory() as session:
            operations = list(session.scalars(select(BudgetOperation)))
            unknown = [row for row in operations if row.status == "unknown"]
            assert len(unknown) == 2
            assert all(Decimal(row.reserved_usd) > 0 for row in unknown)
            assert session.get(BudgetOperation, f"finish_{flow.run_id}").status == "released"
            assert operations_exposure(operations) >= sum(Decimal(row.reserved_usd) for row in unknown)


def test_cancellation_releases_unused_finish_pool_and_stops_pending_sends(tmp_path, monkeypatch):
    with native_workflow(tmp_path, monkeypatch, cheap=True, reasoning=True) as flow:
        flow.quote()
        assert flow.start().status_code == 202
        flow.until("proposal")
        before = sum(len(adapter.sent) for adapter in flow.registry.values())
        with flow.factory() as session:
            version = session.get(Run, flow.run_id).version
            assert session.get(BudgetOperation, f"finish_{flow.run_id}").status == "held"
        cancelled = flow.client.post(f"/api/runs/{flow.run_id}/cancel", json={
            "command_id": str(uuid4()), "expected_run_version": version,
        })
        assert cancelled.status_code == 200, cancelled.text
        run = flow.finish()
        assert run.status == "cancelled"
        assert sum(len(adapter.sent) for adapter in flow.registry.values()) == before == 1
        with flow.factory() as session:
            assert session.get(BudgetOperation, f"finish_{flow.run_id}").status == "released"
            assert len(list(session.scalars(select(Attempt)))) == 1


def test_flagged_configuration_template_does_not_reprice_saved_runs(tmp_path, monkeypatch):
    with native_workflow(tmp_path, monkeypatch, cheap=True, reasoning=True) as flow:
        template = run_configuration(flow.app.state.settings, "live")
        assert "finish_reserve_policy" not in template and "finish_cost_plan" not in template
        quote = flow.quote()
        assert quote["configuration"]["finish_reserve_policy"] == FINISH_POLICY
        assert quote["limits"] == template["limits"]


@pytest.mark.parametrize("rate", ["0.000000000001", "0.123456789012"])
def test_precise_frozen_rates_quote_and_cover_every_paid_wire_bound(tmp_path, monkeypatch, rate):
    with native_workflow(tmp_path, monkeypatch, cheap=True, reasoning=True) as flow:
        operator = json.loads(flow.operator_path.read_text())
        for pricing in operator["pricing"].values():
            pricing.update(input_usd_per_million=rate, output_usd_per_million=rate)
        flow.operator_path.write_text(json.dumps(operator))
        brief = sample_brief().model_dump(mode="json")
        brief["title"] = '供应商 "quoted" comparison \\ café'
        brief["background"] = ('供应商 says "delivery"; file \\supplier\\terms; café 🧭. ' * 100)
        created = flow.client.post("/api/meetings", json={"command_id": str(uuid4()), "brief": brief})
        assert created.status_code == 201, created.text
        flow.meeting_id = created.json()["id"]
        flow.url = f"/api/meetings/{flow.meeting_id}"

        quote = flow.quote()
        assert quote["blockers"] == []
        configuration = quote["configuration"]
        plan = configuration["finish_cost_plan"]
        assert configuration["pricing"] == operator["pricing"]
        assert quote["cost_estimate"] == {
            "currency": "USD", "maximum_usd": plan["maximum_usd"],
            "protected_finish_usd": plan["protected_finish_usd"], "expected_usd": None,
            "feasible": True, "basis": "conservative_bounds",
        }
        assert quote["finish_policy"]["reserved_usd"] == plan["protected_finish_usd"]
        money = [plan["maximum_usd"], plan["protected_finish_usd"],
                 *plan["per_role_call_bound_usd"].values()]
        for stage, providers in plan["provider_stage_bounds"].items():
            for provider, allowance in providers.items():
                bound = Decimal(allowance["call_bound_usd"])
                price = configuration["pricing"][provider]
                exact = (Decimal(allowance["input_bound"]) * Decimal(price["input_usd_per_million"])
                         + Decimal(allowance["billable_output_bound_tokens"])
                         * Decimal(price["output_usd_per_million"])) / Decimal(1_000_000)
                assert exact <= bound < exact + Decimal("0.000001"), (stage, provider, exact, bound)
                money.append(allowance["call_bound_usd"])
        assert all(isinstance(value, str) and "e" not in value.lower()
                   and len(value.partition(".")[2]) <= 6 for value in money)
        assert Decimal(plan["protected_finish_usd"]) == 2 * sum(
            (Decimal(value) for value in plan["per_role_call_bound_usd"].values()), Decimal("0"))
        assert Decimal(plan["maximum_usd"]) <= Decimal(quote["limits"]["per_run_usd"]) == Decimal("2")

        started = flow.start()
        assert started.status_code == 202, started.text
        assert flow.configuration["finish_cost_plan"] == plan
        assert flow.configuration["pricing"] == configuration["pricing"]
        flow.finish()
        flow.assert_audited()
        sent = {(provider, request.step_id): request for provider, adapter in flow.registry.items()
                for request in adapter.sent}
        assert len(sent) == 6
        for provider, adapter in flow.registry.items():
            for request, bound in adapter.bounds:
                assert bound <= Decimal(plan["provider_stage_bounds"][request.stage][provider]["call_bound_usd"])
            assert len(adapter.wires) == len(adapter.sent)
            assert all('供应商' in wire.content.decode() for wire in adapter.wires)
        with flow.factory() as session:
            attempts = list(session.scalars(select(Attempt).where(Attempt.run_id == flow.run_id)))
            assert len(attempts) == len(sent)
            for attempt in attempts:
                request = sent[(attempt.provider, attempt.step_id)]
                allowance = Decimal(plan["provider_stage_bounds"][request.stage][attempt.provider]["call_bound_usd"])
                assert Decimal(attempt.reserved_usd) <= allowance


def test_paid_research_cannot_start_with_a_model_only_finish_quote(tmp_path, monkeypatch):
    with native_workflow(tmp_path, monkeypatch, cheap=True, reasoning=True) as flow:
        operator = json.loads(flow.operator_path.read_text())
        operator["research"] = {
            "enabled": True, "pricing_version": "offline-search-v1", "per_request_usd": "1",
            "approved_public_region": "test",
        }
        flow.operator_path.write_text(json.dumps(operator))
        brief = sample_brief().model_dump(mode="json")
        brief["public_research_terms"] = [{"id": "term_supplier", "text": "supplier installation terms"}]
        created = flow.client.post("/api/meetings", json={"command_id": str(uuid4()), "brief": brief})
        assert created.status_code == 201, created.text
        flow.meeting_id = created.json()["id"]
        flow.url = f"/api/meetings/{flow.meeting_id}"
        quote = flow.quote()
        response = flow.start()
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "finish_money_reserve"
        assert quote["blockers"]
        flow.assert_zero_work()
