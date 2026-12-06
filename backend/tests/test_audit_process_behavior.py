import ast
import json
from pathlib import Path
import re

from pydantic import ValidationError
import pytest
from sqlalchemy import select

from backend.tests.audit_register import AuditBehaviorFailure, ROOT
from backend.tests.test_api import application, client, create, start
from backend.tests.test_orchestration import drain, factory, seed
from backend.tests.test_visual import visual_app
from backend.tests.test_image_provider import image_configuration
from backend.tests.test_deep_visual_routes import funded_visual_routes
from round_robin.database.models import Attempt, Run
from round_robin.database.services import canonical_hash
from round_robin.fixtures import sample_brief
from round_robin.orchestration import protocol
from round_robin.providers.simulated import SimulatedProvider
from round_robin.schemas import EventEnvelope


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="docs-eng-phases-blueprint-5")
def test_docs_eng_phases_blueprint_5(client, application):
    st = application.state.session_factory
    sparse = sample_brief().model_copy(update={"horizon_months": None}).model_dump(mode="json")

    for _ in range(3):
        result = start(client, create(client, sparse))
        assert result.status_code == 202, result.text
        drain(st)
        with st() as session:
            assert session.get(Run, result.json()["id"]).status == "awaiting_input"

    fourth = start(client, create(client, sparse))
    if fourth.status_code == 429:
        assert "quota" in fourth.text.lower()
        return
    assert fourth.status_code == 202, fourth.text
    fourth_run_id = fourth.json()["id"]
    drain(st)
    with st() as session:
        fourth_run = session.get(Run, fourth_run_id)
        sent = session.scalar(select(Attempt.id).where(Attempt.run_id == fourth_run_id))
        if sent and fourth_run.stop_reason == "awaiting_input_quota_exceeded":
            raise AuditBehaviorFailure("docs-eng-phases-blueprint-5", "The fourth waiting intake sends before quota enforcement")
        assert sent is None


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="docs-eng-phases-blueprint-10")
def test_docs_eng_phases_blueprint_10(client):
    started = start(client, create(client))
    assert started.status_code == 202, started.text
    response = client.get(f"/api/runs/{started.json()['id']}/events")
    assert response.status_code == 200, response.text
    first = response.json()["items"][0]
    assert first["event_type"] == "run.queued"
    try:
        EventEnvelope.model_validate(first)
    except ValidationError as error:
        issues = {tuple(item["loc"]) for item in error.errors()}
        if ("event_type",) in issues and ("description",) in issues:
            raise AuditBehaviorFailure("docs-eng-phases-blueprint-10", "The exported event schema rejects an ordinary queued-run event") from error
        raise


def _documented_routes(path):
    return set(re.findall(r"`(?:GET |POST |PATCH |DELETE )?(/api/[^ `?]+)`", path.read_text()))


def _route_shape(path):
    return re.sub(r"\{[^}]+\}", "{}", path)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="docs-eng-phases-blueprint-9")
def test_docs_eng_phases_blueprint_9(application):
    document = ROOT / "docs/IMPLEMENTATION_BLUEPRINT.md"
    text = document.read_text(encoding="utf-8")
    phantom = "orchestration/context.py"
    source = ROOT / "backend/src/round_robin" / phantom
    if phantom in text and not source.exists():
        raise AuditBehaviorFailure("docs-eng-phases-blueprint-9", "The blueprint assigns context ownership to a module absent from the implementation")
    assert phantom not in text or source.exists()

@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="docs-product-plans-5")
def test_docs_product_plans_5(funded_visual_routes):
    _, client, _, _, _ = funded_visual_routes
    response = client.get("/api/visual/capabilities")
    assert response.status_code == 200, response.text
    capabilities = response.json()
    blockers = (ROOT / "docs/ACCEPTANCE_BLOCKERS.md").read_text()
    assert "Visual demand" in blockers
    if capabilities["enabled"] and capabilities["paid_access_enabled"]:
        raise AuditBehaviorFailure("docs-product-plans-5", "The funded visual capability can be configured before the published demand gate passes")
    assert not capabilities["paid_access_enabled"]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="docs-product-plans-6")
