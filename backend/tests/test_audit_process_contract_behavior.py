"""Behavioral checks for named audit coverage and shipped operator promises."""

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import sys

from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest

from backend.tests import test_orchestration as existing_orchestration
from backend.tests import test_runner as existing_runner
from backend.tests import test_runtime_report as existing_report
from backend.tests import test_visual as existing_visual
from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_api import application, client, create
from backend.tests.test_audit_backup_behavior import _backup
from backend.tests.test_orchestration import factory
from backend.tests.test_runtime_report import runtime_body
from experiments import runner
from round_robin import ops
from round_robin.app import create_app
from round_robin.operations import durability, recovery
from round_robin.orchestration import policies
from round_robin.providers import images
from round_robin.providers.base import ProviderFailure
from scripts import scenario_summary


ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tests-slice-4-4")
def test_tests_slice_4_4(factory, monkeypatch):
    original = existing_orchestration.authorize_operation
    exercised = []

    def record(session, run, operation_id, kind, amount, **kwargs):
        exercised.append((operation_id, kwargs.get("finish_role")))
        return original(session, run, operation_id, kind, amount, **kwargs)

    monkeypatch.setattr(existing_orchestration, "authorize_operation", record)
    existing_orchestration.test_aggregate_unknown_carry_and_finish_pool_conversion(factory, monkeypatch)
    assert exercised
    if all(role is None for _, role in exercised) and any(identity == "cost_unknown" for identity, _ in exercised):
        raise AuditBehaviorFailure(
            "tests-slice-4-4", "The named finish-pool conversion test never authorized a finishing role",
        )
    assert any(role in {"synthesis", "audit"} for _, role in exercised)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tests-slice-6-5")
def test_tests_slice_6_5(runtime_body, monkeypatch):
    original = existing_report.RuntimeDecisionReport
    rejections = []

    class ObserveValidation:
        @staticmethod
        def model_validate(*args, **kwargs):
            try:
                return original.model_validate(*args, **kwargs)
            except ValidationError as error:
                rejections.append(tuple(detail["msg"] for detail in error.errors()))
                raise

    assert original.model_validate(runtime_body).simulated
    monkeypatch.setattr(existing_report, "RuntimeDecisionReport", ObserveValidation)
    mutations = ("simulated_ready", "missing_audit", "negative_audit", "critical_defect", "missing_requirement")
    for mutation in mutations:
        existing_report.test_runtime_cannot_publish_ready_from_missing_or_failed_review(runtime_body, mutation)
    assert len(rejections) == len(mutations)
    if all(messages == ("Value error, Published readiness does not match the authoritative reducer",)
           for messages in rejections):
        raise AuditBehaviorFailure(
            "tests-slice-6-5", "Every named readiness rejection also failed on the same invalid simulated baseline",
        )
    assert len(set(rejections)) > 1


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tests-slice-6-6")
def test_tests_slice_6_6(monkeypatch):
    actual = images.load_image_configuration
    calls = []

    def observe(*args, **kwargs):
        calls.append(True)
        return actual(*args, **kwargs)

    monkeypatch.setattr(images, "load_image_configuration", observe)
    existing_visual.test_image_worker_is_isolated_and_live_gateway_remains_closed()
    if not calls:
        raise AuditBehaviorFailure(
            "tests-slice-6-6", "The named live-image funding gate regression never checked the active configuration gate",
        )
    assert calls


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tests-slice-6-8")
def test_tests_slice_6_8(tmp_path, monkeypatch):
    production_codes = {runner.main.__code__}
    followed = []

    def track(frame, name, _):
        if name == "call" and frame.f_code in production_codes:
            followed.append(frame.f_code.co_name)

    previous = sys.getprofile()
    sys.setprofile(track)
    try:
        existing_runner.test_failed_durability_acknowledgment_prevents_adapter_send(tmp_path, monkeypatch)
    finally:
        sys.setprofile(previous)
    if not followed:
        raise AuditBehaviorFailure(
            "tests-slice-6-8", "The durability regression passed without invoking the runner's executable send path",
        )
    assert "main" in followed


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="docs-eng-failure-ops-4")
def test_docs_eng_failure_ops_4(application, client, tmp_path, capsys, monkeypatch):
    original = create(client)
    directory = tmp_path / "snapshot"
    assert _backup(application, directory)["status"] == "backup_saved"
    source_settings = application.state.settings
    target_directory = tmp_path / "restored_assets"
    target_url = f"sqlite:///{tmp_path / 'ops_restore_test.sqlite'}"
    manifest = source_settings.artifact_directory.parent / "deletion-manifest.jsonl"
    result = recovery.restore_verify(directory, target_url, target_directory, manifest)
    assert result["status"] == "restored_quarantined" and result["provider_requests"] == 0
    settings = replace(source_settings, database_url=target_url, artifact_directory=target_directory)
    restored = create_app(settings=settings)
    monkeypatch.setattr(ops, "Settings", lambda: settings)

    with TestClient(restored) as browser:
        blocked = browser.get(f"/api/meetings/{original['id']}")
        assert blocked.status_code == 503 and blocked.json()["error"]["code"] == "restore_quarantine"
        assert ops.main(["drain", "--off"]) == 0
        capsys.readouterr()
        with pytest.raises(ValueError, match="restoration quarantine"):
            durability.storage_check(restored.state.session_factory, target_directory, clear=True)
        with pytest.raises(SystemExit) as help_exit:
            ops.main(["--help"])
        options = capsys.readouterr().out
        assert help_exit.value.code == 0 and "restore-verify" in options
        if "restore-activate" not in options and browser.get(f"/api/meetings/{original['id']}").status_code == 503:
            raise AuditBehaviorFailure(
                "docs-eng-failure-ops-4", "A verified restore remains quarantined without an operator activation command",
            )
    assert "restore-activate" in options


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="docs-eng-failure-ops-9")
def test_docs_eng_failure_ops_9():
    inventory = scenario_summary.check_manifest()
    scenarios = {row["scenario_id"]: row for row in inventory["scenarios"]}
    verified = scenarios["EVD-07"]
    assert verified["expected_invariants"]
    if verified["status"] == "pending" and not verified["test_paths"]:
        raise AuditBehaviorFailure(
            "docs-eng-failure-ops-9", "The published scenario inventory has no runnable assertion for shared false evidence",
        )
    assert any("evd_07" in selector.lower() or "evd-07" in selector.lower()
               for selector in verified["test_paths"])


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="docs-eng-failure-ops-10")
def test_docs_eng_failure_ops_10(monkeypatch):
    doc = (ROOT / "docs/FAILURE_HANDLING.md").read_text(encoding="utf-8")
    row = next(line for line in doc.splitlines() if line.startswith("| Transient retry |"))
    monkeypatch.setattr(policies, "remaining_active", lambda run: 500.0)
    run = SimpleNamespace(configuration={"limits": {"max_calls_per_step": 2}})
    step = SimpleNamespace(calls=1, infrastructure_claims=1, stage="proposal", provider="openai")
    recoveries = [policies.plan_recovery(run, step, ProviderFailure("transient", retryable=True)) for _ in range(24)]
    assert all(recovery.retry for recovery in recoveries)
    delays = {recovery.delay_seconds for recovery in recoveries}
    if "jitter" in row and delays == {2.5}:
        raise AuditBehaviorFailure(
            "docs-eng-failure-ops-10", "The failure-handling table promises retry jitter but ordinary retries use a fixed interval",
        )
    if "jitter" in row:
        assert len(delays) > 1 and min(delays) >= 2 and max(delays) <= 3
    else:
        assert delays == {2.5} and "2.5" in row
