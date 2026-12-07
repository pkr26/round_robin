"""Research sizing and admission use the run's accepted context policy."""

from datetime import timedelta
from decimal import Decimal
import hashlib
import json
import os
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import (
    Base, BudgetOperation, Event, EvidenceRecord, Meeting, Owner, PreflightRecord, Run, utcnow,
)
from round_robin.database.services import canonical_hash, enqueue, lock_policies
from round_robin.fixtures import sample_brief
from round_robin.orchestration import configuration as frozen_configuration
from round_robin.providers.base import ProviderFailure
from round_robin.research import service
from round_robin.research.fetcher import FetchResponse
from round_robin.research.search import SearchHit
from round_robin.schemas.briefs import DraftBrief


def _operator_configuration():
    providers = ("openai", "anthropic", "google")
    return {
        "version": "research-context-v1", "funded": True, "prompt_version": "research-prompts-v1",
        "models": {provider: f"synthetic-{provider}-model" for provider in providers},
        "pricing": {provider: {
            "version": "research-pricing-v1", "input_usd_per_million": "1",
            "output_usd_per_million": "2", "billable_output_bound_tokens": 4096,
            "reasoning_exposure_bounded": True, "effective_date": utcnow().date().isoformat(),
        } for provider in providers},
        "capabilities": {provider: {
            "structured_text": True, "context_window_tokens": 2000000,
            "verified_at": utcnow().isoformat(), "evidence_version": "research-evidence-v1",
        } for provider in providers},
        "limits": {"per_run_usd": "2", "owner_daily_usd": "10", "owner_monthly_usd": "50"},
        "finish_policy": {"reserved_usd": "0.40"},
        "aggregate_funding": {
            "deployment_daily_usd": "10", "deployment_monthly_usd": "50",
            "owner_daily_usd": "8", "owner_monthly_usd": "40",
        },
        "anthropic_api_version": "2023-06-01",
        "expires_at": (utcnow() + timedelta(hours=1)).isoformat(),
        "fallbacks": {stage: list(providers) for stage in ("intake", "synthesis", "audit")},
        "research": {"enabled": True, "pricing_version": "research-search-v1", "per_request_usd": "0.01"},
    }


def _seed_research_run(factory, configuration, brief, deployment_epoch):
    with factory.begin() as session:
        session.add(Owner(id="owner_research"))
        session.flush()
        session.add(Meeting(id="meeting_research", owner_id="owner_research", title=brief.title))
        session.flush()
        session.add(PreflightRecord(
            id="preflight_research", meeting_id="meeting_research", owner_id="owner_research",
            draft_revision=brief.revision, draft_hash=canonical_hash(brief.model_dump(mode="json")),
            configuration_hash=canonical_hash(configuration), payload={"configuration": configuration},
            expires_at=utcnow() + timedelta(minutes=10),
        ))
        session.flush()
        run = Run(
            id="run_research", meeting_id="meeting_research", owner_id="owner_research",
            preflight_id="preflight_research", input_snapshot=brief.model_dump(mode="json"),
            configuration=configuration, status="running", stage="proposals", deployment_epoch=deployment_epoch,
            initial_admission_expires_at=utcnow() + timedelta(minutes=30),
            first_admitted_at=utcnow(), active_started_at=utcnow(),
        )
        session.add(run)
        session.flush()
        enqueue(session, run)
        for policy in lock_policies(session, run.owner_id):
            policy.spending_locked = False
            policy.limit_usd = "10"
            policy.metadata_json = {"daily_usd": "10", "monthly_usd": "50"}
        frozen_configuration.verify_frozen_configuration(run)
        assert service.schedule_research(session, run)
    return run.id


@pytest.fixture
def research_runtime(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'research.sqlite'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False, info={
        "artifact_directory": tmp_path / "artifacts", "durability_control_directory": tmp_path / "durability",
    })

    def start(enabled, *, large=False):
        path = tmp_path / "operator.json"
        path.write_text(json.dumps(_operator_configuration()))
        monkeypatch.setenv("ROUND_ROBIN_REAL_MODEL_V0", "1" if enabled else "0")
        settings = Settings(
            provider_config_file=path, paid_access_enabled=True, execution_mode="live",
            artifact_directory=tmp_path / "artifacts", durability_control_directory=tmp_path / "durability",
        )
        monkeypatch.setattr(frozen_configuration, "settings", settings)
        configuration = run_configuration(settings, "live")
        assert configuration["funded"] and "inference_policy" not in configuration
        brief = sample_brief().model_dump(mode="json")
        brief["public_research_terms"] = [{"id": "term_public", "text": "supplier installation schedule"}]
        if large:
            brief["background"] = "🧭" * 12000
        run_id = _seed_research_run(factory, configuration, DraftBrief.model_validate(brief), settings.deployment_epoch)
        current_flag = "0" if enabled else "1"
        monkeypatch.setenv("ROUND_ROBIN_REAL_MODEL_V0", current_flag)
        return SimpleNamespace(
            factory=factory, run_id=run_id, configuration=configuration,
            saved_policy=configuration.get("real_model_policy"), current_flag=current_flag, tmp_path=tmp_path,
        )

    try:
        yield start
    finally:
        assert engine.pool.checkedout() == 0
        engine.dispose()


