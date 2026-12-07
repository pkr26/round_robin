"""Paid proposal receipts survive dispatcher and worker finishing decisions."""

from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import Decimal
import json
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_providers import response_for
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, Base, BudgetOperation, Event, Meeting, Owner, PreflightRecord, ReportVersion, Run, Step, utcnow
from round_robin.database.services import enqueue, lock_policies
from round_robin.dispatcher.service import reconcile_once
from round_robin.fixtures import sample_brief
from round_robin.orchestration import configuration
from round_robin.orchestration.admission import capacity_delay_seconds, lock_work_run, provider_capacity_available
from round_robin.orchestration.controller import advance_run, finalize_run
from round_robin.orchestration.protocol import optional_cutoff_reached
from round_robin.providers.base import ProviderFailure
from round_robin.providers.http import HTTPProvider
from round_robin.providers.simulated import SimulatedProvider
from round_robin.worker.tasks import execute_step


@dataclass
class PaidRuntime:
    factory: object
    configuration: dict

    def start(self):
        """Create native frozen inputs, admit, and save a paid intake receipt."""
        suffix = uuid4().hex
        run_id, meeting_id, preflight_id = (f"{kind}_{suffix}" for kind in ("run", "meeting", "preflight"))
        brief = sample_brief().model_copy(update={"title": "Fictional offline proposal timing comparison"})
        with self.factory.begin() as session:
            if session.get(Owner, "owner_cutoff") is None:
                session.add(Owner(id="owner_cutoff"))
                session.flush()
            session.add(Meeting(id=meeting_id, owner_id="owner_cutoff", title=brief.title))
            session.flush()
            session.add(PreflightRecord(id=preflight_id, meeting_id=meeting_id, owner_id="owner_cutoff",
                draft_revision=brief.revision, draft_hash="a" * 64, configuration_hash="b" * 64,
                payload={}, expires_at=utcnow() + timedelta(minutes=10)))
            session.flush()
            run = Run(id=run_id, meeting_id=meeting_id, owner_id="owner_cutoff", preflight_id=preflight_id,
                input_snapshot=brief.model_dump(mode="json"), configuration=deepcopy(self.configuration),
                initial_admission_expires_at=utcnow() + timedelta(minutes=30))
            session.add(run)
            session.flush()
            for policy in lock_policies(session, run.owner_id):
                policy.spending_locked, policy.limit_usd = False, "10"
                policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}
            enqueue(session, run)
            advance_run(session, lock_work_run(session, run_id))
            intake_id = session.scalars(select(Step.id).where(Step.run_id == run_id, Step.stage == "intake")).one()
        intake = self.adapter("openai")
        assert self.execute(intake_id, intake)["status"] == "persisted"
        assert len(intake.sent) == 1
        with self.factory() as session:
            steps = {row.provider: row.id for row in session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal"))}
            assert len(steps) == 3 and session.get(Run, run_id).stage == "proposals"
        return run_id, steps

    def adapter(self, provider, after_send=None):
        class CountedHTTP(HTTPProvider):
            def generate(self, request):
                self.requests.append(request)
                return super().generate(request)

        def send(wire):
            request = adapter.requests[-1]
            adapter.sent.append((request.step_id, wire.method))
            assert wire.method == "POST"
            if after_send is not None:
                try:
                    after_send(request)
                except Exception as error:
                    # The worker correctly converts adapter exceptions into
                    # receipts. Re-raise test callback failures at its caller.
                    adapter.callback_errors.append(error)
                    raise
            output = SimulatedProvider(provider).generate(request).output.model_dump(mode="json")
            adapter.outputs[request.step_id] = output
            return httpx.Response(200, json=response_for(provider, output), headers={"x-request-id": "offline-cutoff-receipt"})

        adapter = CountedHTTP(provider, self.configuration, api_key="offline-synthetic", transport=httpx.MockTransport(send))
        adapter.requests, adapter.sent, adapter.outputs, adapter.callback_errors = [], [], {}, []
        return adapter

    def execute(self, step_id, adapter):
        outcome = execute_step(step_id, session_factory=self.factory, adapter_registry={adapter.provider: adapter})
        if getattr(adapter, "callback_errors", None):
            raise adapter.callback_errors[0]
        return outcome

    def elapsed(self, run_id, seconds):
        with self.factory.begin() as session:
            run = session.get(Run, run_id)
            run.active_seconds, run.active_started_at = seconds, utcnow()

    def finish(self, run_id):
        for _ in range(6):
            with self.factory() as session:
                run = session.get(Run, run_id)
                if run.status in {"completed", "completed_with_limitations", "failed", "cancelled"}:
                    return
                pending = list(session.scalars(select(Step).where(Step.run_id == run_id, Step.status == "pending")))
            assert pending
            for step in pending:
                assert self.execute(step.id, self.adapter(step.provider))["status"] == "persisted"
        raise AssertionError("native finishing stages did not settle")


@pytest.fixture
def runtime(tmp_path, monkeypatch, request):
    provider_data = synthetic_configuration()
    provider_data["limits"]["active_seconds"] = getattr(request, "param", 600)
    for item in provider_data["capabilities"].values():
        item["context_window_tokens"] = 131072
    provider_file = tmp_path / "offline-provider.json"
    provider_file.write_text(json.dumps(provider_data))
    settings = replace(Settings(), paid_access_enabled=True, execution_mode="live", provider_config_file=provider_file,
        artifact_directory=tmp_path / "artifacts", durability_control_directory=tmp_path / "control")
    monkeypatch.setattr(configuration, "settings", settings)
    engine = create_engine(f"sqlite:///{tmp_path / 'paid-cutoff.sqlite'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False, info={"artifact_directory": settings.artifact_directory,
        "durability_control_directory": settings.durability_control_directory})
    try:
        yield PaidRuntime(factory, run_configuration(settings, "live"))
    finally:
        assert engine.pool.checkedout() == 0
        engine.dispose()


