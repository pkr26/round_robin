"""Offline dispatch and engine reproductions with scripted providers."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_orchestration import drain, factory, seed
from round_robin.database.models import Attempt, Outbox, ReportVersion, Run, Step, utcnow
from round_robin.dispatcher import service
from round_robin.orchestration import budget, circuits
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import ProviderFailure
from round_robin.providers.simulated import SimulatedProvider
from round_robin.schemas.contributions import DiscussionObjection, ObjectionResponse
from round_robin.worker import tasks


VENDORS = ("openai", "anthropic", "google")


def _admit_intake(factory, run_id):
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
        step = session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "intake")).one()
        assert step.status == "pending" and session.get(Run, run_id).status == "running"
        return step.id


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="concurrency-durability-4")
def test_concurrency_durability_4(factory, monkeypatch):
    run_id = seed(factory)
    step_id = _admit_intake(factory, run_id)
    adapters = {name: SimulatedProvider(name) for name in VENDORS}
    capacity_available = False
    monkeypatch.setattr(tasks, "provider_capacity_available", lambda *args, **kwargs: capacity_available)
    deliveries = []
    live_rows = []

    for _ in range(3):
        with factory.begin() as session:
            session.execute(update(Outbox).where(Outbox.status == "pending").values(due_at=utcnow()))
        messages = []
        service.dispatch_once(session_factory=factory, sender=lambda kind, payload: messages.append((kind, payload)))
        batch = [payload for kind, payload in messages if kind == "execute"]
        deliveries.append(len(batch))
        for payload in batch:
            assert payload["step_id"] == step_id
            result = tasks.execute_step(
                step_id, session_factory=factory, adapter_registry=adapters,
                dispatch_generation=payload["dispatch_generation"],
            )
            assert result["status"] == "capacity_wait"
        with factory.begin() as session:
            session.execute(update(Outbox).where(Outbox.status == "published")
                            .values(published_at=utcnow() - timedelta(seconds=16)))
        service.reconcile_once(session_factory=factory)
        with factory() as session:
            live_rows.append(len(session.scalars(select(Outbox.id).where(
                Outbox.step_id == step_id, Outbox.kind == "execute", Outbox.status.in_(("pending", "published")),
            )).all()))
            assert session.scalar(select(Attempt).where(Attempt.run_id == run_id)) is None

    assert deliveries[0] == 1
    capacity_available = True
    drain(factory, adapters)
    with factory() as session:
        assert session.get(Run, run_id).status == "completed"
        assert len(session.scalars(select(Attempt.id).where(Attempt.step_id == step_id)).all()) == 1
    if live_rows[2] >= 2 * live_rows[1] >= 4 * live_rows[0] >= 8:
        raise AuditBehaviorFailure(
            "concurrency-durability-4", f"Repeated capacity waits multiplied one pending intake into {live_rows} live rows",
        )
    assert max(live_rows) <= 1 and max(deliveries) <= 1


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="concurrency-durability-6")
def test_concurrency_durability_6(factory, monkeypatch):
    control_id = seed(factory, suffix="broker_control")
    sent = []
    assert service.dispatch_once(
        session_factory=factory, sender=lambda kind, payload: sent.append((kind, payload)),
    ) == 1 and sent == [("advance", control_id)]

    queued = [seed(factory, suffix=f"broker_failure_{index}") for index in range(6)]
    broker_time = utcnow() + timedelta(seconds=1)
    elapsed = 0
    attempted = []

    def fail_publication(kind, payload):
        nonlocal elapsed
        assert kind == "advance" and payload in queued
        attempted.append(payload)
        elapsed += 5
        raise ConnectionError("synthetic broker connection exhausted its timeout")

    monkeypatch.setattr(service, "utcnow", lambda: broker_time + timedelta(seconds=elapsed))
    published = service.dispatch_once(session_factory=factory, sender=fail_publication)
    assert published == 0
    with factory() as session:
        recoverable = session.scalars(select(Outbox.run_id).where(
            Outbox.run_id.in_(queued), Outbox.kind == "advance", Outbox.status == "pending",
        )).all()
        assert sorted(recoverable) == sorted(queued)
    if len(set(attempted)) == len(queued) and elapsed == 30:
        raise AuditBehaviorFailure(
            "concurrency-durability-6", "The dispatcher serially spent a full broker timeout on every queued publication",
        )
    assert elapsed <= 10, "Broker downtime must not consume a full timeout for every queued publication"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="concurrency-durability-9")
def test_concurrency_durability_9(factory, monkeypatch):
    control_id = seed(factory, suffix="clock_control")
    control_step = _admit_intake(factory, control_id)
    control = SimulatedProvider("openai")
    assert tasks.execute_step(control_step, session_factory=factory,
                              adapter_registry={"openai": control})["status"] == "persisted"
    assert control.calls == 1
    drain(factory)

    skewed_id = seed(factory, suffix="clock_skew")
    skewed_step = _admit_intake(factory, skewed_id)
    with factory() as session:
        admitted = budget.aware(session.get(Run, skewed_id).active_started_at)
    # Only the process reading active time observes the skew. The persisted admission is unchanged.
    adapter = SimulatedProvider("openai")
    with monkeypatch.context() as skew:
        skew.setattr(budget, "utcnow", lambda: admitted - timedelta(seconds=2))
        tasks.execute_step(skewed_step, session_factory=factory, adapter_registry={"openai": adapter})

    with factory() as session:
        saved = session.get(Run, skewed_id)
        attempt = session.scalar(select(Attempt).where(Attempt.step_id == skewed_step))
        if saved.status == "failed" and saved.stop_reason == "clock_regression" and adapter.calls == 0 and attempt is None:
            raise AuditBehaviorFailure(
                "concurrency-durability-9", "A two-second worker clock difference failed the meeting before its first send",
            )
        assert saved.status in {"running", "completed"}
    drain(factory, {name: adapter if name == "openai" else SimulatedProvider(name) for name in VENDORS})
    with factory() as session:
        assert session.get(Run, skewed_id).status == "completed"
        assert len(session.scalars(select(Attempt.id).where(Attempt.step_id == skewed_step)).all()) == 1


class CorrectionAdapter(SimulatedProvider):
    def __init__(self, provider, *, repair_audit, audit_calls):
        super().__init__(provider)
        self.repair_audit = repair_audit
        self.audit_calls = audit_calls

    def generate(self, request):
        if request.stage != "audit":
            return super().generate(request)
        self.audit_calls.append(self.provider)
        if self.repair_audit and len(self.audit_calls) == 1:
            raise ProviderFailure("schema_invalid", retryable=True, may_have_sent=True)
        result = super().generate(request)
        if len(self.audit_calls) == (2 if self.repair_audit else 1):
            result = replace(result, output=result.output.model_copy(update={
                "audit_passed": False, "critical_defects": ["The synthesis omitted the second installation charge."],
            }))
        return result


def _correction_run(factory, *, repair_audit):
    run_id = seed(factory, suffix="repaired_audit" if repair_audit else "clean_audit")
    audit_calls = []
    adapters = {name: CorrectionAdapter(name, repair_audit=repair_audit, audit_calls=audit_calls) for name in VENDORS}
    drain(factory, adapters)
    with factory() as session:
        steps = session.scalars(select(Step).where(
            Step.run_id == run_id, Step.stage.in_(("synthesis", "audit")),
        )).all()
        return {(step.stage, step.stage_iteration): step for step in steps}, audit_calls


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="orchestration-control-7")
def test_orchestration_control_7(factory):
    control, clean_audit_calls = _correction_run(factory, repair_audit=False)
    assert len(clean_audit_calls) >= 2
    assert control[("audit", 0)].result_json["output"]["audit_passed"] is False
    assert control[("audit", 1)].result_json["output"]["audit_passed"] is True

    repaired, repaired_audit_calls = _correction_run(factory, repair_audit=True)
    first = repaired[("audit", 0)]
    assert first.status == "succeeded" and len(repaired_audit_calls) >= 2
    assert first.result_json["output"]["audit_passed"] is False
    if ("synthesis", 1) not in repaired and ("audit", 1) not in repaired:
        raise AuditBehaviorFailure(
            "orchestration-control-7", "One schema repair consumed the allowance needed to correct a rejected synthesis",
        )
    assert repaired[("synthesis", 1)].status == "succeeded"
    assert repaired[("audit", 1)].result_json["output"]["audit_passed"] is True


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="orchestration-control-11")
def test_orchestration_control_11(factory, monkeypatch):
    run_id = seed(factory)
    clock = datetime(2026, 11, 29, 19, tzinfo=timezone.utc)
    monkeypatch.setattr(circuits, "utcnow", lambda: clock)
    timeout = ProviderFailure("timeout", retryable=True, may_have_sent=True)
    with factory.begin() as session:
        run = session.get(Run, run_id)
        for _ in range(3):
            circuits.before_attempt(session, run, "openai")
            circuits.record_outcome(session, run, "openai", timeout)
            clock += timedelta(seconds=1)
        with pytest.raises(ProviderFailure) as cooling:
            circuits.before_attempt(session, run, "openai")
        assert cooling.value.code == "circuit_open"

        clock += timedelta(seconds=75)
        circuits.before_attempt(session, run, "openai")
        with pytest.raises(ProviderFailure) as occupied:
            circuits.before_attempt(session, run, "openai")
        assert occupied.value.code == "circuit_open"
        circuits.before_attempt(session, run, "anthropic")
        circuits.record_outcome(session, run, "openai", timeout)
        clock += timedelta(seconds=1)

        try:
            circuits.before_attempt(session, run, "openai")
        except ProviderFailure as reopened:
            assert reopened.code == "circuit_open"
        else:
            raise AuditBehaviorFailure(
                "orchestration-control-11", "A failed half-open probe immediately permitted a second call to the unavailable provider",
            )
        clock += timedelta(seconds=30)
        circuits.before_attempt(session, run, "openai")


class StaleReviewAdapter(SimulatedProvider):
    def generate(self, request):
        result = super().generate(request)
        output = result.output
        reference = request.evidence[0]["id"]
        if request.stage == "proposal" and self.provider == "openai":
            output = output.model_copy(update={"objections": [DiscussionObjection(
                alias="new_objection_1", concern="The installation scope is unclear.", severity="material",
                option_id="option_a", reference_ids=[reference],
            )]})
        elif request.stage == "synthesis" and any(peer["stage"] == "audit" for peer in request.peer_outputs):
            output = output.model_copy(update={
                "recommendation_option_id": "option_b", "summary": "The corrected synthesis prefers Option B.",
                "objection_responses": [ObjectionResponse(
                    objection_id=issue["id"], disposition="withdrawn",
                    response="The installation scope is now clear.", reference_ids=[reference],
                ) for issue in request.open_objections if issue["source_provider"] == "openai"],
            })
        elif request.stage == "audit":
            reviewed = next(peer for peer in request.peer_outputs if peer["stage"] == "synthesis")
            if reviewed["output"].get("recommendation_option_id") == "option_b":
                raise ProviderFailure("refusal", retryable=False, may_have_sent=True)
        return replace(result, output=output)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="orchestration-control-3")
def test_orchestration_control_3(factory):
    run_id = seed(factory)
    drain(factory, {name: StaleReviewAdapter(name) for name in VENDORS})
    with factory() as session:
        steps = {(step.stage, step.stage_iteration): step for step in session.scalars(select(Step).where(
            Step.run_id == run_id, Step.stage.in_(("synthesis", "audit")),
        ))}
        report = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one().content
    original, corrected = steps[("synthesis", 0)], steps[("synthesis", 1)]
    assert original.result_json["output"]["recommendation_option_id"] != "option_b"
    assert corrected.result_json["output"]["recommendation_option_id"] == "option_b"
    assert steps[("audit", 0)].result_json["output"]["audit_passed"] is True
    assert steps[("audit", 1)].status == "failed" and steps[("audit", 1)].error_code == "refusal"
    displayed_option = (report["recommendation"] or {}).get("option_id")
    corrected_issue = any(issue["status"] == "withdrawn" for issue in report["issues"])
    uses_correction = displayed_option == "option_b" or corrected_issue
    if report["assessment"]["audit_succeeded"] and report["readiness_dimensions"]["distinct_review"] and uses_correction:
        raise AuditBehaviorFailure(
            "orchestration-control-3", "The corrected synthesis inherited a distinct passing review from its superseded version",
        )
    if uses_correction:
        assert not report["assessment"]["audit_succeeded"] and report["readiness"] != "ready_to_choose"
