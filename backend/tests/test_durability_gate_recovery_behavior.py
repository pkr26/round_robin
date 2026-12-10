"""Storage gates preserve meetings and already-authorized native HTTP receipts."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
import errno
import json
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_providers import response_for
from round_robin.api.auth import require_owner
from round_robin.app import create_app
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, BudgetOperation, Meeting, Owner, PolicyBucket, ReportVersion, Run, Step, utcnow
from round_robin.database.services import lock_policies
from round_robin.dispatcher.service import reconcile_once
from round_robin.fixtures import sample_brief
from round_robin.operations import durability
from round_robin.ops import set_policy_flag
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.http import HTTPProvider
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker.tasks import execute_step


def command(**fields):
    return {"command_id": str(uuid4()), **fields}


class NativeGateMeeting:
    def __init__(self, directory, monkeypatch, *, live):
        configuration_file = directory / "synthetic-provider-configuration.json"
        configuration_file.write_text(json.dumps(synthetic_configuration()))
        self.settings = replace(Settings(), artifact_directory=directory / "artifacts", durability_control_directory=directory / "control", provider_config_file=configuration_file, paid_access_enabled=live, execution_mode="live" if live else "simulated")
        import round_robin.orchestration.configuration as configuration
        monkeypatch.setattr(configuration, "settings", self.settings)
        self.application = create_app(f"sqlite:///{directory / 'durability-gate.sqlite'}", settings=self.settings, initialize=True)
        self.factory = self.application.state.session_factory
        self.live, self.sent, self.packets, self.outputs = live, [], [], []
        self.client = TestClient(self.application, base_url="http://127.0.0.1:8000")
        self.client.__enter__()
        self.running = self.start("owner_gate_running")
        self.queued = self.start("owner_gate_queued")
        for identity in (self.running, self.queued):
            with self.factory.begin() as session:
                advance_run(session, lock_work_run(session, identity))
        with self.factory() as session:
            self.step_id = session.scalars(select(Step.id).where(Step.run_id == self.running)).one()
            self.provider = session.get(Step, self.step_id).provider
            self.frozen = session.get(Run, self.running).configuration
        assert self.statuses() == ["running", "queued"]

    def owner(self, owner_id):
        self.application.dependency_overrides[require_owner] = lambda: owner_id

    def start(self, owner_id):
        with self.factory.begin() as session:
            session.add(Owner(id=owner_id))
            session.flush()
            if self.live:
                for policy in lock_policies(session, owner_id):
                    policy.spending_locked = False
                    policy.limit_usd = "10"
                    policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}
        self.owner(owner_id)
        response = self.client.post("/api/meetings", json=command(brief=sample_brief().model_dump(mode="json")))
        assert response.status_code == 201, response.text
        meeting = response.json()
        response = self.client.post(f"/api/meetings/{meeting['id']}/preflight", json=command(expected_draft_revision=1, mode="live" if self.live else "simulated"))
        assert response.status_code == 200, response.text
        quote = response.json()
        assert quote["blockers"] == [], quote
        response = self.client.post(f"/api/meetings/{meeting['id']}/runs", json=command(preflight_id=quote["id"], expected_draft_revision=1))
        assert response.status_code == 202, response.text
        return response.json()["id"]

    def statuses(self):
        with self.factory() as session:
            return [session.get(Run, identity).status for identity in (self.running, self.queued)]

    def install_gate(self, monkeypatch, kind):
        @contextmanager
        def marker_write_unavailable(_directory):
            raise OSError(errno.EMFILE, "synthetic independent marker descriptor failure")
            yield
        with monkeypatch.context() as injection:
            if kind == "database_only":
                injection.setattr(durability, "_marker_lock", marker_write_unavailable)
            recorded = durability.mark_failure(self.factory, "artifact_storage_failed", artifact_directory=self.settings.artifact_directory, control_directory=self.settings.durability_control_directory)
        assert recorded
        assert durability.marker_pending(self.settings.artifact_directory, control_directory=self.settings.durability_control_directory) is (kind == "marker")
        with self.factory() as session:
            policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
            assert policy.spending_locked and policy.metadata_json["dispatch_locked"] and policy.metadata_json["durability_compromised"]

    def clear_gate(self):
        result = durability.storage_check(self.factory, self.settings.artifact_directory, clear=True, control_directory=self.settings.durability_control_directory)
        assert result["durability_gate_cleared"] and not result["spending_unlocked"]
        with self.factory() as session:
            policy = session.scalar(select(PolicyBucket).where(PolicyBucket.key == "deployment"))
            assert policy.spending_locked
        return result

    def unlock(self):
        assert set_policy_flag(self.factory, name="spending_locked", value=False)["provider_requests"] == 0

    def counters(self):
        with self.factory() as session:
            step = session.get(Step, self.step_id)
            return {"step_calls": step.calls, "infrastructure_claims": step.infrastructure_claims, "attempts": len(session.scalars(select(Attempt).where(Attempt.step_id == self.step_id)).all()), "model_operations": len(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == self.running, BudgetOperation.kind == "model")).all())}

    def adapter(self, callback=None):
        fixture = self
        if not self.live:
            class RecordedSimulation(SimulatedProvider):
                def generate(self, request):
                    fixture.sent.append(request.step_id)
                    result = super().generate(request)
                    if callback:
                        callback(request)
                    return result
            return RecordedSimulation(self.provider)
        def respond(wire):
            fixture.sent.append(wire.url.path)
            output = SimulatedProvider(fixture.provider).generate(fixture.packets[-1]).output.model_dump(mode="json")
            fixture.outputs.append(output)
            if callback:
                callback(fixture.packets[-1])
            return httpx.Response(200, headers={"x-request-id": "synthetic-durability-receipt"}, json=response_for(fixture.provider, output))
        class NativeOfflineHTTP(HTTPProvider):
            def generate(self, request):
                fixture.packets.append(request)
                return super().generate(request)
        return NativeOfflineHTTP(self.provider, self.frozen, api_key="synthetic-offline", transport=httpx.MockTransport(respond))

    def deliver(self, adapter):
        return execute_step(self.step_id, session_factory=self.factory, adapter_registry={self.provider: adapter})

    def receipt(self):
        with self.factory() as session:
            attempt = session.scalars(select(Attempt).where(Attempt.step_id == self.step_id)).one()
            ledger = session.get(BudgetOperation, attempt.id)
            step = session.get(Step, self.step_id)
            return {"attempt_id": attempt.id, "attempt_status": attempt.status, "cost": attempt.settled_usd, "certainty": attempt.usage_certainty, "request_id": attempt.provider_request_id, "response": attempt.response_json, "ledger_status": ledger.status, "ledger_cost": ledger.settled_usd, "step_status": step.status, "step_result": step.result_json}

    def assert_original_runs_paused(self):
        with self.factory() as session:
            runs = [session.get(Run, identity) for identity in (self.running, self.queued)]
            assert [run.status for run in runs] == ["running", "queued"], [(run.id, run.status, run.stop_reason) for run in runs]
            assert all(run.stop_reason is None for run in runs)
            assert session.scalar(select(ReportVersion.id).where(ReportVersion.run_id.in_([self.running, self.queued]))) is None

    def close(self):
        self.client.__exit__(None, None, None)
        self.application.state.engine.dispose()


@pytest.fixture
def native_gate(tmp_path, monkeypatch, request):
    fixture = NativeGateMeeting(tmp_path, monkeypatch, live=getattr(request, "param", True))
    yield fixture
    fixture.close()


@pytest.mark.parametrize("native_gate", [False, True], indirect=True, ids=["simulated", "funded_http"])
@pytest.mark.parametrize("kind", ["marker", "database_only"])
def test_storage_gate_pauses_same_running_and_cross_owner_queued_runs(native_gate, monkeypatch, kind):
    native_gate.install_gate(monkeypatch, kind)
    reconcile_once(session_factory=native_gate.factory)
    native_gate.assert_original_runs_paused()
    with native_gate.factory() as session:
        assert session.get(Step, native_gate.step_id).status == "pending"
        assert set(session.scalars(select(Run.id).where(Run.owner_id.in_(["owner_gate_running", "owner_gate_queued"])))) == {native_gate.running, native_gate.queued}


@pytest.mark.parametrize("native_gate", [False, True], indirect=True, ids=["simulated", "funded_http"])
@pytest.mark.parametrize("kind", ["marker", "database_only"])
def test_old_execute_delivery_during_storage_gate_consumes_nothing(native_gate, monkeypatch, kind):
    original = native_gate.counters()
    native_gate.install_gate(monkeypatch, kind)
    adapter = native_gate.adapter()
    for _ in range(2):
        native_gate.deliver(adapter)
    assert native_gate.sent == []
    assert native_gate.counters() == original
    native_gate.assert_original_runs_paused()
    with native_gate.factory() as session:
        assert session.get(Step, native_gate.step_id).status == "pending"


@pytest.mark.parametrize("native_gate", [False, True], indirect=True, ids=["simulated", "funded_http"])
@pytest.mark.parametrize("kind", ["marker", "database_only"])
def test_storage_clear_then_explicit_spend_unlock_resumes_original_intake(native_gate, monkeypatch, kind):
    native_gate.install_gate(monkeypatch, kind)
    reconcile_once(session_factory=native_gate.factory)
    native_gate.clear_gate()
    reconcile_once(session_factory=native_gate.factory)
    adapter = native_gate.adapter()
    if native_gate.live:
        original = native_gate.counters()
        native_gate.deliver(adapter)
        assert native_gate.sent == []
        assert native_gate.counters() == original
        native_gate.assert_original_runs_paused()
        native_gate.unlock()
    native_gate.deliver(adapter)
    assert len(native_gate.sent) == 1
    with native_gate.factory() as session:
        run, step = session.get(Run, native_gate.running), session.get(Step, native_gate.step_id)
        assert run.status == "running" and run.stage == "proposals", (run.status, run.stage, run.stop_reason)
        assert step.status == "succeeded" and step.calls == 1 and step.result_json
        assert session.get(Run, native_gate.queued).status == "queued"
    native_gate.deliver(adapter)
    assert len(native_gate.sent) == 1


@pytest.mark.parametrize("kind", ["marker", "database_only"])
@pytest.mark.parametrize("reconcile_during_send", [False, True])
def test_valid_paid_return_during_gate_keeps_output_and_resumes_without_resend(native_gate, monkeypatch, kind, reconcile_during_send):
    authorized_expiries = []

    def during_send(_request):
        with native_gate.factory() as session:
            attempt = session.scalars(select(Attempt).where(Attempt.step_id == native_gate.step_id)).one()
            authorized_expiries.append(attempt.configuration.get("operator_configuration_expires_at"))
        native_gate.install_gate(monkeypatch, kind)
        if reconcile_during_send:
            reconcile_once(session_factory=native_gate.factory)
    adapter = native_gate.adapter(during_send)
    native_gate.deliver(adapter)
    original_expiry = datetime.fromisoformat(native_gate.frozen["expires_at"])
    assert authorized_expiries == [original_expiry.isoformat()]
    saved = native_gate.receipt()
    assert saved["attempt_status"] == "succeeded" and saved["certainty"] == "reported"
    assert saved["ledger_status"] == "settled" and Decimal(saved["cost"]) == Decimal(saved["ledger_cost"]) == Decimal("0.0002")
    assert saved["request_id"] == "synthetic-durability-receipt"
    assert saved["step_status"] == "succeeded" and saved["step_result"], saved
    assert saved["response"]["output"] == saved["step_result"]["output"] == native_gate.outputs[0]
    assert len(native_gate.sent) == 1
    native_gate.assert_original_runs_paused()
    native_gate.deliver(adapter)
    assert native_gate.receipt() == saved and len(native_gate.sent) == 1
    native_gate.clear_gate()
    reconcile_once(session_factory=native_gate.factory)
    native_gate.assert_original_runs_paused()
    with native_gate.factory() as session:
        assert session.get(Run, native_gate.running).stage == "intake"
    native_gate.unlock()
    reconcile_once(session_factory=native_gate.factory)
    with native_gate.factory() as session:
        assert session.get(Run, native_gate.running).stage == "proposals"
        assert session.get(Step, native_gate.step_id).status == "succeeded"
    native_gate.deliver(adapter)
    assert len(native_gate.sent) == 1 and native_gate.receipt() == saved


@pytest.mark.parametrize("kind", ["marker", "database_only"])
def test_known_storage_pause_survives_unreadable_operator_configuration(native_gate, monkeypatch, kind):
    native_gate.install_gate(monkeypatch, kind)
    import round_robin.orchestration.configuration as configuration
    def unreadable_configuration(_path):
        raise OSError(errno.EIO, "synthetic operator read failure during known pause")
    monkeypatch.setattr(configuration, "read_operator_configuration", unreadable_configuration)
    reconcile_once(session_factory=native_gate.factory)
    native_gate.deliver(native_gate.adapter())
    assert native_gate.sent == []
    native_gate.assert_original_runs_paused()


@pytest.mark.parametrize("damage", [None, "run_hash", "attempt_hash", "expired", "funding_revoked", "request_contract"])
def test_paid_response_during_configuration_read_outage_keeps_only_bound_original_authority(native_gate, monkeypatch, damage):
    import round_robin.orchestration.configuration as configuration
    original_read, original_settings = configuration.read_operator_configuration, configuration.settings
    returned = []

    def during_send(_request):
        native_gate.install_gate(monkeypatch, "marker")
        with native_gate.factory.begin() as session:
            run = session.get(Run, native_gate.running)
            if damage == "run_hash":
                run.configuration = {**run.configuration, "operator_configuration_hash": "f" * 64}
            elif damage == "attempt_hash":
                attempt = session.scalars(select(Attempt).where(Attempt.step_id == native_gate.step_id)).one()
                attempt.configuration = {**attempt.configuration, "operator_configuration_hash": "f" * 64}
            elif damage == "expired":
                run.configuration = {**run.configuration, "expires_at": (utcnow() - timedelta(seconds=1)).isoformat()}
            elif damage == "request_contract":
                run.configuration = {**run.configuration, "request_contract_hash": "f" * 64}
        if damage == "funding_revoked":
            monkeypatch.setattr(configuration, "settings", replace(original_settings, paid_access_enabled=False))

        def unreadable(_path):
            raise OSError(errno.EIO, "synthetic paused configuration read failure")
        monkeypatch.setattr(configuration, "read_operator_configuration", unreadable)
        returned.append(True)

    adapter = native_gate.adapter(during_send)
    native_gate.deliver(adapter)
    assert returned == [True] and len(native_gate.sent) == 1
    saved = native_gate.receipt()
    if damage is None:
        assert saved["attempt_status"] == saved["step_status"] == "succeeded"
        assert saved["response"]["output"] == saved["step_result"]["output"] == native_gate.outputs[0]
    else:
        assert saved["step_result"] is None
        assert saved["response"] is None or saved["response"].get("content_discarded") is True
    if damage == "attempt_hash":
        assert saved["ledger_status"] == "reserved" and saved["cost"] is None
        with native_gate.factory() as session:
            attempt = session.scalars(select(Attempt).where(Attempt.step_id == native_gate.step_id)).one()
            assert Decimal(session.get(BudgetOperation, attempt.id).reserved_usd) > 0
    else:
        assert saved["ledger_status"] == "settled" and saved["certainty"] == "reported"
        assert Decimal(saved["cost"]) == Decimal(saved["ledger_cost"]) == Decimal("0.0002")
    native_gate.deliver(adapter)
    assert native_gate.receipt() == saved and len(native_gate.sent) == 1
    if damage is None:
        monkeypatch.setattr(configuration, "read_operator_configuration", original_read)
        native_gate.clear_gate()
        native_gate.unlock()
        reconcile_once(session_factory=native_gate.factory)
        with native_gate.factory() as session:
            assert session.get(Run, native_gate.running).stage == "proposals"
        assert native_gate.receipt() == saved and len(native_gate.sent) == 1


@pytest.mark.parametrize("fence", ["execution_fence", "deleted_meeting", "restoration_epoch", "expired_original_lease"])
def test_storage_pause_does_not_revive_invalid_paid_result_authority(native_gate, monkeypatch, fence):
    def during_send(_request):
        if fence == "deleted_meeting":
            native_gate.owner("owner_gate_running")
            with native_gate.factory() as session:
                meeting_id = session.get(Run, native_gate.running).meeting_id
            response = native_gate.client.request("DELETE", f"/api/meetings/{meeting_id}", json=command())
            assert response.status_code == 200, response.text
        else:
            with native_gate.factory.begin() as session:
                run, step = session.get(Run, native_gate.running), session.get(Step, native_gate.step_id)
                if fence == "execution_fence":
                    run.execution_fence += 1
                elif fence == "restoration_epoch":
                    run.deployment_epoch += 1
                    deployment, _ = lock_policies(session, run.owner_id)
                    deployment.metadata_json = {**deployment.metadata_json, "restore_quarantine": True, "deployment_epoch": run.deployment_epoch}
                else:
                    step.lease_expires_at = utcnow() - timedelta(seconds=1)
        native_gate.install_gate(monkeypatch, "marker")
    adapter = native_gate.adapter(during_send)
    native_gate.deliver(adapter)
    saved = native_gate.receipt()
    assert saved["attempt_status"] == "succeeded" and saved["certainty"] == "reported"
    assert saved["ledger_status"] == "settled" and Decimal(saved["cost"]) == Decimal(saved["ledger_cost"]) == Decimal("0.0002")
    assert saved["step_result"] is None
    assert saved["response"] is None or saved["response"].get("content_discarded") is True
    native_gate.deliver(adapter)
    assert len(native_gate.sent) == 1 and native_gate.receipt() == saved


def test_healthy_native_funded_http_return_keeps_receipt_and_output_once(native_gate):
    adapter = native_gate.adapter()
    native_gate.deliver(adapter)
    saved = native_gate.receipt()
    assert saved["attempt_status"] == "succeeded" and saved["step_status"] == "succeeded"
    assert saved["response"]["output"] == native_gate.outputs[0]
    assert saved["step_result"] == saved["response"]
    assert saved["ledger_status"] == "settled" and Decimal(saved["ledger_cost"]) == Decimal("0.0002")
    native_gate.deliver(adapter)
    assert len(native_gate.sent) == 1 and native_gate.receipt() == saved