def assert_waiting(runtime, run_id, expected):
    with runtime.factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stage, run.stop_reason) == ("running", "proposals", None)
        for step_id, status in expected.items():
            step = session.get(Step, step_id)
            assert step.status == status and step.error_code is None
            if status == "authorized":
                assert step.lease_owner and step.lease_expires_at
        assert session.scalar(select(ReportVersion.id).where(ReportVersion.run_id == run_id)) is None


@pytest.mark.parametrize("runtime,elapsed", [(600, 245), (360, 5)], indirect=["runtime"])
def test_native_paid_siblings_survive_dispatcher_and_first_receipt(runtime, elapsed):
    """The audit's 600/190 and shorter operator budget use real paid receipts."""
    run_id, steps = runtime.start()
    runtime.elapsed(run_id, 200 if elapsed == 245 else 0)
    expected = {step_id: "authorized" for step_id in steps.values()}
    seen = []

    def all_sent(_):
        runtime.elapsed(run_id, elapsed)
        with runtime.factory() as session:
            assert 140 < capacity_delay_seconds(session) <= 150
            assert capacity_delay_seconds(session, exclude_run_id=run_id) == 0
            assert not provider_capacity_available(session, "openai", mandatory=True)
        reconcile_once(session_factory=runtime.factory)
        assert_waiting(runtime, run_id, expected)
        seen.append("dispatcher with three paid sends")

    google = runtime.adapter("google", all_sent)

    def second_sent(_):
        assert runtime.execute(steps["google"], google)["status"] == "persisted"
        expected[steps["google"]] = "succeeded"
        # Saving the first receipt itself calls advance_run with two siblings
        # still paid and in flight. The dispatcher must also preserve them.
        assert_waiting(runtime, run_id, expected)
        reconcile_once(session_factory=runtime.factory)
        assert_waiting(runtime, run_id, expected)
        seen.append("first receipt with two paid siblings")

    anthropic = runtime.adapter("anthropic", second_sent)

    def first_sent(_):
        assert runtime.execute(steps["anthropic"], anthropic)["status"] == "persisted"
        expected[steps["anthropic"]] = "succeeded"
        assert_waiting(runtime, run_id, expected)
        reconcile_once(session_factory=runtime.factory)
        assert_waiting(runtime, run_id, expected)
        seen.append("quorum with one paid sibling")

    openai = runtime.adapter("openai", first_sent)
    assert runtime.execute(steps["openai"], openai)["status"] == "persisted"
    assert len(seen) == 3
    for adapter in (openai, anthropic, google):
        assert len(adapter.sent) == 1
        assert runtime.execute(adapter.requests[0].step_id, adapter)["status"] == "settled"
        assert len(adapter.sent) == 1
    runtime.finish(run_id)
    with runtime.factory() as session:
        run = session.get(Run, run_id)
        assert (run.status, run.stop_reason) == ("completed", "protocol_complete")
        for provider, adapter in (("openai", openai), ("anthropic", anthropic), ("google", google)):
            step = session.get(Step, steps[provider])
            attempt = session.scalars(select(Attempt).where(Attempt.step_id == step.id)).one()
            operation = session.get(BudgetOperation, attempt.id)
            assert step.status == attempt.status == "succeeded" and step.calls == 1
            assert step.result_json["output"] == attempt.response_json["output"] == adapter.outputs[step.id]
            assert not attempt.response_json.get("content_discarded", False)
            assert attempt.completed_at and attempt.usage_certainty == "reported"
            assert operation.status == "settled" and Decimal(operation.settled_usd) > 0
        assert len(list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "content.committed")))) == 6
        report = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one()
        assert report.content["usage"]["status"] == "reported" and Decimal(report.content["usage"]["actual_cost"]) > 0


