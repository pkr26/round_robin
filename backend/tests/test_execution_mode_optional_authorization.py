"""Real authorization paths and legacy simulations under process-mode changes."""
import json
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import pytest
import round_robin.orchestration.configuration as configuration_module
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import Attempt, Base, BudgetOperation, Run, Step
from round_robin.database.visual_models import DesignOperation, DesignSession
from round_robin.fixtures import sample_brief
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.research.service import execute_research
from round_robin.schemas.briefs import DraftBrief
from round_robin.worker.tasks import execute_step
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from backend.tests.test_image_provider import (
    image_configuration as image_configuration,  # noqa: PLC0414
)
from backend.tests.test_orchestration import seed
from backend.tests.test_research_context_policy import (
    _OfflineSearch,
    _operator_configuration,
    _seed_research_run,
)


@pytest.fixture
def database(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'mode-authority.sqlite'}")
    Base.metadata.create_all(engine)
    try:
        yield sessionmaker(engine, expire_on_commit=False, info={
            "artifact_directory": tmp_path / "artifacts",
            "durability_control_directory": tmp_path / "durability",
        })
    finally:
        engine.dispose()


@pytest.mark.parametrize("process_mode", ["simulated", "live"])
def test_visual_early_verifier_branch_cannot_bypass_process_mode(database, image_configuration, tmp_path, monkeypatch, process_mode):
    # Import the existing optional worker only under isolated synthetic namespaces.
    monkeypatch.setenv("ROUND_ROBIN_BROKER_URL", "redis://127.0.0.1:56379/0")
    monkeypatch.setenv("ROUND_ROBIN_IMAGE_BROKER_URL", "redis://127.0.0.1:56379/1")
    from round_robin.worker.image_tasks import execute_image_operation

    from backend.tests.test_image_worker import FakeImageAdapter, seed_image
    design_id, operation_id = seed_image(database, image_configuration)
    adapter = FakeImageAdapter("openai", image_configuration, database)
    monkeypatch.setattr(configuration_module, "settings", replace(Settings(), execution_mode=process_mode))
    result = execute_image_operation(operation_id, session_factory=database,
                                    provider_registry={"openai": adapter}, artifact_directory=tmp_path / "artifacts")
    with database() as session:
        design = session.get(DesignSession, design_id)
        if process_mode == "simulated":
            assert result["status"] == "blocked"
            assert adapter.calls == 0
            assert session.scalar(select(BudgetOperation.id)) is None
            assert design.state["paid_admitted"] is False and design.state["request_count"] == 0
            assert session.get(DesignOperation, operation_id).payload["status"] == "blocked"
        else:
            assert result["status"] == "persisted" and adapter.calls == 1
            operation = session.get(BudgetOperation, operation_id)
            assert operation.status == "unknown" and Decimal(operation.reserved_usd) == Decimal("0.40")
            assert design.state["request_count"] == 1


@pytest.mark.parametrize("process_mode", ["simulated", "live"])
def test_public_search_authorization_requires_live_process(database, tmp_path, monkeypatch, process_mode):
    path = tmp_path / "operator.json"
    path.write_text(json.dumps(_operator_configuration()))
    live = Settings(provider_config_file=path, paid_access_enabled=True, execution_mode="live",
                    artifact_directory=tmp_path / "artifacts", durability_control_directory=tmp_path / "durability")
    monkeypatch.setattr(configuration_module, "settings", live)
    configuration = run_configuration(live, "live")
    brief = sample_brief().model_dump(mode="json")
    brief["public_research_terms"] = [{"id": "term_public", "text": "supplier installation schedule"}]
    run_id = _seed_research_run(database, configuration, DraftBrief.model_validate(brief), live.deployment_epoch)
    runtime = SimpleNamespace(factory=database, run_id=run_id)
    search = _OfflineSearch(runtime)
    monkeypatch.setattr(configuration_module, "settings", replace(live, execution_mode=process_mode))
    execute_research(run_id, session_factory=database, search=search)
    with database() as session:
        operations = list(session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id, BudgetOperation.kind == "public_search")))
        if process_mode == "simulated":
            assert search.calls == [] and operations == []
        else:
            assert search.calls and len(operations) == len(search.calls)
            assert all(operation.status == "settled" for operation in operations)


@pytest.mark.parametrize("process_mode", ["simulated", "live"])
@pytest.mark.parametrize("saved_mode", ["simulated", "missing_legacy"])
def test_simulated_or_legacy_missing_mode_stays_zero_cost(database, monkeypatch, process_mode, saved_mode):
    run_id = seed(database)
    if saved_mode == "missing_legacy":
        with database.begin() as session:
            run = session.get(Run, run_id)
            configuration = dict(run.configuration)
            configuration.pop("mode", None)
            run.configuration = configuration
    monkeypatch.setattr(configuration_module, "settings", replace(Settings(), execution_mode=process_mode, paid_access_enabled=True))
    with database.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
        step_id = session.scalar(select(Step.id).where(Step.run_id == run_id))
    assert execute_step(step_id, session_factory=database)["status"] == "persisted"
    with database() as session:
        attempt = session.scalar(select(Attempt).where(Attempt.run_id == run_id))
        assert attempt.configuration["mode"] == "simulated"
        assert all(Decimal(row.reserved_usd) == 0 and Decimal(row.settled_usd or "0") == 0
                   for row in session.scalars(select(BudgetOperation).where(BudgetOperation.run_id == run_id)))
