from contextlib import nullcontext
import json
import re
import signal
import subprocess
import sys
from types import SimpleNamespace

import pytest

from backend.tests.audit_register import AuditBehaviorFailure, ROOT
from scripts import dev, verify


def _offline_commands(monkeypatch, tmp_path):
    evidence = tmp_path / "verification.json"
    monkeypatch.setattr(sys, "argv", ["verify.py", "--output", str(evidence)])
    invocations = []
    def checked(command, **kwargs):
        assert kwargs["env"]["ROUND_ROBIN_PAID_ACCESS"] == "0"
        invocations.append((command, kwargs.get("timeout")))
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(verify.subprocess, "run", checked)
    assert verify.main() == 0
    report = json.loads(evidence.read_text())
    assert report["all_checks_passed"] and report["checks"]
    return invocations


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tooling-ci-contracts-4")
def test_tooling_ci_contracts_4(monkeypatch, tmp_path):
    checks = _offline_commands(monkeypatch, tmp_path)
    mandatory = [deadline for command, deadline in checks if "pytest" in command or "build" in command]
    assert len(mandatory) >= 2
    if all(deadline is None for deadline in mandatory):
        raise AuditBehaviorFailure("tooling-ci-contracts-4", "A hanging pytest or build stage has no deadline at the verifier process boundary")
    assert all(deadline is not None and deadline > 0 for deadline in mandatory)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tooling-ci-contracts-5")
def test_tooling_ci_contracts_5():
    workflow_file = ROOT / ".github/workflows/verification.yml"
    workflow = workflow_file.read_text(encoding="utf-8")
    jobs = workflow.partition("jobs:\n")[2]
    service = re.split(r"^  services:\s*$", jobs, flags=re.MULTILINE)
    assert len(service) == 2 and "pnpm verify" in service[0]
    service_job = service[1].split("\n  ", 1)[0] if "\n  " in service[1] and not service[1].startswith("\n    ") else service[1]
    default_events = re.search(r"^on:\s*\[([^\]]+)\]", workflow, flags=re.MULTILINE)
    if default_events and set(item.strip() for item in default_events.group(1).split(",")) == {"push", "pull_request"}:
        if "pnpm audit:full" in service_job and not re.search(r"^    if:", service_job, flags=re.MULTILINE):
            raise AuditBehaviorFailure("tooling-ci-contracts-5", "The heaviest service/native verification launches on every ordinary push and pull request")
    assert "pnpm audit:full" not in service_job or re.search(r"^    if:", service_job, flags=re.MULTILINE) or "schedule:" in workflow


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tooling-ci-contracts-6")
def test_tooling_ci_contracts_6(monkeypatch, capsys):
    launches, handlers = [], {}
    polls = 0

    class PendingWorker:
        def poll(self):
            return None

    def step(_seconds):
        nonlocal polls
        polls += 1
        if polls == 1:
            handlers[signal.SIGTERM]()

    def launch(command, **kwargs):
        assert kwargs["env"]["ROUND_ROBIN_EXECUTION_MODE"] == "simulated"
        launches.append(command)
        return PendingWorker()

    monkeypatch.setattr(sys, "argv", ["dev.py", "--skip-services"])
    monkeypatch.setattr(dev, "available", lambda _: True)
    monkeypatch.setattr(dev, "validate_local_targets", lambda _: None)
    monkeypatch.setattr(dev.subprocess, "run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(dev.subprocess, "Popen", launch)
    monkeypatch.setattr(dev, "terminate_owned", lambda _: None)
    monkeypatch.setattr(dev.signal, "signal", handlers.__setitem__)
    monkeypatch.setattr(dev.time, "sleep", step)
    monkeypatch.setattr(dev, "urlopen", lambda *_args, **_kwargs: nullcontext(SimpleNamespace(status=200)))
    dev.main()
    output = capsys.readouterr().out
    assert any("celery" in command for command in launches)
    if "Round Robin local workspace:" in output:
        raise AuditBehaviorFailure("tooling-ci-contracts-6", "The launcher advertises availability when only the API has confirmed it is ready")


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tooling-ci-contracts-7")
def test_tooling_ci_contracts_7(monkeypatch, tmp_path):
    checks = _offline_commands(monkeypatch, tmp_path)
    typed = [command for command, _ in checks if "typecheck" in command]
    assert typed
    quality_checks = [command for command, _ in checks if {"ruff", "lint", "format", "mypy", "pyright"} & set(command)]
    if not quality_checks:
        raise AuditBehaviorFailure("tooling-ci-contracts-7", "The offline entry point succeeds without any Python lint, format or type verification")
    assert any("ruff" in command or "lint" in command for command in quality_checks)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="tooling-ci-contracts-3")
