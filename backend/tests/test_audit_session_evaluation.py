"""Offline reproductions of two archived November 17 audit findings."""

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import runpy
import shutil

import pytest

from backend.tests.audit_register import AuditBehaviorFailure
from backend.tests.test_study_runner import funded_study, mock_registry
from experiments.journal import Journal
from experiments.study_runner import FundedStudyRunner
from round_robin.providers.base import ProviderOutput, validate_output


@pytest.mark.parametrize("finding_id", ["SESSION-EVAL-03"])
@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="SESSION-EVAL-03")
def test_blinded_reviewer_can_resolve_cited_claim(funded_study, monkeypatch, finding_id):
    _, (approval, manifest, configuration) = funded_study
    registry, requests = mock_registry(configuration)
    proposition = "The quoted delivery window assumes weekday access to the loading dock."

    def with_prior_claim(generate, introduces_claim):
        def generate_with_claim(request):
            result = generate(request)
            output = result.output.model_dump(mode="json")
            if request.stage == "proposal" and introduces_claim:
                output["claims"] = [{
                    "alias": "new_claim_1",
                    "proposition": proposition,
                    "kind": "assumption",
                    "evidence_status": "not_checked",
                    "reference_ids": [],
                }]
            elif request.stage == "synthesis":
                claim = next(claim for claim in request.claims if claim["proposition"] == proposition)
                output["reference_ids"] = [claim["id"]]
            parsed = validate_output(ProviderOutput.model_validate(output), request)
            return replace(result, output=parsed, raw_text=parsed.model_dump_json())

        return generate_with_claim

    for provider, adapter in registry.items():
        monkeypatch.setattr(adapter, "generate", with_prior_claim(adapter.generate, provider == "openai"))

    with Journal(approval.journal_directory, mode="explicit_live_study") as journal:
        runner = FundedStudyRunner(journal, approval, manifest, configuration, provider_registry=registry)
        trial = next(trial for trial in runner.plan if trial.workflow == "independent_review" and trial.primary)
        outcome = runner.execute_trial(trial)

    assert requests and outcome["status"] == "completed"
    proposal_claims = [
        claim
        for record in outcome["stage_records"] if record["stage"] == "proposal"
        for claim in record["output"]["claims"] if claim["proposition"] == proposition
    ]
    assert len(proposal_claims) == 1
    synthesis = next(record for record in outcome["stage_records"] if record["stage"] == "synthesis")
    assert synthesis["output"]["reference_ids"] == [proposal_claims[0]["id"]]

    public = json.loads(outcome["public_text"])
    public_reference, = public["recommendation"]["reference_ids"]
    for source in public.get("anonymous_contribution_sources", []):
        encoded_source = json.dumps(source)
        if json.dumps(public_reference) in encoded_source and proposition in encoded_source:
            return
    raise AuditBehaviorFailure(finding_id, "The cited claim has no visible definition")


@pytest.mark.parametrize("finding_id", ["SESSION-TOOL01"])
@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="SESSION-TOOL01")
def test_repair_report_rejects_stale_verification(tmp_path, finding_id):
    repo = Path(__file__).resolve().parents[2]
    relative_repairs = Path("docs/evidence/algorithm-fixes-2026-11-17")
    relative_audit = Path("docs/evidence/algorithm-audit-2026-11-17")
    repairs = repo / relative_repairs
    for name in (
        "README.md", "pyproject.toml", "uv.lock", "package.json", "pnpm-lock.yaml",
        "playwright.config.ts", "frontend/package.json", "frontend/tsconfig.json",
        "frontend/vitest.config.mts", "frontend/next.config.ts",
    ):
        destination = tmp_path / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(f"Synthetic input for {name}\n")

    source_path = "backend/src/synthetic_checked_module.py"
    source = tmp_path / source_path
    source.parent.mkdir(parents=True)
    original = b"revision = 1\n"
    source.write_bytes(original)
    verified_hash = hashlib.sha256(original).hexdigest()

    prior_audit = tmp_path / relative_audit
    prior_audit.mkdir(parents=True)
    shutil.copyfile(repo / relative_audit / "findings.json", prior_audit / "findings.json")
    (prior_audit / "source-manifest.json").write_text(json.dumps([{"path": source_path, "sha256": verified_hash}]))
    copied_repairs = tmp_path / relative_repairs
    logs = copied_repairs / "root"
    logs.mkdir(parents=True)
    for filename, line in {
        "pytest-release.log": "3 passed, 1 skipped, 1 warnings in 1.0s",
        "frontend-complete.log": "Tests 2 passed",
        "postgres.log": "1 passed",
        "browser-sample.log": "1 passed",
        "contracts-check.log": "Generated TypeScript contract matches.",
        "build-accepted.log": "Finalizing page optimization",
        "typecheck-accepted.log": "TypeScript check finished successfully.",
    }.items():
        (logs / filename).write_text(line + "\n", encoding="utf-8")
    finalizer = copied_repairs / "finalize.py"
    shutil.copyfile(repairs / "finalize.py", finalizer)

    source.write_bytes(b"revision = 2\n")
    changed_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    assert changed_hash != verified_hash

    try:
        runpy.run_path(str(finalizer), run_name="__main__")
    except SystemExit as exit_status:
        assert exit_status.code not in (None, 0)

    output_manifest = copied_repairs / "source-manifest.json"
    output_closures = copied_repairs / "closures.json"
    if output_manifest.exists() and output_closures.exists():
        entries = json.loads(output_manifest.read_text())
        closures = json.loads(output_closures.read_text())
        changed_source_bound = any(entry["path"] == source_path and entry["sha256"] == changed_hash for entry in entries)
        verified = any(closure["status"] == "implemented_and_regression_verified" for closure in closures)
        if changed_source_bound and verified:
            raise AuditBehaviorFailure(finding_id, "Stale verification certified the changed source")
