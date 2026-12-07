"""Known-unsent research has a durable intent while its publisher holds the row."""
from decimal import Decimal

from datetime import timedelta

from sqlalchemy import event, select

from backend.tests.integration.test_postgres_api import postgres_app
from backend.tests.test_orchestration import seed
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import BudgetOperation, Outbox, Run, utcnow
from round_robin.database.services import lock_policies
from round_robin.dispatcher.service import dispatch_once, reconcile_once
from round_robin.fixtures import sample_brief
from round_robin.operations import durability
from round_robin.ops import set_policy_flag
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run, prepare_evidence
from round_robin.research.service import execute_research
from round_robin.schemas.briefs import DraftBrief


def test_postgresql_research_deferral_preserves_locked_publisher_intent(postgres_app, monkeypatch):
    factory = postgres_app.state.session_factory
    artifacts = postgres_app.state.settings.artifact_directory
    control = durability.control_path(artifacts)
    from dataclasses import replace as _live_profile_replace
    from round_robin.orchestration import configuration as _live_profile_configuration
    monkeypatch.setattr(_live_profile_configuration, "settings", _live_profile_replace(_live_profile_configuration.settings, execution_mode="live"))
    monkeypatch.setattr("round_robin.orchestration.configuration.verify_frozen_configuration", lambda run: None)
    config = run_configuration(Settings(), "simulated")
    config.update(mode="live", funded=True, research={
        "enabled": True, "pricing_version": "synthetic-search", "per_request_usd": "0.01",
    })
    brief = sample_brief().model_dump(mode="json")
    brief["public_research_terms"] = [{"id": "term_installation", "text": "label printer installation services"}]
    run_id = seed(factory, brief=DraftBrief.model_validate(brief), config=config)
    deliveries = select(Outbox).where(Outbox.kind == "research", Outbox.run_id == run_id)
    priority = utcnow() - timedelta(minutes=1)
    with factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked = False
            policy.limit_usd = "10"
            policy.metadata_json = {**policy.metadata_json, "daily_usd": "10", "monthly_usd": "50"}
        run = lock_work_run(session, run_id)
        run.stage = "proposals"
        prepare_evidence(session, run)
        advance_run(session, run)
        assert run.status == "running" and run.configuration["research_state"] == "pending"
        expected_queries = [item["query"] for item in run.configuration["research_plan"]]
        original = session.scalars(deliveries).one()
        original_id = original.id
        original.due_at = priority

    class OfflineSearch:
        def __init__(self):
            self.queries = []

        def search(self, query, **kwargs):
            self.queries.append(query)
            return []

    search = OfflineSearch()
    outcomes = []

    def bound_lock_wait(_session, _transaction, connection):
        connection.exec_driver_sql("SET LOCAL lock_timeout = '2s'")

    def deliver_while_locked(kind, identity):
        assert (kind, identity) == ("research", run_id)
        # dispatch_once has sent the message but still owns the original row.
        assert durability.mark_failure(
            factory, "artifact_storage_failed", artifact_directory=artifacts, control_directory=control,
        )
        outcomes.append(execute_research(identity, session_factory=factory, search=search))

    event.listen(factory, "after_begin", bound_lock_wait)
    try:
        assert dispatch_once(session_factory=factory, sender=deliver_while_locked, limit=1) == 1
    finally:
        event.remove(factory, "after_begin", bound_lock_wait)
    assert outcomes == [False] and search.queries == []
    with factory.begin() as session:
        run = session.get(Run, run_id)
        assert run.configuration["research_state"] == "pending"
        assert run.configuration.get("research_lease_id") is None
        assert session.scalar(select(BudgetOperation.id).where(
            BudgetOperation.run_id == run_id, BudgetOperation.kind == "public_search",
        )) is None
        original = session.scalars(deliveries).one()
        assert (original.id, original.status) == (original_id, "published")
        original.published_at = utcnow() - timedelta(seconds=16)

    assert durability.storage_check(
        factory, artifacts, clear=True, control_directory=control,
    )["durability_gate_cleared"]
    set_policy_flag(factory, name="spending_locked", value=False)
    reconcile_once(session_factory=factory)
    with factory.begin() as session:
        outstanding = session.scalars(deliveries).one()
        assert (outstanding.id, outstanding.status) == (original_id, "pending")
        outstanding.due_at = priority

    def recover(kind, identity):
        assert (kind, identity) == ("research", run_id)
        assert execute_research(identity, session_factory=factory, search=search)

    assert dispatch_once(session_factory=factory, sender=recover, limit=1) == 1
    assert not execute_research(run_id, session_factory=factory, search=search)
    assert search.queries == expected_queries
    with factory() as session:
        operations = session.scalars(select(BudgetOperation).where(
            BudgetOperation.run_id == run_id, BudgetOperation.kind == "public_search",
        )).all()
        assert len(operations) == len(expected_queries)
        assert all(operation.status == "settled" for operation in operations)
        assert all(Decimal(operation.settled_usd) == Decimal(operation.reserved_usd) == Decimal("0.01") for operation in operations)