def test_tooling_ci_contracts_3(tmp_path):
    from scripts import coverage_gate

    def module(branches, missed):
        body = ["def choose(values):"]
        for index in range(branches):
            body.extend((f"    if values[{index}]:", f"        value = {index}"))
        body.extend(("    return 0", f"choose([True] * {branches})",
                     f"choose([False] * {branches - missed} + [True] * {missed})"))
        return "\n".join(body) + "\n"

    artifacts = {
        "backend/migrations/versions/0001_example.py": module(5, 1),
        "backend/src/round_robin/api/big.py": module(50, 4),
    }
    for filename, src in artifacts.items():
        target = tmp_path / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(src)
    measure = """import coverage, json, sys
from pathlib import Path
root = Path.cwd()
tracker = coverage.Coverage(branch=True, data_file=None, config_file=False)
with tracker.collect():
    for name in sys.argv[1:]:
        src = root / name
        exec(compile(src.read_text(), str(src), "exec"), {})
tracker.json_report(outfile=str(root / "coverage.json"))
"""
    subprocess.run([sys.executable, "-c", measure, *artifacts], cwd=tmp_path, timeout=15, check=True)
    python = json.loads((tmp_path / "coverage.json").read_text())
    manifest = {"sources": coverage_gate.source_files(tmp_path), "verification_inputs": coverage_gate.input_files(tmp_path)}
    empty_js = {"kind": "istanbul_source", "files": {}}
    report = coverage_gate.evaluate(tmp_path, manifest, python, empty_js, empty_js)
    lower, upper = (report["services"][group]["branches"] for group in ("migrations", "api"))
    assert lower["total"] - lower["covered"] == 1 and upper["total"] - upper["covered"] == 4
    failing = report["failures"]
    if any("migrations branches must exceed" in reason for reason in failing) and not any(
        "api branches" in reason for reason in failing
    ):
        raise AuditBehaviorFailure("tooling-ci-contracts-3", "One missed branch fails the small group while four missed branches pass a larger group")
    assert not any("migrations branches" in reason for reason in failing)


@pytest.mark.xfail(strict=True, raises=AuditBehaviorFailure, reason="experiments-runner-visual-eval-8")
def test_experiments_runner_visual_eval_8(tmp_path):
    from datetime import timedelta
    from backend.tests.test_runner import Clock, authorize, ready
    from experiments.journal import Journal
    from experiments.runner import PolicyError
    from round_robin.orchestration.budget import remaining_active

    clock = Clock()
    frozen = SimpleNamespace(configuration={"limits": {"active_seconds": 600}}, active_seconds=0, active_started_at=None)
    with Journal(tmp_path / "journal") as journal:
        runner = ready(journal, clock=clock)
        clock.now += timedelta(seconds=560)
        assert remaining_active(frozen, now=clock.now) == 600
        try:
            authorize(runner, "proposal-after-queue", timeout_seconds=30)
        except PolicyError as error:
            if "time" in str(error).lower() or "deadline" in str(error).lower():
                assert not runner.summary()["authorized_simulated_attempts"]
                raise AuditBehaviorFailure("experiments-runner-visual-eval-8", "Queue time consumes the study budget while the product's frozen clock is unchanged") from error
            raise
        assert runner.summary()["authorized_simulated_attempts"] == 1
