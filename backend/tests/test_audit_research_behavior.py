from datetime import timedelta
from decimal import Decimal
import errno
import json
import re
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_orchestration import factory, seed
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import BudgetOperation, Outbox, Run, utcnow
from round_robin.database.services import lock_policies
from round_robin.dispatcher.service import dispatch_once, reconcile_once
from round_robin.fixtures import sample_brief
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run, prepare_evidence, validated_evidence
from round_robin.orchestration.reporting import build_report
from round_robin.research.fetcher import (
    FetchAllowance, FetchRejected, FetchResponse, FetchUnavailable, collect_source, exact_passages, validate_target,
)
from round_robin.research.queries import PublicScope
from round_robin.research.search import BraveSearch, SearchHit
from round_robin.research.service import execute_research, query_plan, research_seconds_available
from round_robin.schemas.briefs import DraftBrief


ORIGIN = "https://supplier.example"


def _public(_hostname):
    return ["93.184.216.34"]


class Pages:
    def __init__(self, response):
        self.response = response
        self.requests = []

    def get(self, target, **kwargs):
        self.requests.append(target)
        return self.response


def _source(body: bytes, content_type: str):
    allowance = FetchAllowance(registered_urls={"candidate_supplier": f"{ORIGIN}/pricing"})
    pages = Pages(FetchResponse(200, {"content-type": content_type}, body))
    return collect_source("candidate_supplier", allowance, transport=pages, resolver=_public)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="research-retrieval-1")
def test_research_retrieval_1():
    cells = "<tr><th>Annual plan</th><td>$579</td><td>$79</td><td>10 licences</td></tr>"
    pretty = re.sub(r"><", ">\n<", cells)
    assert "$579$79" not in _source(pretty.encode(), "text/html").text
    reports = []
    for kind in ("text/html", "application/xhtml+xml"):
        markup = f'<html xmlns="http://www.w3.org/1999/xhtml"><body><table>{cells}</table></body></html>'
        retrieved = _source(markup.encode(), kind)
        assert "".join(item["text"] for item in exact_passages(retrieved)) == retrieved.text
        reports.append(retrieved.text)
    if any("$579$7910 licences" in report for report in reports):
        raise AuditBehaviorFailure("research-retrieval-1", "Adjacent table cells fused separate prices and quantities in saved evidence")
    for report in reports:
        assert re.search(r"\$579[\s|]+\$79[\s|]+10 licences", report)


@pytest.fixture
def researching(factory, monkeypatch):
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
    identity = seed(factory, brief=DraftBrief.model_validate(brief), config=config)
    with factory.begin() as session:
        for policy in lock_policies(session, "owner_test"):
            policy.spending_locked = False
            policy.limit_usd = "10"
            policy.metadata_json = {**policy.metadata_json, "daily_usd": "10", "monthly_usd": "50"}
        run = lock_work_run(session, identity)
        run.stage = "proposals"
        prepare_evidence(session, run)
        advance_run(session, run)
        assert run.status == "running" and run.configuration["research_state"] == "pending"
    return factory, identity


@pytest.mark.audit_case("research-retrieval-2")
def test_research_retrieval_2(researching):
    factory, identity = researching
    first = []
    dispatch_once(session_factory=factory, sender=lambda kind, arg: first.append((kind, arg)))
    assert ("research", identity) in first
    with factory.begin() as session:
        row = session.scalar(select(Outbox).where(Outbox.run_id == identity, Outbox.kind == "research"))
        assert row.status == "published"
        row.published_at = utcnow() - timedelta(seconds=60)
    reconcile_once(session_factory=factory)
    resends = []
    dispatch_once(session_factory=factory, sender=lambda kind, arg: resends.append((kind, arg)))
    with factory() as session:
        run = session.get(Run, identity)
        state = run.configuration["research_state"]
        if (("research", identity) not in resends and state == "pending"
                and not run.configuration.get("research_lease_id") and research_seconds_available(run) > 0):
            row = session.scalar(select(Outbox).where(Outbox.run_id == identity, Outbox.kind == "research"))
            assert row.status == "done"
            raise AuditBehaviorFailure("research-retrieval-2", "An unpublished-to-worker research task was neither retried nor settled")
    assert ("research", identity) in resends or state == "done"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="research-retrieval-3")