def test_docs_product_plans_6():
    status = ROOT / "STATUS.md"
    blocker_text = (ROOT / "docs/ACCEPTANCE_BLOCKERS.md").read_text()
    if not status.exists() and "All 18 service/package groups exceed 95%" in blocker_text:
        raise AuditBehaviorFailure("docs-product-plans-6", "A coverage claim remains prominent without a generated status for the code under review")
    status_text = status.read_text(encoding="utf-8")
    assert re.search(r"\b[0-9a-f]{40}\b", status_text)
    assert "skipped" in status_text.lower() and "provider" in status_text.lower()


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="docs-product-plans-7")
def test_docs_product_plans_7(application):
    project_plan = ROOT / "docs/PROJECT_PLAN.md"
    documented = {_route_shape(path) for path in _documented_routes(project_plan)}
    actual = {_route_shape(path) for path in application.openapi()["paths"]}
    stale = "/api/allowances"
    if stale in documented and stale not in actual:
        raise AuditBehaviorFailure("docs-product-plans-7", "The plan directs callers to a nonexistent allowance endpoint")
    assert stale not in documented or stale in actual


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="docs-product-plans-9")
def test_docs_product_plans_9():
    readme = (ROOT / "README.md").read_text()
    owner_brief = ROOT / "docs/OWNER_BRIEF.md"
    project_plan = (ROOT / "docs/PROJECT_PLAN.md").read_text()
    if not owner_brief.exists() and len(project_plan.split()) > 8000:
        raise AuditBehaviorFailure("docs-product-plans-9", "An owner must search the long engineering plan for the meeting status and next decision")
    assert "OWNER_BRIEF.md" in readme
    assert len(owner_brief.read_text().split()) <= 1200


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="audit-history-trajectory-5")
def test_audit_history_trajectory_5():
    default_suite = ROOT / "backend/tests"
    mutation_files = [path for path in default_suite.glob("test_*.py") if "mutation" in path.stem]
    if len(mutation_files) > 100:
        raise AuditBehaviorFailure("audit-history-trajectory-5", "The default gate still collects the audit campaign's mutation-pin history")
    assert not mutation_files


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="audit-history-trajectory-7")
def test_audit_history_trajectory_7(capsys):
    from experiments.study_runner import main

    with pytest.raises(SystemExit) as help_exit:
        main(["--help"])
    assert help_exit.value.code == 0
    usage = capsys.readouterr().out
    if "--approval-file" in usage and "exploratory" not in usage.lower():
        raise AuditBehaviorFailure("audit-history-trajectory-7", "The funded study CLI offers no exploratory protocol-comparison profile")
    assert "exploratory" in usage.lower()


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="complexity-metrics-6")
def test_complexity_metrics_6(factory, monkeypatch):
    monkeypatch.setitem(protocol.POLICY, "request_bound_seconds", 45)
    run_id = seed(factory)
    deadlines = []

    class MeasureDeadline(SimulatedProvider):
        def generate(self, request):
            if request.stage == "intake":
                deadlines.append(request.timeout_seconds)
            return super().generate(request)

    drain(factory, {vendor: MeasureDeadline(vendor) for vendor in ("openai", "anthropic", "google")})
    with factory() as session:
        assert session.get(Run, run_id).status == "completed"
    (deadline,) = deadlines
    if deadline == 90:
        raise AuditBehaviorFailure("complexity-metrics-6", "A run pinned to the shorter request policy still executes at 90 seconds")
    assert deadline <= 45


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="complexity-metrics-8")
def test_complexity_metrics_8():
    valid = {"amount": "0.50"}
    assert len(canonical_hash(valid)) == 64
    try:
        digest = canonical_hash({"amount": float("nan")})
    except ValueError:
        return
    if len(digest) == 64:
        raise AuditBehaviorFailure("complexity-metrics-8", "The database canonical digest certifies a value outside the JSON transport contract")
    assert digest is None


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="complexity-metrics-12")
def test_complexity_metrics_12():
    evidence = ROOT / "docs/evidence"
    source = [*ROOT.glob("backend/src/**/*.py"), *ROOT.glob("frontend/app/**/*.ts"), *ROOT.glob("frontend/app/**/*.tsx")]
    implementation = sum(file.stat().st_size for file in source)
    retained = sum(file.stat().st_size for file in evidence.rglob("*") if file.is_file())
    assert implementation > 0
    if retained > implementation * 5:
        raise AuditBehaviorFailure("complexity-metrics-12", "The historical evidence remains many times larger than the working source tree")
    assert retained < implementation
