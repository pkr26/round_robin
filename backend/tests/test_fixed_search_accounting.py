"""Known fixed search fees settle independently from retrieved-content fences."""

from decimal import Decimal

import pytest
from sqlalchemy import select

from backend.tests.test_provider_configuration import synthetic_configuration
from backend.tests.test_research_context_policy import research_runtime
from round_robin.database.models import Attempt, BudgetOperation, EvidenceRecord, Run
from round_robin.orchestration.budget import model_call_count, operations_exposure
from round_robin.research import service
from round_robin.research.fetcher import FetchUnavailable
from round_robin.research.search import SearchHit


class _Search:
    def __init__(self, runtime, outcome):
        self.runtime, self.outcome, self.calls = runtime, outcome, []

    def search(self, query, **kwargs):
        self.calls.append(query)
        if self.outcome == "ambiguous":
            raise FetchUnavailable("synthetic uncertain search completion")
        if self.outcome == "fenced":
            with self.runtime.factory.begin() as session:
                session.get(Run, self.runtime.run_id).execution_fence += 1
            return [SearchHit("Synthetic late result", "https://example.com/late")]
        return []


@pytest.mark.parametrize("saved_flag", [False, True])
def test_successful_fixed_price_search_is_settled_once_even_without_hits(
    research_runtime, saved_flag,
):
    runtime = research_runtime(saved_flag)
    search = _Search(runtime, "success")
    assert service.execute_research(runtime.run_id, session_factory=runtime.factory, search=search)
    assert not service.execute_research(runtime.run_id, session_factory=runtime.factory, search=search)
    with runtime.factory() as session:
        run = session.get(Run, runtime.run_id)
        operations = list(session.scalars(select(BudgetOperation).where(
            BudgetOperation.run_id == run.id, BudgetOperation.kind == "public_search",
        )))
        assert len(search.calls) == len(operations) == 3
        price = Decimal(run.configuration["research"]["per_request_usd"])
        assert price > 0
        assert all(row.status == "settled" and Decimal(row.settled_usd) == price for row in operations)
        assert operations_exposure(operations) == len(operations) * price
        assert model_call_count(operations) == 0
        assert not list(session.scalars(select(Attempt)))
        assert not list(session.scalars(select(EvidenceRecord)))
        assert run.configuration["research_state"] == "done"
        assert run.configuration["research_summary"]["source_count"] == 0


def test_completed_search_fee_survives_a_content_fence(research_runtime):
    runtime = research_runtime(False)
    search = _Search(runtime, "fenced")
    assert not service.execute_research(runtime.run_id, session_factory=runtime.factory, search=search)
    assert not service.execute_research(runtime.run_id, session_factory=runtime.factory, search=search)
    with runtime.factory() as session:
        run = session.get(Run, runtime.run_id)
        operations = list(session.scalars(select(BudgetOperation).where(
            BudgetOperation.run_id == run.id, BudgetOperation.kind == "public_search",
        )))
        assert len(search.calls) == len(operations) == 1
        [operation] = operations
        assert operation.status == "settled"
        assert Decimal(operation.settled_usd) == Decimal(run.configuration["research"]["per_request_usd"])
        assert not list(session.scalars(select(EvidenceRecord)))


def test_search_without_a_complete_result_retains_exposure(research_runtime):
    runtime = research_runtime(False)
    search = _Search(runtime, "ambiguous")
    assert service.execute_research(runtime.run_id, session_factory=runtime.factory, search=search)
    assert not service.execute_research(runtime.run_id, session_factory=runtime.factory, search=search)
    with runtime.factory() as session:
        operations = list(session.scalars(select(BudgetOperation).where(
            BudgetOperation.run_id == runtime.run_id, BudgetOperation.kind == "public_search",
        )))
        assert len(search.calls) == len(operations) == 3
        assert all(row.status in {"reserved", "unknown"} and row.settled_usd is None for row in operations)
        assert operations_exposure(operations) == Decimal("0.03")


def test_fixed_search_settlement_does_not_enable_public_research_by_default():
    assert synthetic_configuration()["research"]["enabled"] is False