def test_research_retrieval_3():
    with pytest.raises(FetchRejected, match="Secret-bearing"):
        validate_target(f"{ORIGIN}/pricing?api_key=synthetic", _public)
    normalized = validate_target(f"{ORIGIN}/task-management", _public)
    assert normalized.request_target == "/task-management"
    term = "task-management-software-pricing"
    transport = Pages(FetchResponse(200, {}, json.dumps({"web": {"results": [{
        "title": "Public prices", "url": f"{ORIGIN}/pricing",
    }]}}).encode()))
    search = BraveSearch(api_key="synthetic", transport=transport, resolver=_public)
    try:
        result = search.search(term)
    except FetchRejected as error:
        assert not transport.requests
        if str(error) == "Credential-like URL content is forbidden":
            raise AuditBehaviorFailure("research-retrieval-3", "A normal approved topic was wrongly treated as a credential") from error
        raise
    assert [item.url for item in result] == [f"{ORIGIN}/pricing"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="research-retrieval-4")
def test_research_retrieval_4(researching):
    factory, identity = researching
    transport = Pages(FetchResponse(200, {}, b'{"web":{"results":[]}}'))
    missing_key = BraveSearch(api_key="", transport=transport, resolver=_public)
    execute_research(identity, session_factory=factory, search=missing_key, transport=transport, resolver=_public)
    assert not transport.requests
    with factory() as session:
        run = session.get(Run, identity)
        assert run.configuration["research_state"] == "done"
        summary = run.configuration["research_summary"]
        operations = list(session.scalars(select(BudgetOperation).where(
            BudgetOperation.run_id == identity, BudgetOperation.kind == "public_search",
        )))
        if operations and all(item.status == "reserved" for item in operations) and summary["queries"] == len(operations):
            raise AuditBehaviorFailure("research-retrieval-4", "Searches refused before transport left permanent unsettled reservations")
        assert summary["queries"] == 0
        assert all(item.status in {"released", "settled"} and Decimal(item.settled_usd or "0") == 0 for item in operations)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="research-retrieval-5")
