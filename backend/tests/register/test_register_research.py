"""Register checks for public web research (decision D3: off by default, fixed when contained).

Only these checks depend on the research fixtures of test_research_service, so
moving or deleting that module touches this module alone.
"""

from __future__ import annotations

from sqlalchemy import select

from audit_register import assert_corrected, finding
from round_robin.database.models import BudgetOperation
from test_research_service import PageFixture, SearchFixture, research_run  # noqa: F401  (fixture)


@finding("research-retrieval-1")
def test_html_extraction_keeps_table_cells_apart():
    from round_robin.research.fetcher import FetchAllowance, FetchResponse, collect_source

    page = ("<!doctype html><html><body><h1>ZD421 label printers</h1><table><thead><tr><th>Model</th><th>Printer price</th>"
            "<th>Annual service plan</th><th>Lead time</th></tr></thead><tbody><tr><td>ZD421d</td><td>$449</td><td>$59</td><td>5</td></tr>"
            "<tr><td>ZD421c</td><td>$579</td><td>$79</td><td>10</td></tr></tbody></table><dl><dt>Warranty</dt><dd>1 year</dd></dl></body></html>")

    class Page:
        def get(self, target, **kwargs):
            return FetchResponse(200, {"content-type": "text/html; charset=utf-8"}, page.encode())

    source = collect_source("c", FetchAllowance(registered_urls={"c": "https://vendor.example/zd421"}), transport=Page(), resolver=lambda host: ["93.184.216.34"])
    fused = [needle for needle in ("$579$79", "$449$59", "Warranty1 year") if needle in source.text]
    assert "ZD421c" in source.text
    assert_corrected(not fused, f"Server-rendered HTML with no whitespace between tags glues adjacent cells into prices every adviser shares: {fused}")


@finding("tests-slice-5-3")
def test_a_successful_public_search_settles_at_its_fixed_price(research_run):
    """A completed search settles at its frozen per-request price, as reported with its pricing version, so it counts in
    its own day and month only, never as unknown exposure in every later window (budget-admission-1's fix #15)."""
    from datetime import timedelta
    from decimal import Decimal
    from round_robin.database.models import Run
    from round_robin.orchestration.budget import operations_exposure
    from round_robin.research.service import execute_research, schedule_research

    with research_run.begin() as session:
        assert schedule_research(session, session.get(Run, "run_local"))
    assert execute_research("run_local", session_factory=research_run, search=SearchFixture(), transport=PageFixture(), resolver=lambda host: ["93.184.216.34"])
    with research_run() as session:
        searches = list(session.scalars(select(BudgetOperation).where(BudgetOperation.kind == "public_search")))
    statuses = [row.status for row in searches]
    assert statuses
    assert_corrected("unknown" not in statuses, f"Every successful public search is booked as permanent unknown exposure: {statuses}")
    priced = [(row.status, row.settled_usd, row.metadata_json.get("pricing_version")) for row in searches]
    assert_corrected(set(priced) == {("settled", "0.01", "synthetic_price_v1")}, f"A completed search is not settled at its frozen price and pricing version: {priced}")
    day = max(row.authorized_at for row in searches)
    own = operations_exposure(searches, now=day, period="daily")
    later = [operations_exposure(searches, now=day + timedelta(days=1), period="daily"), operations_exposure(searches, now=day + timedelta(days=40), period="monthly")]
    assert_corrected(own == Decimal("0.03") and later == [0, 0],
                     f"Settled searches must count in their own day (USD {own}) and drop out of the next day's and month's exposure: {later}")