class _OfflineSearch:
    def __init__(self, runtime, hits=()):
        self.runtime, self.hits = runtime, list(hits)
        self.calls, self.operation_ids = [], []

    def search(self, query, **kwargs):
        with self.runtime.factory() as session:
            run = session.get(Run, self.runtime.run_id)
            meeting = session.get(Meeting, run.meeting_id)
            operation_id = run.configuration["research_operation_ids"][-1]
            operation = session.get(BudgetOperation, operation_id)
            assert operation.kind == "public_search" and operation.status == "reserved"
            assert Decimal(operation.reserved_usd) == Decimal("0.01") and not operation.metadata_json["model_call"]
            assert operation.owner_id == run.owner_id == meeting.owner_id == "owner_research"
            assert run.execution_fence == meeting.execution_fence == 0
            assert operation.metadata_json["epoch"] == run.deployment_epoch
            authorized = list(session.scalars(select(Event).where(
                Event.run_id == run.id, Event.event_type == "research.query_authorized",
            )))
            assert any(event.payload["operation_id"] == operation_id for event in authorized)
            assert query in {item["query"] for item in run.configuration["research_plan"]}
        assert operation_id not in self.operation_ids
        self.operation_ids.append(operation_id)
        self.calls.append(query)
        return self.hits


def _execute_once(runtime, search, **kwargs):
    assert service.execute_research(runtime.run_id, session_factory=runtime.factory, search=search, **kwargs)
    assert not service.execute_research(runtime.run_id, session_factory=runtime.factory, search=search, **kwargs)


def _snapshot(runtime, label, **observations):
    with runtime.factory() as session:
        run = session.get(Run, runtime.run_id)
        operations = list(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run.id)))
        events = list(session.scalars(select(Event).where(Event.run_id == run.id).order_by(Event.sequence)))
        evidence = list(session.scalars(select(EvidenceRecord).where(EvidenceRecord.run_id == run.id)))
        result = {
            "summary": run.configuration["research_summary"],
            "search_price": run.configuration["research"]["per_request_usd"],
            "operations": [{"id": row.id, "kind": row.kind, "status": row.status,
                            "reserved_usd": row.reserved_usd, "settled_usd": row.settled_usd}
                           for row in operations],
            "events": [{"type": row.event_type, "payload": row.payload} for row in events],
            "evidence": [row.content for row in evidence],
            **observations,
        }
        assert run.configuration["research_state"] == "done" and run.configuration["research_lease_id"] is None
        assert run.configuration.get("real_model_policy") == runtime.saved_policy
        assert os.environ["ROUND_ROBIN_REAL_MODEL_V0"] == runtime.current_flag
        assert run.execution_fence == 0 and run.deployment_epoch == runtime.configuration["deployment_epoch"]
        assert all(row.owner_id == run.owner_id == "owner_research" for row in operations)
        for row in evidence:
            assert row.owner_id == run.owner_id and row.meeting_id == run.meeting_id
            assert row.content["id"] == row.id and row.content["run_id"] == run.id
            assert row.content["owner_id"] == run.owner_id
            assert row.sha256 == hashlib.sha256(row.content["text"].encode()).hexdigest()
    (runtime.tmp_path / f"{label}.json").write_text(json.dumps(result, indent=2, default=str))
    return result


def _assert_searches(snapshot, search, count):
    assert len(search.calls) == count
    operations = snapshot["operations"]
    searches = [row for row in operations if row["kind"] == "public_search"]
    holds = [row for row in operations if row["kind"] == "finish_hold"]
    assert {row["id"] for row in searches} == set(search.operation_ids)
    assert len(searches) == count and all(row["status"] == "settled" for row in searches)
    assert all(Decimal(row["settled_usd"]) == Decimal(row["reserved_usd"]) == Decimal(snapshot["search_price"])
               for row in searches)
    assert len(holds) == bool(count) and all(row["status"] == "held" for row in holds)
    assert len(operations) == count + bool(count)
    authorized = [row for row in snapshot["events"] if row["type"] == "research.query_authorized"]
    assert {row["payload"]["operation_id"] for row in authorized} == set(search.operation_ids)
    assert len(authorized) == count
    if count:
        assert len([row for row in snapshot["events"] if row["type"] == "research.settled"]) == 1
    else:
        unavailable = [row for row in snapshot["events"] if row["type"] == "research.unavailable"]
        assert len(unavailable) == 1 and unavailable[0]["payload"]["reason"] == "downstream_context_reserve"