@pytest.mark.parametrize("successful", [0, 1, 2])
@pytest.mark.parametrize("visible_status", ["pending", "claimed", "authorized"])
def test_cutoff_never_retires_a_current_paid_authorization(runtime, successful, visible_status):
    run_id, steps = runtime.start()
    for provider in ("openai", "anthropic")[:successful]:
        assert runtime.execute(steps[provider], runtime.adapter(provider))["status"] == "persisted"
    runtime.elapsed(run_id, 200)

    def sent(_):
        # A current immutable authorization remains paid even if the mutable
        # Step status is inconsistent. The scheduler may not clear its lease.
        with runtime.factory.begin() as session:
            step = session.get(Step, steps["google"])
            step.status = visible_status
            lease = (step.lease_owner, step.lease_expires_at)
            run = lock_work_run(session, run_id)
            run.active_seconds, run.active_started_at = 400, utcnow()
            assert optional_cutoff_reached(remaining_seconds=200)
            advance_run(session, run)
            assert step.status == visible_status and step.error_code is None
            assert (step.lease_owner, step.lease_expires_at) == lease
            assert run.status == "running" and run.stage == "proposals"
            # Restore only the deliberately inconsistent status so receipt
            # authentication still sees its original live authorization.
            step.status = "authorized"

    adapter = runtime.adapter("google", sent)
    assert runtime.execute(steps["google"], adapter)["status"] == "persisted"
    assert len(adapter.sent) == 1
    with runtime.factory() as session:
        assert session.get(Step, steps["google"]).status == "succeeded"
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == steps["google"])).one()
        assert attempt.completed_at and attempt.usage_certainty == "reported"
        assert session.get(BudgetOperation, attempt.id).status == "settled"


@pytest.mark.parametrize("distinct", [False, True])
@pytest.mark.parametrize("unsent_status", ["pending", "claimed"])
def test_unsent_cutoff_requires_two_distinct_successful_proposers(runtime, distinct, unsent_status):
    run_id, steps = runtime.start()
    assert runtime.execute(steps["openai"], runtime.adapter("openai"))["status"] == "persisted"
    if distinct:
        assert runtime.execute(steps["anthropic"], runtime.adapter("anthropic"))["status"] == "persisted"
    else:
        with runtime.factory.begin() as session:
            original = session.get(Step, steps["openai"])
            duplicate_id = f"duplicate_{uuid4().hex}"
            session.add(Step(id=duplicate_id, run_id=run_id, stage="proposal",
                role_slot_id="same_vendor_second_role", provider=original.provider, status="pending"))
        assert runtime.execute(duplicate_id, runtime.adapter("openai"))["status"] == "persisted"
    with runtime.factory.begin() as session:
        run = lock_work_run(session, run_id)
        run.active_seconds, run.active_started_at = 400, utcnow()
        step = session.get(Step, steps["google"])
        step.status = unsent_status
        if unsent_status == "claimed":
            step.lease_owner, step.lease_expires_at = "unsent_claim", utcnow() + timedelta(seconds=150)
        advance_run(session, run)
        assert step.status == ("skipped" if distinct else unsent_status)
        assert step.error_code == ("mandatory_finish_cutoff" if distinct else None)
        assert run.status == "running" and run.stage == ("synthesis" if distinct else "proposals")
        assert session.scalar(select(Attempt.id).where(Attempt.step_id == step.id)) is None
        skipped = list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "step.skipped")))
        assert len(skipped) == int(distinct)
        if distinct:
            assert step.lease_owner is None and step.lease_expires_at is None
            assert skipped[0].payload == {"step_id": step.id, "stage": "proposal", "provider": "google", "error_code": "mandatory_finish_cutoff"}