def test_research_retrieval_5():
    term_text = "desktop label printer preventative maintenance supplier installer service pricing"
    terms = tuple((f"term_{n}", f"Offer {n}: {term_text}") for n in range(6))
    scope = PublicScope(terms=terms, region="Phoenix")
    result = query_plan(scope)
    assert set().union(*(set(entry["term_ids"]) for entry in result)) == {identity for identity, _ in terms}
    assert len(result) <= 6
    oversized = [item["query"] for item in result if len(item["query"]) > 400 or len(item["query"].split()) > 50]
    if oversized and all(len(query) <= 600 and len(query.split()) <= 75 for query in oversized):
        raise AuditBehaviorFailure("research-retrieval-5", "The query plan exceeded the search service's request envelope")
    assert not oversized


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="research-retrieval-6")
def test_research_retrieval_6(monkeypatch):
    from round_robin.research import fetcher

    v4, v6 = "93.184.216.34", "2606:4700:4700::1111"
    connections = []

    class IPv4Reached(RuntimeError):
        pass

    def connect(address, **kwargs):
        connections.append(address)
        if address == (v6, 443):
            raise OSError(errno.ENETUNREACH, "Synthetic IPv6 routing unavailable")
        assert address == (v4, 443)
        raise IPv4Reached

    with monkeypatch.context() as isolated:
        isolated.setattr(fetcher.socket, "create_connection", connect)
        allowance = FetchAllowance(registered_urls={"supplier": f"{ORIGIN}/pricing"})
        try:
            collect_source("supplier", allowance, resolver=lambda host: [v4, v6])
        except FetchUnavailable as error:
            if connections == [(v6, 443)] and isinstance(error.__cause__, OSError) and error.__cause__.errno == errno.ENETUNREACH:
                raise AuditBehaviorFailure("research-retrieval-6", "A dual-stack supplier page failed without attempting the usable address") from error
            raise
        except IPv4Reached:
            assert (v4, 443) in connections
        else:
            pytest.fail("The synthetic IPv4 connection boundary was never reached")


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="research-retrieval-7")
def test_research_retrieval_7():
    page = "<p>Café service plan €120 per year.</p>"
    assert "Café" in _source(page.encode("utf-8"), "text/html; charset=utf-8").text
    try:
        merchant = _source(page.encode("cp1252"), "text/html; charset=windows-1252")
    except FetchRejected as error:
        if str(error) == "Source is not UTF-8 text":
            raise AuditBehaviorFailure("research-retrieval-7", "A declared and safely decodable supplier page was discarded") from error
        raise
    assert "Café service plan €120 per year." in merchant.text


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="research-retrieval-8")
def test_research_retrieval_8(researching):
    factory, identity = researching
    supplier_quote = b"Retail offer: label printer installation is not included."

    class Search:
        def search(self, query, **kwargs):
            return [SearchHit("Supplier", f"{ORIGIN}/installation")]

    transport = Pages(FetchResponse(200, {"content-type": "text/plain"}, supplier_quote))
    assert execute_research(identity, session_factory=factory, search=Search(), transport=transport, resolver=_public)
    with factory() as session:
        run = session.get(Run, identity)
        evidence = validated_evidence(session, run)
        fetched, = [item for item in evidence if item["origin"] == "retrieved"]
        assert fetched["text"] == supplier_quote.decode()
        now = utcnow()
        base = {
            "recommendation_option_id": "option_a", "summary": "Consider the supplier offer within stated limits.",
            "critical_defects": [], "dissent": [], "audit_passed": True, "constraints": [],
        }

        def publish(verdicts):
            pairs = [("proposal", "openai"), ("proposal", "google"), ("synthesis", "openai"), ("audit", "anthropic")]
            steps = [
                SimpleNamespace(id=f"step_{n}", stage=stage, provider=provider, status="succeeded", error_code=None,
                                result_json={"output": {**base, "constraints": verdicts if stage == "synthesis" else []}})
                for n, (stage, provider) in enumerate(pairs)
            ]
            return build_report(
                run, steps, status="completed", stop_reason="protocol_complete", report_id="report_retrieved", version=1,
                usage={"simulated": False, "status": "reported", "actual_cost": "0", "conservative_exposure_usd": "0",
                       "unknown_operation_ids": [], "request_count": len(steps)}, evidence=evidence, published_at=now,
            )

        before = publish([])
        assert before["recommendation"]["option_id"] == "option_a"
        reported = publish([{
            "option_id": "option_a", "requirement_id": "requirement_goal", "result": "fail",
            "reason": "The supplier's installation omission does not establish the project goal.", "basis_refs": [fetched["id"]],
        }])
    if fetched["verification_status"] == "not_checked" and reported["recommendation"] is None:
        verdict = next(item for item in reported["comparison"][0]["constraint_results"] if item["requirement_id"] == "requirement_goal")
        assert verdict["result"] == "fail" and verdict["basis_refs"] == [fetched["id"]]
        raise AuditBehaviorFailure("research-retrieval-8", "An unchecked retrieved passage disqualified a supplier without an evidence review")
    assert fetched["verification_status"] != "not_checked" or reported["recommendation"]["option_id"] == "option_a"


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="research-retrieval-10")
def test_research_retrieval_10():
    with pytest.raises(FetchRejected):
        validate_target(f"{ORIGIN}/pricing", resolver=lambda host: ["::1"])
    try:
        target = validate_target(f"{ORIGIN}/pricing", resolver=lambda host: ["fec0::1"])
    except FetchRejected:
        return
    if target.address == "fec0::1":
        raise AuditBehaviorFailure("research-retrieval-10", "A deprecated site-local address was classified as public")
    pytest.fail("An inadmissible DNS answer returned a fetch target")


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="research-retrieval-11")
def test_research_retrieval_11():
    names = []

    def resolve(hostname):
        names.append(hostname)
        return _public(hostname)

    try:
        target = validate_target("https://straße.supplier.example/preise", resolver=resolve)
    except FetchRejected:
        assert not names
        return
    if target.hostname == "strasse.supplier.example" and names == [target.hostname]:
        raise AuditBehaviorFailure("research-retrieval-11", "Canonicalization resolved a different supplier domain from the registered link")
    assert names == ["xn--strae-oqa.supplier.example"]
    assert target.url == "https://xn--strae-oqa.supplier.example/preise"
