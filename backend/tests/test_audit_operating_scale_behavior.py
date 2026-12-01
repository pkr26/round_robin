"""Offline scale, review quality and runtime measurement checks."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import threading

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import application, client, create, start
from backend.tests.test_exhaustive_runtime_correction import CorrectingProvider
from backend.tests.test_image_worker import image_configuration, seed_image
from backend.tests.test_orchestration import drain, factory, seed
from backend.tests.test_release_evaluation import manifest, result
from backend.tests.test_runtime_regressions import live_app, start_live
from backend.tests.test_study_runner import funded_study, mock_registry
from experiments.journal import Journal
from experiments.release import summarize, validate_manifest
from experiments.study_runner import FundedStudyRunner
from round_robin.database.models import Attempt, Run, Step
from round_robin.database.visual_models import DesignOperation
from round_robin.dispatcher import service
from round_robin.operations import artifact_lifecycle, maintenance
from round_robin.orchestration import configuration
from round_robin.orchestration.admission import lock_work_run
from round_robin.orchestration.controller import advance_run
from round_robin.providers.base import OutputConstraint, validate_output
from round_robin.providers.simulated import SimulatedProvider
from round_robin.schemas.contributions import ObjectionResponse
from round_robin.worker.tasks import execute_step


VENDORS = ("openai", "anthropic", "google")


def _ready_step(factory, run_id, stage):
    with factory.begin() as session:
        advance_run(session, lock_work_run(session, run_id))
        return session.scalars(select(Step.id).where(
            Step.run_id == run_id, Step.stage == stage, Step.status == "pending",
        ).order_by(Step.id)).first()


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="persistence-schema-4")
def test_persistence_schema_4(application, monkeypatch):
    factory = application.state.session_factory
    engine = application.state.engine
    directory = application.state.settings.artifact_directory
    entered = threading.Event()
    original_hold = maintenance.hold_artifact_lifecycle
    observed = []

    def track_file_lock(session, path):
        entered.set()
        return original_hold(session, path)

    monkeypatch.setattr(maintenance, "hold_artifact_lifecycle", track_file_lock)

    def policy_write():
        with engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA busy_timeout = 100")
            try:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                conn.exec_driver_sql("UPDATE policy_buckets SET version = version + 1 WHERE key = 'deployment'")
                conn.commit()
            except OperationalError as error:
                conn.rollback()
                assert "database is locked" in str(error)
                return False
            return True

    assert policy_write()
    with ThreadPoolExecutor(max_workers=1) as worker:
        with artifact_lifecycle.artifact_lifecycle(directory):
            sweeping = worker.submit(maintenance.maintenance, factory, directory)
            assert entered.wait(timeout=5)
            assert not sweeping.done()
            observed.append(policy_write())
        result = sweeping.result(timeout=5)
    assert result["provider_requests"] == 0
    assert policy_write(), "The controller must resume writing when the synthetic storage lock is released"
    if observed == [False]:
        raise AuditBehaviorFailure(
            "persistence-schema-4", "Waiting on an artifact lock blocked an unrelated deployment policy write",
        )
    assert observed == [True]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="concurrency-durability-8")
def test_concurrency_durability_8(factory, image_configuration):
    design_id, example_id = seed_image(factory, image_configuration)
    run_id = seed(factory)
    step_id = _ready_step(factory, run_id, "intake")
    assert step_id
    additions = [f"image_history_{index}" for index in range(31)]
    with factory.begin() as session:
        sample = session.get(DesignOperation, example_id)
        sample.payload = {**sample.payload, "status": "completed"}
        session.add_all([
            DesignOperation(id=identity, session_id=design_id, provider="openai", payload=sample.payload)
            for identity in additions
        ])

    visited = set()

    def count_loaded(session, row):
        if isinstance(row, DesignOperation):
            visited.add(row.id)

    adapter = SimulatedProvider("openai")
    event.listen(factory, "loaded_as_persistent", count_loaded)
    try:
        execution = execute_step(step_id, session_factory=factory, adapter_registry={"openai": adapter})
    finally:
        event.remove(factory, "loaded_as_persistent", count_loaded)
    assert execution["status"] == "persisted" and adapter.calls == 1
    if set(additions) <= visited:
        raise AuditBehaviorFailure(
            "concurrency-durability-8", "Authorizing one text step loaded every completed operation from unrelated visual history",
        )
    assert not set(additions) & visited


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="worker-dispatch-6")
def test_worker_dispatch_6(tmp_path, monkeypatch):
    app, _ = live_app(tmp_path, monkeypatch)
    factory = app.state.session_factory
    try:
        with TestClient(app) as client:
            runs = [start_live(client)[1] for _ in range(3)]
        service.reconcile_once(session_factory=factory)
        with factory() as session:
            waiting = {run for run in runs if session.get(Run, run).status == "queued"}
            assert len(waiting) == 2
            versions = {run: session.get(Run, run).version for run in waiting}

        verify = configuration.verify_frozen_configuration
        verified = []

        def observe(run, **kwargs):
            if run.id in waiting:
                verified.append(run.id)
            return verify(run, **kwargs)

        monkeypatch.setattr(configuration, "verify_frozen_configuration", observe)
        for _ in range(3):
            service.reconcile_once(session_factory=factory)
        with factory() as session:
            assert all(session.get(Run, run).status == "queued" and session.get(Run, run).version == versions[run]
                       for run in waiting)
            assert session.scalar(select(Attempt.id)) is None
        if all(verified.count(run) == 3 for run in waiting):
            raise AuditBehaviorFailure(
                "worker-dispatch-6", "Every unchanged waiting meeting was fully revalidated on each dispatcher tick",
            )
        assert all(verified.count(run) <= 1 for run in waiting)
    finally:
        app.state.engine.dispose()


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="prior-audit-recheck-b-4")
def test_prior_audit_recheck_b_4(factory, funded_study, monkeypatch):
    run_id = seed(factory)
    runtime = {name: CorrectingProvider(name) for name in VENDORS}
    drain(factory, runtime)
    product_audits = [request for adapter in runtime.values() for request in adapter.requests if request.stage == "audit"]
    assert len(product_audits) == 2
    assert not any(peer["stage"] == "audit" for peer in product_audits[1].peer_outputs)

    _, (approval, manifest, config) = funded_study
    study, requests = mock_registry(config)
    audit_count = 0

    def observe(generate, request):
        nonlocal audit_count
        result = generate(request)
        output = result.output
        if request.stage == "audit":
            audit_count += 1
            if audit_count == 1:
                output = output.model_copy(update={
                    "audit_passed": False, "critical_defects": ["The supplier schedule lacks supporting evidence."],
                })
        if request.open_objections and request.stage in {"synthesis", "audit"}:
            output = output.model_copy(update={"objection_responses": [ObjectionResponse(
                objection_id=issue["id"], disposition="resolved" if request.stage == "audit" else "answered",
                response="The updated schedule addresses the stated condition.", reference_ids=[request.evidence[0]["id"]],
            ) for issue in request.open_objections]})
        return replace(result, output=validate_output(output, request), raw_text=output.model_dump_json())

    def wrap(generate):
        return lambda request: observe(generate, request)

    for adapter in study.values():
        monkeypatch.setattr(adapter, "generate", wrap(adapter.generate))

    with Journal(approval.journal_directory, mode="explicit_live_study") as journal:
        runner = FundedStudyRunner(journal, approval, manifest, config, provider_registry=study, sleeper=lambda _: None)
        trial = next(item for item in runner.plan if item.primary and item.workflow == "independent_review")
        outcome = runner.execute_trial(trial)
    audits = [entry["packet"] for entry in requests if entry["packet"]["stage"] == "audit"]
    assert audit_count == 2 and len(audits) == 2
    assert outcome["status"] == "completed"
    assert not any(peer["stage"] == "audit" for peer in audits[0]["peer_outputs"])
    if any(peer["stage"] == "audit" for peer in audits[1]["peer_outputs"]):
        raise AuditBehaviorFailure(
            "prior-audit-recheck-b-4", "The study's second reviewer saw the first review, unlike the product reviewer",
        )
    assert not any(peer["stage"] == "audit" for peer in audits[1]["peer_outputs"])


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="prior-audit-recheck-b-5")
def test_prior_audit_recheck_b_5():
    frozen = manifest()
    digest = validate_manifest(frozen)
    entries = [result(task, digest) for task in frozen["tasks"]]
    assert len(entries) == 48 and len({entry["output_hash"] for entry in entries}) == 1
    assert all(len(entry["original_grades"]) == 1 for entry in entries)
    try:
        report = summarize(frozen, entries)
    except ValueError as error:
        assert "grade" in str(error).lower() or "output" in str(error).lower()
        return
    assert report["phase_5_passed"] is False
    if report["numerical_usefulness_target"] and report["useful_primary_tasks"] == len(entries):
        raise AuditBehaviorFailure(
            "prior-audit-recheck-b-5", "A single placeholder output with sparse grades reached the numerical usefulness gate",
        )
    assert report["numerical_usefulness_target"] is False
    assert report["useful_primary_tasks"] == 0


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="prior-audit-recheck-b-10")
def test_prior_audit_recheck_b_10(tmp_path, monkeypatch):
    app, config = live_app(tmp_path, monkeypatch)
    factory = app.state.session_factory
    marker = "The synthetic proposal reports an unresolved calibration delivery condition"
    registry, wire_requests = mock_registry(config)

    def qualifying(generate, request):
        result = generate(request)
        if request.stage != "proposal":
            return result
        rule = request.brief["hard_requirements"][0]
        output = result.output.model_copy(update={"summary": marker, "constraints": [OutputConstraint.model_validate({
            "option_id": request.brief["options"][0]["id"], "requirement_id": rule["id"], "result": "unknown",
            "reason": "The latest confirmed delivery date is missing.", "basis_refs": [request.evidence[0]["id"]],
        })]})
        # This fixture still uses the real output validation.
        modified = type(output).model_validate(output.model_dump(mode="json"))
        return replace(result, output=validate_output(modified, request), raw_text=modified.model_dump_json())

    def wrap(generate):
        return lambda request: qualifying(generate, request)

    for adapter in registry.values():
        monkeypatch.setattr(adapter, "generate", wrap(adapter.generate))
    try:
        with TestClient(app) as client:
            _, run_id = start_live(client)
            intake = _ready_step(factory, run_id, "intake")
            assert execute_step(intake, session_factory=factory, adapter_registry=registry)["status"] == "persisted"
            before = client.get(f"/api/runs/{run_id}/measurements")
            assert before.status_code == 200 and before.json()["first_useful_active_seconds"] is None
            proposal = _ready_step(factory, run_id, "proposal")
            assert execute_step(proposal, session_factory=factory, adapter_registry=registry)["status"] == "persisted"
            measurements = client.get(f"/api/runs/{run_id}/measurements")
            workspace = client.get(f"/api/runs/{run_id}/snapshot")
            timeline = client.get(f"/api/runs/{run_id}/messages")
            assert measurements.status_code == workspace.status_code == timeline.status_code == 200
            assert {item["packet"]["stage"] for item in wire_requests} == {"intake", "proposal"}
            assert marker in timeline.text and workspace.json()["report"] is None
            if measurements.json()["first_useful_active_seconds"] is not None and marker not in workspace.text:
                raise AuditBehaviorFailure(
                    "prior-audit-recheck-b-10", "The useful-content clock stopped at a memo absent from the live workspace response",
                )
            assert measurements.json()["first_useful_active_seconds"] is None or marker in workspace.text
    finally:
        app.state.engine.dispose()