class PaidRepair(SimulatedProvider):
    def conservative_bound(self, request):
        return Decimal("0.01")

    def generate(self, request):
        result = super().generate(request)
        if self.calls == 1:
            raise ProviderFailure("schema_invalid", retryable=True, may_have_sent=True, cost_usd=Decimal("0.002"))
        return replace(result, cost_usd=Decimal("0.003"), simulated=False)


def test_proposal_repair_fits_its_window_while_own_paid_siblings_wait(runtime):
    run_id, steps = runtime.start()
    runtime.elapsed(run_id, 200)  # 400 s remains: repair + 190 s finish + margin fit.
    repair = PaidRepair("openai")

    def both_siblings_sent(_):
        assert runtime.execute(steps["openai"], repair)["status"] == "persisted"
        with runtime.factory() as session:
            failed = session.get(Step, steps["openai"])
            assert failed.status == "pending" and failed.error_code == "schema_invalid" and failed.calls == 1
            attempt = session.scalars(select(Attempt).where(Attempt.step_id == failed.id)).one()
            assert attempt.completed_at and attempt.status == "failed" and attempt.usage_certainty == "reported"
            assert session.get(BudgetOperation, attempt.id).status == "settled"
            assert capacity_delay_seconds(session) > 140
            assert capacity_delay_seconds(session, exclude_run_id=run_id) == 0
            retry = list(session.scalars(select(Event).where(Event.run_id == run_id, Event.event_type == "step.retry_scheduled")))
            assert len(retry) == 1 and retry[0].payload["step_id"] == failed.id

    google = runtime.adapter("google", both_siblings_sent)
    anthropic = runtime.adapter("anthropic", lambda _: runtime.execute(steps["google"], google))
    assert runtime.execute(steps["anthropic"], anthropic)["status"] == "persisted"
    with runtime.factory.begin() as session:
        run = lock_work_run(session, run_id)
        run.active_seconds, run.active_started_at = 400, utcnow()
        advance_run(session, run)
        # The old paid failure is completed. Its unsent queued repair may be
        # retired once two other independent proposals have succeeded.
        step = session.get(Step, steps["openai"])
        assert step.status == "skipped" and step.error_code == "mandatory_finish_cutoff" and step.calls == 1
        assert run.stage == "synthesis"
    assert repair.calls == 1


@pytest.mark.parametrize("providers", [("openai", "openai"), ("openai", "anthropic", "google")])
def test_excluding_own_planning_delay_keeps_real_global_and_provider_capacity(runtime, providers):
    run_id, steps = runtime.start()
    selected = [steps["openai"], steps["anthropic"], steps["google"]][:len(providers)]
    with runtime.factory.begin() as session:
        for step_id, provider in zip(selected, providers):
            session.get(Step, step_id).provider = provider

    def check_capacity(_):
        with runtime.factory() as session:
            assert 140 < capacity_delay_seconds(session, exclude_run_id="another_queued_run") <= 150
            assert capacity_delay_seconds(session, exclude_run_id=run_id) == 0
            assert not provider_capacity_available(session, "openai", mandatory=True)
            assert provider_capacity_available(session, "google", mandatory=True) is (len(providers) == 2)

    def nested(index):
        callback = check_capacity if index == len(providers) - 1 else lambda _: runtime.execute(selected[index + 1], nested(index + 1))
        return runtime.adapter(providers[index], callback)

    assert runtime.execute(selected[0], nested(0))["status"] == "persisted"


