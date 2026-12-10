"""Multi-day liveness, decision evidence, and portable fixture regressions."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError

from backend.tests import test_exhaustive_runtime_workers as existing_worker_tests
from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import command, create
from backend.tests.test_evidence_regressions import complete_brief
from backend.tests.test_orchestration import drain, factory, seed
from backend.tests.test_runtime_regressions import live_app
from backend.tests.test_study_runner import mock_registry
from round_robin.database.models import BudgetOperation, ReportVersion, Run, utcnow
from round_robin.providers.simulated import SimulatedProvider


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="gap-services-integration-3")
def test_gap_services_integration_3(factory, monkeypatch):
    engine = factory.kw["bind"]

    def enforce_relations(connection, record):
        connection.execute("PRAGMA foreign_keys=ON")

    # PostgreSQL always enforces this declared relation. Run the old test
    # unchanged against the same constraint enforced by the local schema.
    engine.dispose()
    event.listen(engine, "connect", enforce_relations)
    try:
        with engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
            foreign_keys = connection.exec_driver_sql("PRAGMA foreign_key_list(outbox)").fetchall()
        assert any(row[2] == "runs" and row[3] == "run_id" for row in foreign_keys)
        try:
            existing_worker_tests.test_published_intents_use_step_and_run_state_without_replaying_completed_work(
                factory, monkeypatch,
            )
        except IntegrityError as error:
            if "INSERT INTO outbox" in error.statement and "FOREIGN KEY constraint failed" in str(error.orig):
                raise AuditBehaviorFailure(
                    "gap-services-integration-3", "The dispatcher test fixture required a forbidden orphan outbox row",
                ) from error
            raise
    finally:
        event.remove(engine, "connect", enforce_relations)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tests-slice-6-4")
def test_tests_slice_6_4(factory):
    brief = complete_brief()
    brief.options = brief.options[:2]
    brief.deadline = None
    brief.hard_requirements = [item for item in brief.hard_requirements if item.metric == "total_cost"]
    proposed = []
    first, second = [option.id for option in brief.options]

    class Viewpoint(SimulatedProvider):
        def __init__(self, provider, other_choice):
            super().__init__(provider)
            self.other_choice = other_choice

        def generate(self, request):
            result = super().generate(request)
            if request.stage != "proposal":
                return result
            picked = second if self.other_choice and self.provider == "anthropic" else first
            summary = (
                "The alternative reduces ongoing restocking even though setup costs more."
                if picked == second else "The quoted upfront equipment and maintenance costs favor the first option."
            )
            proposed.append((request.run_id, self.provider, picked, summary))
            return replace(result, output=result.output.model_copy(update={
                "recommendation_option_id": picked, "summary": summary,
            }))

    def publish(name, different):
        run_id = seed(factory, brief=brief, suffix=name)
        drain(factory, {provider: Viewpoint(provider, different) for provider in ("openai", "anthropic", "google")})
        with factory() as session:
            report = session.scalars(select(ReportVersion).where(ReportVersion.run_id == run_id)).one().content
        assert report["execution_status"] == "completed" and report["recommendation"]
        return run_id, report

    uniform_id, uniform = publish("uniform", False)
    split_id, split = publish("split", True)
    assert len([row for row in proposed if row[0] == uniform_id]) == 3
    dissenting = [row for row in proposed if row[0] == split_id and row[2] == second]
    assert len(dissenting) == 1
    phrase = dissenting[0][3]
    assert phrase not in json.dumps(uniform)
    if phrase not in json.dumps(split) and split["dissent"] == uniform["dissent"]:
        raise AuditBehaviorFailure(
            "tests-slice-6-4", "A healthy simulation hid a distinct alternative supported by one adviser",
        )
    assert phrase in json.dumps(split) or split["dissent"] != uniform["dissent"]


@pytest.mark.audit_case("budget-admission-9")
def test_budget_admission_9(tmp_path, monkeypatch):
    # Backdating operations crosses the monthly cap boundary in this fixture.
    # Keep that boundary fixed while allowing leases and retry clocks to advance.
    offset = datetime(2026, 12, 6, 12, tzinfo=UTC) - datetime.now(UTC)

    class ScenarioDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + offset

    # Patch the shared application clock's datetime binding so existing imports
    # and database defaults agree on the date. Pytest restores it after this case.
    monkeypatch.setattr("round_robin.database.models.datetime", ScenarioDateTime)
    app, configuration = live_app(tmp_path, monkeypatch, aggregate="1")
    sessions = app.state.session_factory
    registry, recorded = mock_registry(configuration)
    should_rate_limit = set()
    failure_counts = []

    def with_day_fault(provider, original_handler):
        def handle(request):
            payload = json.loads(request.content)
            if provider == "anthropic":
                packet = json.loads(payload["messages"][0]["content"])
            else:
                packet = json.loads(payload["contents"][0]["parts"][0]["text"])
            if packet["stage"] == "proposal" and provider in should_rate_limit:
                should_rate_limit.remove(provider)
                failure_counts.append(provider)
                return httpx.Response(429, headers={"retry-after": "0"},
                                      json={"error": {"type": "rate_limit_error", "message": "synthetic"}})
            return original_handler(request)
        return handle

    for provider in ("anthropic", "google"):
        adapter = registry[provider]
        adapter.transport = httpx.MockTransport(with_day_fault(provider, adapter.transport.handler))

    completed_days = 0
    try:
        with TestClient(app) as browser:
            for _ in range(14):
                should_rate_limit.update(("anthropic", "google"))
                meeting = create(browser)
                route = f"/api/meetings/{meeting['id']}"
                quote = browser.post(f"{route}/preflight", json=command(expected_draft_revision=1, mode="live"))
                assert quote.status_code == 200, quote.text
                accepted = browser.post(f"{route}/runs", json=command(
                    preflight_id=quote.json()["id"], expected_draft_revision=1,
                ))
                if accepted.status_code != 202:
                    with sessions() as session:
                        carried = [
                            item for item in session.scalars(select(BudgetOperation))
                            if item.status == "unknown"
                        ]
                        carried_amount = sum((Decimal(row.reserved_usd) for row in carried), start=Decimal(0))
                        assert carried_amount > 0 and all(row.authorized_at < utcnow().replace(tzinfo=None) - timedelta(hours=20)
                                                         for row in carried)
                    assert completed_days >= 2 and len(failure_counts) >= 2 * completed_days
                    assert recorded
                    if "budget" in quote.text.lower() or "budget" in accepted.text.lower():
                        raise AuditBehaviorFailure(
                            "budget-admission-9", "Ordinary retry traffic from earlier days eventually blocked a new local meeting",
                        )
                    assert accepted.status_code == 202, accepted.text
                run_id = accepted.json()["id"]
                drain(sessions, registry, ceiling=80)
                with sessions.begin() as session:
                    run = session.get(Run, run_id)
                    if run.status != "completed":
                        assert completed_days >= 2 and len(failure_counts) >= 2 * completed_days
                        if any(key in (run.stop_reason or "") for key in ("budget", "reserve")):
                            assert session.scalars(select(BudgetOperation).where(BudgetOperation.status == "unknown")).first()
                            raise AuditBehaviorFailure(
                                "budget-admission-9", "An accumulated prior-day liability displaced the otherwise funded finish",
                            )
                        assert run.status == "completed", run.stop_reason
                    completed_days += 1
                    for item in session.scalars(select(BudgetOperation)):
                        item.authorized_at -= timedelta(days=1)
        assert completed_days == 14 and len(failure_counts) == 28
    finally:
        app.state.engine.dispose()