@pytest.mark.parametrize("enabled", (True, False), ids=("saved-flagged", "saved-legacy"))
def test_research_real_utf8_packet_and_search_use_saved_policy(research_runtime, enabled):
    runtime = research_runtime(enabled, large=True)
    search = _OfflineSearch(runtime)
    size = None
    with runtime.factory() as session:
        run = session.get(Run, runtime.run_id)
        if enabled:
            try:
                size = service.proposal_packet_bytes(session, run, [])
            except ProviderFailure as failure:
                assert failure.code == "context_limit" and not failure.may_have_sent
                raise
            assert 48000 < size < 200000
        else:
            with pytest.raises(ProviderFailure) as caught:
                service.proposal_packet_bytes(session, run, [])
            assert caught.value.code == "context_limit" and not caught.value.may_have_sent
    _execute_once(runtime, search)
    snapshot = _snapshot(runtime, "real-packet", packet_bytes=size)
    _assert_searches(snapshot, search, 3 if enabled else 0)
    if not enabled:
        assert snapshot["summary"]["reason"] == "downstream_context_reserve"


@pytest.mark.parametrize("remaining", (513, 512), ids=("one-byte-room", "reserve-equality-blocked"))
def test_research_search_reserve_uses_saved_initial_limit(research_runtime, monkeypatch, remaining):
    runtime = research_runtime(True)
    measured, saved_policies = [], []

    def size(session, run, passages):
        assert not passages
        saved_policies.append(run.configuration.get("real_model_policy"))
        measured.append(200000 - remaining)
        return measured[-1]

    monkeypatch.setattr(service, "proposal_packet_bytes", size)
    search = _OfflineSearch(runtime)
    _execute_once(runtime, search)
    snapshot = _snapshot(runtime, "search-reserve", measurements=measured)
    assert measured == [200000 - remaining] and saved_policies == [runtime.saved_policy]
    _assert_searches(snapshot, search, 3 if remaining == 513 else 0)
    if remaining == 512:
        assert snapshot["summary"]["reason"] == "downstream_context_reserve"


def test_research_passages_keep_fitting_content_before_and_after_sizing_fault(research_runtime, monkeypatch):
    runtime = research_runtime(True)
    texts = {
        "fit": "FIT café 🧭 supplier schedule", "over": "OVER café 🧭 supplier schedule",
        "fault": "FAULT café 🧭 supplier schedule", "later": "LATER café 🧭 supplier schedule",
    }
    observations = []

    def size(session, run, passages):
        if not passages:
            return 50000
        current = passages[-1]["text"]
        observations.append({
            "current": current, "retained": [item["text"] for item in passages[:-1]],
            "saved_policy": run.configuration.get("real_model_policy"),
        })
        if current.startswith("FAULT"):
            raise ProviderFailure("synthetic_measurement_fault", may_have_sent=False)
        return 200001 if current.startswith("OVER") else 200000 if current.startswith("FIT") else 199999

    monkeypatch.setattr(service, "proposal_packet_bytes", size)
    search = _OfflineSearch(runtime, [SearchHit("Public source", f"https://example.com/{key}") for key in texts])
    fetched = []

    class Pages:
        def get(self, target, **kwargs):
            fetched.append(target.url)
            return FetchResponse(200, {"content-type": "text/plain"}, texts[target.url.rsplit("/", 1)[-1]].encode())

    _execute_once(runtime, search, transport=Pages(), resolver=lambda _: ["93.184.216.34"])
    snapshot = _snapshot(runtime, "fetched-passages", measurements=observations, fetched=fetched)
    assert {row["text"] for row in snapshot["evidence"]} == {texts["fit"], texts["later"]}
    assert [row["current"] for row in observations] == list(texts.values())
    assert observations[0]["retained"] == []
    assert all(row["retained"] == [texts["fit"]] for row in observations[1:])
    assert all(row["saved_policy"] == runtime.saved_policy for row in observations)
    assert fetched == [f"https://example.com/{key}" for key in texts]
    assert "downstream_context_reserve" in snapshot["summary"]["limitations"]
    _assert_searches(snapshot, search, 3)