@pytest.mark.parametrize("current_status", ["pending", "claimed", "authorized"])
@pytest.mark.parametrize("invalid_ledger", [False, True])
def test_terminal_fence_classifies_current_paid_work_and_preserves_late_receipt(runtime, current_status, invalid_ledger):
    run_id, steps = runtime.start()
    reports_at_fence = []

    def sent(_):
        with runtime.factory.begin() as session:
            run = lock_work_run(session, run_id)
            session.get(Step, steps["openai"]).status = current_status
            unsent = session.get(Step, steps["anthropic"])
            unsent.status, unsent.lease_owner = "claimed", "unsent_claim"
            unsent.lease_expires_at = utcnow() + timedelta(seconds=150)
            if invalid_ledger:
                session.add(BudgetOperation(id=f"bad_{uuid4().hex}", run_id=run_id, owner_id=run.owner_id,
                    kind="tool", status="settled", reserved_usd="0", settled_usd="unreadable", metadata_json={}))
                session.flush()
            finalize_run(session, run, reason="active_deadline_exceeded")
            expected_reason = "ledger_integrity_failed" if invalid_ledger else "active_deadline_exceeded"
            assert run.status == "failed" and run.stop_reason == expected_reason
            for provider, expected in (("openai", "failed"), ("anthropic", "skipped"), ("google", "skipped")):
                step = session.get(Step, steps[provider])
                assert (step.status, step.error_code, step.result_json) == (expected, expected_reason, None)
                assert step.lease_owner is None and step.lease_expires_at is None
            reports_at_fence.extend(json.dumps(row.content, sort_keys=True) for row in session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)))
            assert len(reports_at_fence) == int(not invalid_ledger)
            attempt = session.scalars(select(Attempt).where(Attempt.step_id == steps["openai"])).one()
            assert attempt.status == "authorized" and attempt.completed_at is None
            assert session.get(BudgetOperation, attempt.id).status == "reserved"

    adapter = runtime.adapter("openai", sent)
    assert runtime.execute(steps["openai"], adapter)["status"] == "late_result_fenced"
    assert runtime.execute(steps["openai"], adapter)["status"] == "settled" and len(adapter.sent) == 1
    with runtime.factory() as session:
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == steps["openai"])).one()
        assert attempt.completed_at and attempt.status == "succeeded" and attempt.usage_certainty == "reported"
        assert attempt.response_json["content_discarded"] is True
        operation = session.get(BudgetOperation, attempt.id)
        assert operation.status == "settled" and Decimal(operation.settled_usd) > 0
        assert session.get(Step, steps["openai"]).status == "failed"
        assert session.get(Step, steps["openai"]).result_json is None
        assert [json.dumps(row.content, sort_keys=True) for row in session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id))] == reports_at_fence
        assert not list(session.scalars(select(Event).where(Event.run_id == run_id,
            Event.event_type.in_(["step.retry_scheduled", "role.reassigned", "content.committed"]),
            Event.payload["step_id"].as_string() == steps["openai"])))


@pytest.mark.parametrize("invalid_ledger", [False, True])
def test_terminal_pending_repair_is_unsent_despite_its_previous_paid_call(runtime, invalid_ledger):
    run_id, steps = runtime.start()
    adapter = PaidRepair("openai")
    assert runtime.execute(steps["openai"], adapter)["status"] == "persisted"
    with runtime.factory.begin() as session:
        run = lock_work_run(session, run_id)
        step = session.get(Step, steps["openai"])
        assert step.status == "pending" and step.calls == 1 and step.lease_owner is None
        attempt = session.scalars(select(Attempt).where(Attempt.step_id == step.id)).one()
        assert attempt.completed_at and attempt.status == "failed" and attempt.usage_certainty == "reported"
        receipt = deepcopy(attempt.response_json)
        operation = session.get(BudgetOperation, attempt.id)
        assert operation.status == "settled" and Decimal(operation.settled_usd) == Decimal("0.002")
        if invalid_ledger:
            session.add(BudgetOperation(id=f"bad_{uuid4().hex}", run_id=run_id, owner_id=run.owner_id,
                kind="tool", status="settled", reserved_usd="0", settled_usd="unreadable", metadata_json={}))
            session.flush()
        finalize_run(session, run, reason="active_deadline_exceeded")
        assert step.status == "skipped"
        assert step.error_code == ("ledger_integrity_failed" if invalid_ledger else "active_deadline_exceeded")
        assert step.result_json is None and step.lease_owner is None and step.lease_expires_at is None
        assert attempt.response_json == receipt and attempt.completed_at and operation.status == "settled"
        assert Decimal(operation.settled_usd) == Decimal("0.002")
    assert runtime.execute(steps["openai"], adapter)["status"] == "settled" and adapter.calls == 1
