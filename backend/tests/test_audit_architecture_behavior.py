"""Offline reproductions of report complexity and split runtime contracts."""

import ast
import inspect
import textwrap

from pydantic import ValidationError
import pytest
from sqlalchemy import select

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_orchestration import drain, factory, seed
from backend.tests.test_provider_configuration import synthetic_configuration
from round_robin.api.preflight import run_configuration
from round_robin.configuration import Settings
from round_robin.database.models import ReportVersion, Run, Step
from round_robin.fixtures import sample_bundle
from round_robin.orchestration.reporting import build_report
from round_robin.schemas.provider_configuration import ProviderConfiguration
from round_robin.schemas.runtime import RuntimeDecisionReport


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="complexity-metrics-3")
def test_complexity_metrics_3():
    function = ast.parse(textwrap.dedent(inspect.getsource(inspect.unwrap(build_report)))).body[0]
    assert isinstance(function, ast.FunctionDef)
    # These statement decisions alone give a lower bound on C901 complexity.
    # The plan's comparison budget is 15 in the replacement packages.
    branches = sum(
        isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler))
        for statement in function.body
        for node in ast.walk(statement)
    )
    lower_bound = 1 + branches
    if lower_bound > 15:
        raise AuditBehaviorFailure(
            "complexity-metrics-3",
            f"The saved-report builder has a statement complexity of at least {lower_bound}",
        )


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="complexity-metrics-7")
def test_complexity_metrics_7(factory):
    operator_config = synthetic_configuration()
    assert ProviderConfiguration.model_validate(operator_config)
    moderators = {"intake": "anthropic"}
    try:
        validated = ProviderConfiguration.model_validate({**operator_config, "moderators": moderators})
    except ValidationError as error:
        issues = {(tuple(item["loc"]), item["type"]) for item in error.errors()}
        assert issues == {(("moderators",), "extra_forbidden")}
        accepted_by_schema = False
    else:
        accepted_by_schema = validated.model_dump().get("moderators") == moderators

    baseline = run_configuration(Settings(), "simulated")
    control = seed(factory, suffix="configuration_control", config=baseline)
    modified = seed(factory, suffix="configuration_phantom", config=baseline)
    with factory() as session, session.begin():
        run = session.get(Run, modified)
        run.configuration = {**run.configuration, "moderators": moderators}
    drain(factory)
    with factory() as session:
        controls = list(session.scalars(select(Step).where(Step.run_id == control, Step.stage == "intake")))
        observed = list(session.scalars(select(Step).where(Step.run_id == modified, Step.stage == "intake")))
    assert len(controls) == len(observed) == 1
    assert controls[0].status == observed[0].status == "succeeded"
    assert controls[0].provider == "openai"
    if not accepted_by_schema and observed[0].provider == "anthropic":
        raise AuditBehaviorFailure(
            "complexity-metrics-7",
            "An untyped saved configuration key changes the intake provider despite rejection by the operator schema",
        )
    assert accepted_by_schema or observed[0].provider == controls[0].provider


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="complexity-metrics-11")
def test_complexity_metrics_11(factory):
    bundle = sample_bundle()
    scenario = bundle.scenarios[0]
    sample_roles = {item.provider: item.role for item in bundle.contributions if item.stage == "proposal"}
    assert set(sample_roles) == {"openai", "anthropic", "google"}

    run_id = seed(factory, brief=scenario.brief)
    drain(factory)
    with factory() as session:
        saved = session.scalar(
            select(ReportVersion).where(ReportVersion.run_id == run_id).order_by(ReportVersion.version.desc())
        )
        proposals = list(session.scalars(select(Step).where(Step.run_id == run_id, Step.stage == "proposal")))
    assert saved is not None
    report = RuntimeDecisionReport.model_validate(saved.content)
    runtime_roles = {item.provider: item.role for item in report.coverage if item.role == "proposal"}
    assert set(runtime_roles) == set(sample_roles)
    assert {step.provider for step in proposals if step.status == "succeeded"} == set(sample_roles)

    if len(set(sample_roles.values())) == 3 and set(runtime_roles.values()) == {"proposal"}:
        raise AuditBehaviorFailure(
            "complexity-metrics-11",
            "The sample advertises three distinct adviser roles while the same brief uses generic proposals in the runtime report",
        )
    assert sample_roles == runtime_roles
